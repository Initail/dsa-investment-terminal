"""Private, restart-safe confirmation for Feishu trade reports."""

import hashlib
import json
import math
import re
import secrets
from datetime import date, time, timedelta

from sqlalchemy import or_, select

from src.repositories.portfolio_repo import PortfolioRepository
from src.services.portfolio_service import PortfolioConflictError, PortfolioService, PortfolioOversellError
from src.storage import FeishuTradeBatch, FeishuTradeDelivery, PortfolioAccount, PortfolioTrade, utc_naive_now


BROKERS = {"中信": "中信证券", "财信": "财信证券"}
EXECUTION_CLOCK = re.compile(r"成交时刻\s+(\d{2}:\d{2}:\d{2}(?:\.\d+)?)")


def _json(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(data):
    return hashlib.sha256(_json(data).encode("utf-8")).hexdigest()


def _identity(row):
    return tuple(row[key] for key in ("account_id", "trade_date", "symbol", "side", "quantity", "price"))


def _normalize_time(value):
    if value is None:
        return None
    try:
        parsed = time.fromisoformat(str(value))
        if parsed.tzinfo is None:
            return parsed.isoformat()
    except ValueError:
        pass
    raise ValueError("成交时刻无效，请填写本地成交时间")


def _number(value, label, *, positive=False):
    try:
        number = float(value)
        if not isinstance(value, bool) and math.isfinite(number) and (number > 0 if positive else number >= 0):
            return number
    except (ValueError, TypeError, OverflowError):
        pass
    raise ValueError(f"{label}无效")


class TradingBatchService:
    def __init__(self, repo=None):
        self.repo = repo or PortfolioRepository()
        self.portfolio = PortfolioService(self.repo)

    @staticmethod
    def _check_access(owner_id, chat_id, account_ids):
        if not owner_id or not chat_id or not account_ids:
            raise ValueError("当前会话无权处理成交")

    @staticmethod
    def _accounts(session, account_ids):
        return list(session.scalars(select(PortfolioAccount).where(
            PortfolioAccount.id.in_(account_ids), PortfolioAccount.is_active.is_(True),
            PortfolioAccount.market == "cn", PortfolioAccount.broker.in_(BROKERS.values()),
        )))

    def _normalize(self, trades, accounts):
        if not trades:
            raise ValueError("请提供至少一笔成交")
        rows = []
        times_by_fill = {}
        for item in trades:
            matches = [acc for acc in accounts if acc.broker == BROKERS.get(item.get("account"))]
            if len(matches) != 1:
                raise ValueError("该券商未匹配到唯一获准的有效账户，请核对账户配置")
            symbol = str(item.get("symbol") or "")
            if not re.fullmatch(r"[0-9]{6}", symbol) or item.get("side") not in ("buy", "sell"):
                raise ValueError("请核对六位证券代码及买卖方向")
            try:
                day = date.fromisoformat(str(item.get("trade_date"))).isoformat()
            except ValueError as exc:
                raise ValueError("成交日期无效") from exc
            quantity = _number(item.get("quantity"), "股数", positive=True)
            if not quantity.is_integer():
                raise ValueError("股数须为正整数")
            row = {
                "account_id": matches[0].id, "account_name": matches[0].name, "broker": matches[0].broker,
                "trade_date": day, "symbol": symbol, "side": item["side"], "quantity": int(quantity),
                "price": _number(item.get("price"), "成交价", positive=True),
                "execution_time": _normalize_time(item.get("execution_time")),
                "fee": None if item.get("fee") is None else _number(item["fee"], "费用"),
                "tax": None if item.get("tax") is None else _number(item["tax"], "印花税"),
            }
            clocks = times_by_fill.setdefault(_identity(row), set())
            clock = row["execution_time"]
            if clocks and (clock is None or None in clocks or clock in clocks):
                raise ValueError("多笔同账户同日同价同量成交无法区分，请分别提供不同的实际成交时刻")
            clocks.add(clock)
            rows.append(row)
        days_with_missing_times = {row["trade_date"] for row in rows if row["execution_time"] is None}
        # When some fills lack clocks, only the submitted order is known for that day.
        return sorted(rows, key=lambda row: (
            row["trade_date"], "" if row["trade_date"] in days_with_missing_times else row["execution_time"],
        ))

    @staticmethod
    def _result(batch):
        rows = json.loads(batch.rows_json)
        duplicates = sum(row["duplicate"] for row in rows)
        return {
            "token": batch.token, "status": batch.status, "trade_count": len(rows), "rows": rows,
            "inserted_count": len(rows) - duplicates if batch.status == "confirmed" else 0,
            "duplicate_count": duplicates,
        }

    def stage(self, *, owner_id: str, chat_id: str, message_id: str, trades: list[dict], account_ids: tuple[int, ...]) -> dict:
        self._check_access(owner_id, chat_id, account_ids)
        if not message_id:
            raise ValueError("缺少飞书消息编号")
        with self.repo.portfolio_write_session() as session:
            rows = self._normalize(trades, self._accounts(session, account_ids))
            normalized = [{k: v for k, v in row.items() if k != "account_name"} for row in rows]
            fingerprint = _hash(normalized)
            batches = select(FeishuTradeBatch).where(FeishuTradeBatch.owner_id == owner_id, FeishuTradeBatch.chat_id == chat_id)
            existing = session.scalar(batches.where(FeishuTradeBatch.message_id == message_id))
            if existing is None:
                previous = session.get(FeishuTradeDelivery, (owner_id, chat_id, message_id))
                if previous is not None:
                    existing = session.get(FeishuTradeBatch, previous.token)
            if existing:
                if existing.fingerprint != fingerprint:
                    raise ValueError("同一飞书消息的成交明细已变化，请重新发送")
                if existing.status == "pending" and existing.expires_at <= utc_naive_now():
                    raise ValueError("预览已过期，请重新发送成交")
                return self._result(existing)
            existing = session.scalar(batches.where(
                FeishuTradeBatch.fingerprint == fingerprint,
                or_(FeishuTradeBatch.status == "confirmed",
                    (FeishuTradeBatch.status == "pending") & (FeishuTradeBatch.expires_at > utc_naive_now())),
            ).order_by(FeishuTradeBatch.created_at.desc()).limit(1))
            if existing:
                session.add(FeishuTradeDelivery(owner_id=owner_id, chat_id=chat_id, message_id=message_id, token=existing.token))
                return self._result(existing)

            savepoint = session.begin_nested()
            try:
                preview = self._replay(session, rows)
            finally:
                savepoint.rollback()
            batch = FeishuTradeBatch(
                token=secrets.token_hex(6), owner_id=owner_id, chat_id=chat_id, message_id=message_id,
                fingerprint=fingerprint, status="pending", rows_json=_json(preview),
                expires_at=utc_naive_now() + timedelta(minutes=30),
            )
            session.add(batch)
            return self._result(batch)

    def _authorized(self, session, token, owner_id, chat_id, account_ids):
        self._check_access(owner_id, chat_id, account_ids)
        batch = session.scalar(select(FeishuTradeBatch).where(
            FeishuTradeBatch.token == token, FeishuTradeBatch.owner_id == owner_id, FeishuTradeBatch.chat_id == chat_id,
        ))
        if batch:
            authorized = {(a.id, a.broker) for a in self._accounts(session, account_ids)}
            if all((row["account_id"], row["broker"]) in authorized for row in json.loads(batch.rows_json)):
                return batch
        raise ValueError("无权操作该预览或预览不存在")

    def confirm(self, *, token: str, owner_id: str, chat_id: str, account_ids: tuple[int, ...]) -> dict:
        error = None
        with self.repo.portfolio_write_session() as session:
            batch = self._authorized(session, token, owner_id, chat_id, account_ids)
            if batch.status == "confirmed":
                return self._result(batch)
            if batch.status == "cancelled":
                raise ValueError("预览已取消，请重新发送成交")
            if batch.expires_at <= utc_naive_now():
                raise ValueError("预览已过期，请重新发送成交")
            expected = json.loads(batch.rows_json)
            try:
                with session.begin_nested():
                    actual = self._replay(session, expected)
                    if any(a["after_quantity"] != b["after_quantity"] or a["duplicate"] != b["duplicate"]
                           for a, b in zip(actual, expected)):
                        raise ValueError("持仓数量或成交重复状态已变化")
            except (ValueError, PortfolioConflictError) as exc:
                # Persist the invalidation even though every proposed ledger write was rolled back.
                batch.status = "cancelled"
                error = f"{exc}。请重新发送成交并核对预览"
            else:
                batch.rows_json = _json(actual)
                batch.status = "confirmed"
                return self._result(batch)
        raise ValueError(error)

    def cancel(self, *, token: str, owner_id: str, chat_id: str, account_ids: tuple[int, ...]) -> dict:
        with self.repo.portfolio_write_session() as session:
            batch = self._authorized(session, token, owner_id, chat_id, account_ids)
            if batch.status == "confirmed":
                raise ValueError("成交已入账，无法取消预览")
            batch.status = "cancelled"
            return self._result(batch)

    @staticmethod
    def _existing(session, row, day):
        candidates = session.scalars(select(PortfolioTrade).where(
            PortfolioTrade.account_id == row["account_id"], PortfolioTrade.trade_date == day,
            PortfolioTrade.symbol == row["symbol"], PortfolioTrade.side == row["side"],
            PortfolioTrade.market == "cn", PortfolioTrade.currency == "CNY",
            PortfolioTrade.quantity == row["quantity"], PortfolioTrade.price == row["price"],
        ))
        matches = []
        for trade in candidates:
            found = EXECUTION_CLOCK.search(trade.note or "")
            clock = _normalize_time(found.group(1)) if found else None
            if clock and row["execution_time"] and clock != row["execution_time"]:
                continue
            matches.append(trade)
        if len(matches) > 1:
            raise ValueError("多笔既有成交可能匹配，请补充成交时刻并对账")
        if not matches:
            return None
        trade = matches[0]
        note = trade.note or ""
        if not (EXECUTION_CLOCK.search(note) and row["execution_time"]) and trade.dedup_hash != TradingBatchService._row_hash(row):
            raise ValueError("疑似已有同日同笔成交，缺少成交时刻，请先对账")
        for key, label in (("fee", "手续费"), ("tax", "印花税")):
            if row[key] is None:
                continue
            pending = "逐笔费用待交割单" in note
            if note.startswith("飞书成交回报；"):
                pending = label + "待核" in note
            if pending or not math.isclose(row[key], getattr(trade, key) or 0, abs_tol=1e-8):
                raise ValueError("已有成交的费用待核或与本次不一致，请先对账")
        return trade

    @staticmethod
    def _row_hash(row):
        return _hash(("feishu_trade_v1", *_identity(row), row["execution_time"]))

    def _replay(self, session, rows):
        result = []
        sells = set()
        for row in rows:
            day = date.fromisoformat(row["trade_date"])
            existing = self._existing(session, row, day)
            if not existing:
                note = ["飞书成交回报"]
                if row["execution_time"]:
                    note.append("成交时刻 " + row["execution_time"])
                if row["fee"] is None or row["tax"] is None:
                    note.append("逐笔费用待交割单")
                    note.extend(label for key, label in (("fee", "手续费待核"), ("tax", "印花税待核")) if row[key] is None)
                try:
                    self.portfolio.record_trade(
                        account_id=row["account_id"], symbol=row["symbol"], trade_date=day, side=row["side"],
                        quantity=row["quantity"], price=row["price"], fee=row["fee"] or 0, tax=row["tax"] or 0,
                        market="cn", currency="CNY", dedup_hash=self._row_hash(row), note="；".join(note) + "；", session=session,
                    )
                except PortfolioOversellError as exc:
                    raise ValueError(f"{row['account_name']} {row['symbol']} 卖出股数超过可用持仓") from exc
                if row["side"] == "sell":
                    sells.add((row["account_id"], row["symbol"]))
            quantity = self.portfolio._calculate_available_quantity(
                account_id=row["account_id"], key=(row["symbol"], "cn", "CNY"), as_of_date=day, session=session,
            )
            result.append({**row, "after_quantity": quantity, "duplicate": existing is not None})
        # A backdated sale may be affordable on its day but consume shares already sold later.
        for account_id, symbol in sells:
            try:
                self.portfolio._calculate_available_quantity(
                    account_id=account_id, key=(symbol, "cn", "CNY"), as_of_date=date.max, session=session,
                )
            except PortfolioOversellError as exc:
                raise ValueError(f"{symbol} 的补录会导致后续卖出超过可用持仓") from exc
        return result
