"""Generation-time position facts for reports explicitly requested from the portfolio."""
from __future__ import annotations

import json
import logging
import math
import re
from typing import Any

from src.services.stock_code_utils import portfolio_analysis_symbol

logger = logging.getLogger(__name__)


def _matching_preference(profile, snapshot):
    if (not isinstance(profile, dict) or type(profile.get("account_id")) is not int
            or profile["account_id"] != snapshot["account_id"]):
        return None
    from src.services.trading_preferences import TradingPreferenceValues

    try:
        fields = {key: profile[key] for key in TradingPreferenceValues.model_fields if key in profile}
        values = TradingPreferenceValues(**fields).model_dump(exclude_defaults=True)
    except ValueError:
        return None
    if values:
        return {"account_id": snapshot["account_id"], "account_name": snapshot.get("account_name") or "", **values}
    return None


def freeze_position_preferences(snapshot: dict) -> dict:
    """Freeze the selected account's preferences at submission, before queueing the position."""
    from src.services.trading_preferences import get_trading_preferences

    try:
        for profile in get_trading_preferences(snapshot["account_id"]):
            preference = _matching_preference(profile, snapshot)
            if preference:
                return {**snapshot, "trading_preferences": preference}
    except Exception as exc:
        logger.warning("Position trading preferences unavailable (%s)", type(exc).__name__)
    return snapshot

def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def select_portfolio_snapshot(source: str, code: str, context: Any) -> dict | None:
    if source != "portfolio" or not isinstance(context, dict):
        return None
    market = str(context.get("market") or "").lower()
    symbol = portfolio_analysis_symbol(context.get("symbol"), market)
    if not symbol or portfolio_analysis_symbol(code, market) != symbol:
        return None
    account = context.get("account_id")
    quantity = _number(context.get("quantity"))
    if not isinstance(account, int) or isinstance(account, bool) or account <= 0 or not quantity or quantity <= 0:
        return None
    snapshot = {
        key: context.get(key) for key in (
            "account_id", "account_name", "currency", "valuation_currency", "as_of", "captured_at",
            "price_date", "price_provider", "price_source", "cost_method",
        )
    }
    last = _number(context.get("last_price"))
    priced = context.get("price_available") is True and context.get("price_source") != "missing" and last is not None and last > 0
    snapshot.update(symbol=symbol, market=market, quantity=quantity, price_available=priced,
                    price_stale=context.get("price_stale") is True, fx_stale=context.get("fx_stale") is True,
                    avg_cost=_number(context.get("avg_cost")), total_cost=_number(context.get("total_cost")),
                    last_price=last if priced else None)
    for key in ("market_value_base", "unrealized_pnl_base", "unrealized_pnl_pct"):
        snapshot[key] = _number(context.get(key)) if priced else None
    preference = _matching_preference(context.get("trading_preferences"), snapshot)
    if preference:
        snapshot["trading_preferences"] = preference
    return snapshot


def format_portfolio_prompt(snapshot: dict | None, language: str = "zh") -> str:
    if not snapshot:
        return ""
    model_facts = {k: v for k, v in snapshot.items() if k not in {"account_id", "account_name", "trading_preferences"}}
    prompt = (
        "\n\n## Existing portfolio position / 本次持仓作战计划\n"
        + json.dumps(model_facts, ensure_ascii=False, allow_nan=False)
        + "\nThis report is for the EXISTING position above. In the requested report language, write "
        "dashboard.core_conclusion.position_advice.has_position and dashboard.battle_plan.position_strategy.risk_control "
        "specifically for the recorded quantity, per-share cost, price and unrealized gain/loss. "
        "Use the holder's situation in the core conclusion, rationale, one-sentence summary and battle plan. "
        "Explicitly relate those figures to supported risk levels and conditional actions for these shares. "
        "Do not tell the holder to open an initial position. Do not invent cash, target weights, market data or prices. "
        "Keep quote dates, currencies and cost method distinct. State when the valuation is stale or a figure "
        "is unavailable.\n"
    )
    prompt += (f"Use the frozen holding above. If a portfolio tool is needed, use "
               f"get_portfolio_snapshot(account_id={snapshot['account_id']}, include_positions=true) "
               "and keep any later observations separate from this snapshot.\n")
    preference = _matching_preference(snapshot.get("trading_preferences"), snapshot)
    if preference:
        from src.services.trading_preferences import format_trading_preferences
        prompt += ("\n" + format_trading_preferences([preference], language)
                   + "\nApply these account-specific constraints to the holder's conditional plan and risk control. "
                   "Disclose missing inputs before evaluating any position limit or stop-loss condition.\n")
    return prompt


def _holder_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text.lower() in {"-", "—", "n/a", "null", "none", "暂无", "미제공"}:
        return None
    if re.match(r"^(空仓者|无持仓者|未持仓者|no position|if you have no position|미보유자)", text, re.I):
        return None
    return text


def build_portfolio_plan(snapshot: dict, dashboard: Any) -> dict:
    snapshot = dict(snapshot)
    preference = _matching_preference(snapshot.pop("trading_preferences", None), snapshot)
    if preference:
        snapshot["trading_preferences"] = preference
    dashboard = dashboard if isinstance(dashboard, dict) else {}
    conclusion = dashboard.get("core_conclusion") or {}
    battle = dashboard.get("battle_plan") or {}
    advice = conclusion.get("position_advice") if isinstance(conclusion, dict) else None
    strategy = battle.get("position_strategy") if isinstance(battle, dict) else None
    return {
        "schema_version": 1, "snapshot": dict(snapshot),
        "holder_advice": _holder_text(advice.get("has_position")) if isinstance(advice, dict) else None,
        "risk_control": _holder_text(strategy.get("risk_control")) if isinstance(strategy, dict) else None,
    }


def archived_portfolio_plan(raw_plan: Any, code: str) -> dict | None:
    """Read only our archive version and a snapshot bound to this report's stock."""
    if not isinstance(raw_plan, dict) or raw_plan.get("schema_version") != 1:
        return None
    snapshot = select_portfolio_snapshot("portfolio", code, raw_plan.get("snapshot"))
    if not snapshot:
        return None
    return {
        "schema_version": 1, "snapshot": snapshot,
        "holder_advice": _holder_text(raw_plan.get("holder_advice")),
        "risk_control": _holder_text(raw_plan.get("risk_control")),
    }


def portfolio_markdown(plan: dict, language: str) -> list[str]:
    s = plan["snapshot"]
    words = {
        "zh": ("生成时持仓快照", "账户", "快照时间", "账本估值日", "成本法", "持仓数量", "每股成本", "持仓成本", "账本估值价", "行情日期", "持仓市值", "浮动盈亏", "持仓者策略", "风险控制", "行情缺失", "滞后行情", "汇率滞后", "未提供"),
        "en": ("Position at report generation", "Account", "Captured at", "Ledger date", "Cost method", "Shares", "Cost per share", "Total cost", "Valuation price", "Quote date", "Market value", "Unrealized P/L", "Holder strategy", "Risk control", "Quote unavailable", "Stale quote", "Stale FX", "Unavailable"),
        "ko": ("보고서 생성 시점의 보유 내역", "계좌", "스냅샷 시각", "장부 평가일", "원가 방식", "보유 수량", "주당 원가", "매입 원가", "평가 가격", "시세 날짜", "평가 금액", "미실현 손익", "보유자 전략", "위험 관리", "시세 없음", "지연 시세", "지연 환율", "미제공"),
    }.get(language)
    if not words:
        return portfolio_markdown(plan, "zh")
    title, account, captured, date, method, qty, cost, total, price, quote_date, value, pnl, advice, risk, missing, stale, fx, na = words
    def cell(v):
        return re.sub(r"([\\|`*_\[\]<>])", r"\\\1", str(v)).replace("\n", " ").replace("\r", " ") if v is not None else na
    def amount(key, decimals=None, currency=None):
        n = _number(s.get(key))
        if n is None:
            return na
        rendered = f"{n:,.{decimals}f}" if decimals is not None else f"{n:,.8f}".rstrip("0").rstrip(".")
        return f"{rendered} {currency}" if currency else rendered
    local, base = s.get("currency"), s.get("valuation_currency")
    notes = [cell(s.get("price_date")), cell(s.get("price_source"))]
    if not s["price_available"]:
        notes.append(missing)
    elif s["price_stale"]:
        notes.append(stale)
    if s["fx_stale"]:
        notes.append(fx)
    preference_lines = []
    preference = _matching_preference(s.get("trading_preferences"), s)
    if preference:
        from src.services.trading_preferences import format_trading_preference_fields
        display = {k: cell(v) if isinstance(v, str) else v for k, v in preference.items()}
        section_title = {"zh": "生成时的账户交易偏好", "en": "Account preferences at generation",
                         "ko": "생성 시점의 계좌 거래 선호"}[language]
        preference_lines = ["", f"**{section_title}**", "", *format_trading_preference_fields(display, language)]
    return [
        f"**{title} · {cell(s['symbol'])}**", "",
        f"- {account}: {cell(s.get('account_name'))} (#{s['account_id']})",
        f"- {captured}: {cell(s.get('captured_at'))} · {date}: {cell(s.get('as_of'))} · {method}: {cell(str(s.get('cost_method') or na).upper())}",
        f"- {qty}: {amount('quantity')} · {cost}: {amount('avg_cost', currency=local)} · {total}: {amount('total_cost', 2, local)}",
        f"- {price}: {amount('last_price', currency=local)} · {quote_date}: {' · '.join(notes)}",
        f"- {value}: {amount('market_value_base', 2, base)} · {pnl}: {amount('unrealized_pnl_base', 2, base)}"
        + (f" ({amount('unrealized_pnl_pct', 2)}%)" if s.get("unrealized_pnl_pct") is not None else ""),
        *preference_lines, "", f"**{advice}**", "", plan.get("holder_advice") or na, "",
        f"**{risk}**", "", plan.get("risk_control") or na, "",
    ]
