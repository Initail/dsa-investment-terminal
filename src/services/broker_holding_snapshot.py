"""Archive complete broker-reported holdings without generating ledger events."""

import hashlib
import json
import math
import re
from datetime import date, datetime, timezone
from decimal import Decimal, DecimalException, ROUND_HALF_UP

from sqlalchemy import select

from src.repositories.portfolio_repo import PortfolioRepository
from src.storage import PortfolioAccount, PortfolioBrokerHoldingSnapshot


CENT = Decimal("0.01")


def _decimal(value, label):
    try:
        number = Decimal(str(value))
        # API consumers use JSON numbers; reject amounts which could change when serialized.
        if number.is_finite() and math.isfinite(float(number)) and Decimal(str(float(number))) == number:
            return number
    except (DecimalException, TypeError, ValueError, OverflowError):
        pass
    raise ValueError(f"{label}缺失或不是可精确记录的数值")


def _same_cents(actual, expected, message):
    try:
        if actual.quantize(CENT, rounding=ROUND_HALF_UP) == expected.quantize(CENT, rounding=ROUND_HALF_UP):
            return
    except DecimalException:
        pass
    raise ValueError(message)


def _validated_payload(cash, market_value, total_equity, holdings):
    balance = _decimal(cash, "资金余额")
    market = _decimal(market_value, "股票市值")
    equity = _decimal(total_equity, "总资产")
    if not isinstance(holdings, (list, tuple)):
        raise ValueError("缺少完整持仓明细")
    rows = []
    symbols = set()
    market_sum = Decimal(0)
    for item in holdings:
        if not isinstance(item, dict):
            raise ValueError("持仓行格式无效")
        symbol = item.get("symbol")
        if not isinstance(symbol, str) or not re.fullmatch(r"[0-9]{6}", symbol) or symbol in symbols:
            raise ValueError("持仓证券代码无效或重复")
        symbols.add(symbol)
        name = item.get("name")
        if name is not None and not isinstance(name, str):
            raise ValueError("持仓证券名称无效")
        qty = _decimal(item.get("quantity"), "持仓数量")
        price = _decimal(item.get("price"), "现价")
        value = _decimal(item.get("market_value"), "持仓市值")
        cost = _decimal(item.get("unit_cost"), "成本价")
        pnl = item.get("unrealized_pnl")
        if qty < 0 or qty != qty.to_integral_value() or price < 0 or value < 0:
            raise ValueError("持仓数量、现价或市值无效")
        _same_cents(qty * price, value, f"{symbol} 的数量乘现价与持仓市值不符")
        market_sum += value
        rows.append({
            "symbol": symbol, "name": (name or "").strip() or None, "quantity": int(qty),
            "unit_cost": float(cost), "price": float(price), "market_value": float(value),
            "unrealized_pnl": float(_decimal(pnl, "浮动盈亏")) if pnl is not None else None,
        })
    _same_cents(market_sum, market, "持仓各行市值之和与股票总市值不符，请提供完整截图")
    _same_cents(balance + market, equity, "资金余额加股票市值与总资产不符")
    return {"cash": float(balance), "market_value": float(market),
            "total_equity": float(equity), "holdings": rows}


class BrokerHoldingSnapshotService:
    def __init__(self, repo=None):
        self.repo = repo or PortfolioRepository()

    @staticmethod
    def _same_payload(row, payload):
        original = json.loads(row.payload_json)
        # OCR may walk the same rows in a different order on a repeat delivery.
        return {**original, "holdings": {item["symbol"]: item for item in original["holdings"]}} == {
            **payload, "holdings": {item["symbol"]: item for item in payload["holdings"]},
        }

    @staticmethod
    def _result(row, account):
        return {
            "account_id": row.account_id, "account_name": account.name, "currency": account.base_currency,
            "as_of": row.as_of.isoformat(), "observed_at": row.observed_at.replace(tzinfo=timezone.utc).isoformat(),
            **json.loads(row.payload_json),
        }

    def save(self, *, account_id: int, as_of: date, observed_at: datetime, source_id: str,
             cash, market_value, total_equity, holdings: list[dict]) -> dict:
        if not isinstance(as_of, date) or isinstance(as_of, datetime):
            raise ValueError("快照日期无效")
        if not isinstance(observed_at, datetime) or observed_at.utcoffset() is None:
            raise ValueError("快照观察时间须含时区")
        if not isinstance(source_id, str) or not source_id.strip():
            raise ValueError("缺少截图来源标识")
        if type(account_id) is not int or account_id <= 0:
            raise ValueError("须明确指定有效人民币账户")
        stamp = observed_at.astimezone(timezone.utc).replace(tzinfo=None)
        source_hash = hashlib.sha256(source_id.encode("utf-8")).hexdigest()
        payload = _validated_payload(cash, market_value, total_equity, holdings)
        model = PortfolioBrokerHoldingSnapshot
        with self.repo.portfolio_write_session() as session:
            account = self.repo.get_account_in_session(session=session, account_id=account_id)
            if account is None or account.market != "cn" or account.base_currency != "CNY":
                raise ValueError("未匹配到有效的人民币 A 股账户")
            existing = session.scalar(select(model).where(model.source_hash == source_hash))
            if existing is not None:
                if existing.account_id != account_id or existing.as_of != as_of or not self._same_payload(existing, payload):
                    raise ValueError("同一来源已归档为其他快照，请核对账户、日期和明细")
                return {**self._result(existing, account), "saved": False, "reason": "duplicate"}
            recent = session.scalar(select(model).where(model.account_id == account_id, model.as_of == as_of)
                                    .order_by(model.observed_at.desc()).limit(1))
            if recent is not None and recent.observed_at >= stamp:
                if recent.observed_at == stamp and not self._same_payload(recent, payload):
                    raise ValueError("同一观察时刻的持仓快照内容不同，请核对")
                reason = "older" if recent.observed_at > stamp else "duplicate"
                return {**self._result(recent, account), "saved": False, "reason": reason}
            row = model(account_id=account_id, as_of=as_of, observed_at=stamp, source_hash=source_hash,
                        payload_json=json.dumps(payload, ensure_ascii=False, allow_nan=False))
            session.add(row)
            return {**self._result(row, account), "saved": True, "reason": "saved"}

    def latest(self, account_id: int | None = None, as_of: date | None = None) -> list[dict]:
        """Most recent applicable observation per active account, with the screenshot's original date."""
        model = PortfolioBrokerHoldingSnapshot
        last = select(model.id).where(model.account_id == PortfolioAccount.id)
        if as_of is not None:
            last = last.where(model.as_of <= as_of)
        last = last.order_by(model.as_of.desc(), model.observed_at.desc()).limit(1).correlate(PortfolioAccount)
        stmt = select(model, PortfolioAccount).join(PortfolioAccount, model.account_id == PortfolioAccount.id).where(
            PortfolioAccount.is_active.is_(True), PortfolioAccount.market == "cn", PortfolioAccount.base_currency == "CNY",
            model.id == last.scalar_subquery(),
        )
        if account_id is not None:
            stmt = stmt.where(model.account_id == account_id)
        with self.repo.db.get_session() as session:
            return [self._result(row, account) for row, account in session.execute(stmt.order_by(model.account_id))]
