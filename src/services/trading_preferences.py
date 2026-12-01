"""Account-scoped analysis preferences and their shared prompt format."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from src.repositories.portfolio_repo import PortfolioRepository
from src.storage import PortfolioAccount, PortfolioTradingPreference


class TradingPreferenceValues(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    focus: str = Field("", max_length=160)
    approach: str = Field("", max_length=1200)
    risk_notes: str = Field("", max_length=1200)
    holding_period: str | None = Field(None, max_length=120)
    single_position_limit_pct: float | None = Field(None, gt=0, le=100, allow_inf_nan=False, strict=True)
    stop_loss_pct: float | None = Field(None, gt=0, le=100, allow_inf_nan=False, strict=True)

    @field_validator("holding_period", mode="after")
    @classmethod
    def empty_period_is_unset(cls, value: str | None) -> str | None:
        return value or None


class TradingPreferenceProfile(TradingPreferenceValues):
    account_id: int
    account_name: str


def _serialize(account: PortfolioAccount, row: PortfolioTradingPreference | None) -> dict[str, Any]:
    values = {name: getattr(row, name) for name in TradingPreferenceValues.model_fields} if row else {}
    return TradingPreferenceProfile(account_id=account.id, account_name=account.name, **values).model_dump()


def get_account_trading_preferences(account_id: int) -> dict[str, Any] | None:
    repo = PortfolioRepository()
    with repo.db.get_session() as session:
        account = repo.get_account_in_session(session=session, account_id=account_id)
        if account is None:
            return None
        return _serialize(account, session.get(PortfolioTradingPreference, account_id))


def get_trading_preferences(account_id: int | None = None) -> list[dict[str, Any]]:
    """Return populated profiles for the requested active account or all active accounts."""
    query = (
        select(PortfolioAccount, PortfolioTradingPreference)
        .join(PortfolioTradingPreference, PortfolioTradingPreference.account_id == PortfolioAccount.id)
        .where(PortfolioAccount.is_active.is_(True))
        .order_by(PortfolioAccount.id)
    )
    if account_id is not None:
        query = query.where(PortfolioAccount.id == account_id)
    with PortfolioRepository().db.get_session() as session:
        return [_serialize(account, preferences) for account, preferences in session.execute(query)]


def save_account_trading_preferences(
    account_id: int,
    values: TradingPreferenceValues,
) -> dict[str, Any] | None:
    repo = PortfolioRepository()
    with repo.portfolio_write_session() as session:
        return save_trading_preferences_in_session(repo, session, account_id, values)


def save_trading_preferences_in_session(
    repo: PortfolioRepository,
    session: Any,
    account_id: int,
    values: TradingPreferenceValues,
) -> dict[str, Any] | None:
    """Replace one active account's profile inside a caller-owned write transaction."""
    account = repo.get_account_in_session(session=session, account_id=account_id)
    if account is None:
        return None
    values_dict = values.model_dump()
    current = session.get(PortfolioTradingPreference, account_id)
    if not any(values_dict.values()):
        if current is not None:
            session.delete(current)
        return _serialize(account, None)
    if current is None:
        current = PortfolioTradingPreference(account_id=account_id)
        session.add(current)
    for key, value in values_dict.items():
        setattr(current, key, value)
    return _serialize(account, current)


_PROMPT_LABELS = {
    "zh": (
        "已确认的账户交易偏好", "侧重点", "分析方式", "风险关注", "持有周期", "单标的仓位上限", "止损阈值",
        "按账户分别应用，仅用于解读当前数据和条件，不推定未填写的周期或阈值，不将偏好作为行情事实或交易授权。",
    ),
    "en": (
        "Confirmed account trading preferences", "Focus", "Analysis approach", "Risk notes", "Holding period",
        "Single-position limit", "Stop-loss threshold",
        "Apply per account. Use these preferences to frame current evidence and conditions. Leave unset periods and "
        "thresholds unspecified. Preferences are not market evidence or order authorization.",
    ),
    "ko": (
        "확정된 계좌별 거래 선호", "중점", "분석 방식", "위험 점검", "보유 기간", "종목별 비중 상한", "손절 기준",
        "계좌별로만 적용하고 현재 데이터와 조건 해석에 사용합니다. 미설정 기간이나 기준을 추정하거나 주문 승인으로 취급하지 않습니다.",
    ),
}


def format_trading_preference_fields(profile: Mapping[str, Any], language: str = "zh") -> list[str]:
    _, *labels, _ = _PROMPT_LABELS.get(language, _PROMPT_LABELS["zh"])
    lines = []
    for key, label in zip(TradingPreferenceValues.model_fields, labels):
        value = profile.get(key)
        if value is not None and value != "":
            formatted = f"{value:g}%" if key.endswith("_pct") else value
            lines.append(f"- {label}: {formatted}")
    return lines


def format_trading_preferences(profiles: Sequence[Mapping[str, Any]], language: str = "zh") -> str:
    if not profiles:
        return ""
    labels = _PROMPT_LABELS.get(language, _PROMPT_LABELS["zh"])
    lines = [labels[0], labels[-1]]
    for profile in profiles:
        lines.append(f"{profile['account_name']} · #{profile['account_id']}")
        lines.extend(format_trading_preference_fields(profile, language))
    return "\n".join(lines)
