"""Account-specific ledger evidence included only in the local daily report."""

from __future__ import annotations

import html
import logging
import math
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from typing import Any

from src.core.trading_calendar import MarketPhase, build_market_phase_context, get_market_now
from src.services.portfolio_service import PortfolioService
from src.services.trading_preferences import format_trading_preference_fields, get_trading_preferences

logger = logging.getLogger(__name__)


_TEXT = {
    "zh": {
        "title": "账户偏好与持仓复核",
        "summary": "已设置偏好的 {accounts} 个账户，成功读取 {loaded} 个。共 {positions} 笔持仓，最近收盘价已核验 {covered}/{positions}。",
        "ledger": "账本日期 {date} · FIFO · 仓位按标的市值占本账户净资产（含现金）计算。",
        "empty": "账本无持仓。", "unavailable": "账本暂不可用，无法复核持仓。",
        "qty": "数量 {value:g}", "price": "收盘 {value:g} {currency}（{date}）",
        "cost": "持仓均价 {value} {currency}", "pnl_amount": "浮动盈亏金额 {value:+,.2f} {currency}",
        "pnl": "浮动盈亏 {value:+.2f}%", "weight": "净资产占比 {value:.2f}%",
        "stop": "触及止损阈值 {value:g}%", "limit": "超过仓位上限 {value:g}%",
        "unpriced": "缺少可核验的最近收盘价", "last": "账本行情日期 {date}",
        "weight_unknown": "仓位比例待核实", "pnl_unknown": "盈亏比例待核实",
        "compare": "账户 | 侧重点 | 收盘价已核验/持仓 | 超过仓位上限/可比较 | 触及止损阈值/可比较",
    },
    "en": {
        "title": "Account preferences and position review",
        "summary": "{accounts} accounts with preferences, {loaded} ledgers available. Latest closes verified for {covered}/{positions} position records.",
        "ledger": "Ledger as of {date} · FIFO · Weight is instrument value divided by this account’s net equity including cash.",
        "empty": "No open positions.", "unavailable": "Ledger unavailable for this account.",
        "qty": "quantity {value:g}", "price": "close {value:g} {currency} ({date})",
        "cost": "average cost {value} {currency}", "pnl_amount": "unrealized P&L amount {value:+,.2f} {currency}",
        "pnl": "unrealized P&L {value:+.2f}%", "weight": "{value:.2f}% of net equity",
        "stop": "reached the {value:g}% stop-loss threshold", "limit": "above the {value:g}% position limit",
        "unpriced": "latest close unverified", "last": "ledger price date {date}",
        "weight_unknown": "weight unavailable", "pnl_unknown": "P&L percentage unavailable",
        "compare": "Account | Focus | Verified closes/positions | Above limit/checked | Stop-loss reached/checked",
    },
    "ko": {
        "title": "계좌별 거래 선호와 보유 내역",
        "summary": "거래 선호가 있는 계좌 {accounts}개 중 {loaded}개 장부를 확인했습니다. 보유 내역 {positions}건 중 최근 종가 확인 {covered}/{positions}건.",
        "ledger": "장부 기준일 {date} · FIFO · 비중은 현금을 포함한 해당 계좌 순자산 대비 종목 평가액입니다.",
        "empty": "보유 종목이 없습니다.", "unavailable": "계좌 장부를 확인할 수 없습니다.",
        "qty": "수량 {value:g}", "price": "종가 {value:g} {currency} ({date})",
        "cost": "평균 취득가 {value} {currency}", "pnl_amount": "평가손익 금액 {value:+,.2f} {currency}",
        "pnl": "평가손익 {value:+.2f}%", "weight": "순자산 비중 {value:.2f}%",
        "stop": "손절 기준 {value:g}% 도달", "limit": "종목 비중 상한 {value:g}% 초과",
        "unpriced": "최근 종가 미확인", "last": "장부 가격 기준일 {date}",
        "weight_unknown": "비중 미확인", "pnl_unknown": "손익률 미확인",
        "compare": "계좌 | 중점 | 종가 확인/보유 | 비중 초과/확인 | 손절 도달/확인",
    },
}


def _text(value: Any) -> str:
    """Keep editable profile / ledger text inside its own Markdown line."""
    escaped = html.escape(" ".join(str(value or "").split()), quote=False)
    return re.sub(r"([\\`*_{}\[\]()#+!|~])", r"\\\1", escaped)


def _number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


@dataclass
class _Coverage:
    positions: int = 0
    closes: int = 0
    weights_checked: int = 0
    weights_over: int = 0
    stops_checked: int = 0
    stops_reached: int = 0

    def table_values(self) -> list[str]:
        return [
            f"{self.closes}/{self.positions}",
            f"{self.weights_over}/{self.weights_checked}" if self.weights_checked else "—",
            f"{self.stops_reached}/{self.stops_checked}" if self.stops_checked else "—",
        ]


def _position_review(account, profile, text, close_date):
    positions = account["positions"]
    lines = [text["ledger"].format(date=account["as_of"])]
    coverage = _Coverage(positions=len(positions))
    if not positions:
        return lines + [text["empty"]], coverage

    def recent(p):
        return (p.get("price_available") is True and p.get("price_source") == "history_close"
                and (_number(p.get("last_price")) or 0) > 0
                and bool(p.get("price_date")) and p["price_date"] == close_date(p["market"]))

    verified = [recent(p) for p in positions]
    coverage.closes = sum(verified)
    equity = _number(account.get("total_equity"))
    reliable_fx = account.get("fx_stale") is False
    weights = defaultdict(float)
    if (reliable_fx and equity and equity > 0 and all(verified)
            and all(_number(p.get("market_value_base")) is not None for p in positions)):
        for p in positions:
            weights[p["market"], p["symbol"]] += p["market_value_base"] / equity * 100
    limit = profile.get("single_position_limit_pct")
    stop = profile.get("stop_loss_pct")
    for p, is_recent in zip(positions, verified):
        symbol = p["symbol"]
        fields = [f"**{_text(p['market']).upper()} {_text(symbol)}**"]
        qty = _number(p.get("quantity"))
        if qty is not None:
            fields.append(text["qty"].format(value=qty))
        avg_cost = _number(p.get("avg_cost"))
        if avg_cost is not None and p.get("currency"):
            formatted_cost = f"{avg_cost:.8f}".rstrip("0").rstrip(".")
            fields.append(text["cost"].format(value=formatted_cost, currency=_text(p["currency"])))
        if is_recent:
            fields.append(text["price"].format(value=p["last_price"], currency=_text(p["currency"]), date=p["price_date"]))
            amount = _number(p.get("unrealized_pnl_base")) if reliable_fx else None
            valuation_currency = p.get("valuation_currency") or account.get("base_currency")
            if amount is not None and valuation_currency == account.get("base_currency") and valuation_currency:
                fields.append(text["pnl_amount"].format(value=amount, currency=_text(valuation_currency)))
            pnl = _number(p.get("unrealized_pnl_pct")) if reliable_fx else None
            if pnl is not None:
                fields.append(text["pnl"].format(value=pnl))
                if stop is not None:
                    coverage.stops_checked += 1
                    if pnl <= -stop:
                        coverage.stops_reached += 1
                        fields.append(text["stop"].format(value=stop))
            elif stop is not None:
                fields.append(text["pnl_unknown"])
        else:
            fields.append(text["unpriced"])
            if p.get("price_date"):
                fields.append(text["last"].format(date=_text(p["price_date"])))
        weight = weights.get((p["market"], symbol))
        if weight is not None:
            fields.append(text["weight"].format(value=weight))
            if limit is not None:
                coverage.weights_checked += 1
                if weight > limit:
                    coverage.weights_over += 1
                    fields.append(text["limit"].format(value=limit))
        elif limit is not None:
            fields.append(text["weight_unknown"])
        lines.append("- " + " · ".join(fields))
    return lines, coverage


def append_daily_portfolio_review(report: str, current_time: datetime, language: str = "zh") -> str:
    """Enrich the archive only. Price and FX data come from the local ledger."""
    try:
        profiles = get_trading_preferences()
        if not profiles:
            return report
        service = PortfolioService()
    except Exception as exc:
        logger.warning("Daily portfolio preferences unavailable (%s)", type(exc).__name__)
        return report

    @lru_cache(maxsize=None)
    def close_date(market):
        phase = build_market_phase_context(market=market, current_time=current_time)
        return phase.effective_daily_bar_date.isoformat() if phase.phase != MarketPhase.UNKNOWN else None

    text = _TEXT.get(language, _TEXT["zh"])
    sections = []
    comparison = [f"| {text['compare']} |", "| --- | --- | --- | --- | --- |"]
    loaded = covered = total = 0
    for profile in profiles:
        account_id = profile["account_id"]
        display = {k: _text(v) if isinstance(v, str) else v for k, v in profile.items()}
        lines = [f"### {display['account_name']} · #{account_id}", "",
                 *format_trading_preference_fields(display, language), ""]
        try:
            market = service.repo.get_account(account_id).market
            as_of = get_market_now(market, current_time=current_time).date()
            snapshot = service.get_portfolio_snapshot(account_id=account_id, as_of=as_of, cost_method="fifo",
                                                       include_realtime=False, read_only=True)
            account = next(a for a in snapshot["accounts"]
                           if a.get("account_id") == account_id and a.get("as_of") == as_of.isoformat())
            rows, coverage = _position_review(account, profile, text, close_date)
        except Exception as exc:
            logger.warning("Daily account ledger unavailable (%s)", type(exc).__name__)
            lines.append(text["unavailable"])
            values = ["—", "—", "—"]
        else:
            loaded += 1
            covered += coverage.closes
            total += coverage.positions
            lines.extend(rows)
            values = coverage.table_values()
        sections.append("\n".join(lines))
        cells = [f"{display['account_name']} · #{account_id}", display.get("focus") or "—", *values]
        comparison.append("| " + " | ".join(cells) + " |")
    summary = text["summary"].format(accounts=len(profiles), loaded=loaded, positions=total, covered=covered)
    block = "\n\n".join([f"## {text['title']}", summary, "\n".join(comparison), *sections])
    return report.rstrip() + "\n\n---\n\n" + block + "\n"
