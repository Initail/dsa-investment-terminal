# -*- coding: utf-8 -*-
"""
AkShare fundamental adapter (fail-open).

This adapter intentionally uses capability probing against multiple AkShare
endpoint candidates. It should never raise to caller; partial data is allowed.
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections import OrderedDict
from contextvars import ContextVar
from functools import partial
from threading import Lock
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

logger = logging.getLogger(__name__)

# Each analysis supplies its own bounded runner. Direct adapter callers retain
# sequential reads. The callback is scoped to one call, never to a shared instance.
fundamental_frame_runner = ContextVar("fundamental_frame_runner", default=None)
fundamental_frame_deadline = ContextVar("fundamental_frame_deadline", default=None)

_DIVIDEND_KEYWORD_MAP: Dict[str, List[str]] = {
    "per_share": [
        "每股派息",
        "每股现金红利",
        "每股分红",
        "每股派现",
        "派现(元/股)",
        "派息(元/股)",
        "税前派息(元/股)",
        "现金分红(税前)",
    ],
    "plan_text": [
        "分配方案",
        "分红方案",
        "实施方案",
        "派息方案",
        "方案",
        "预案",
        "方案说明",
    ],
    "ex_dividend_date": ["除权除息日", "除息日", "除权日", "除权除息", "除息日期"],
    "record_date": ["股权登记日", "登记日"],
    "announce_date": ["公告日期", "公告日", "实施公告日", "预案公告日"],
    "report_date": ["报告期", "报告日期", "截止日期", "统计截止日期"],
}


def _safe_float(value: Any) -> Optional[float]:
    """Best-effort float conversion."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    s = str(value).strip().replace(",", "").replace("%", "")
    if not s:
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _safe_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _safe_datetime(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    try:
        parsed = pd.to_datetime(value)
    except Exception:
        return None
    if pd.isna(parsed):
        return None
    try:
        return parsed.to_pydatetime()
    except Exception:
        return None


def _normalize_code(raw: Any) -> str:
    s = _safe_str(raw).upper()
    if "." in s:
        s = s.split(".", 1)[0]
    s = re.sub(r"^(SH|SZ|BJ)", "", s)
    return s


def _pick_by_keywords(row: pd.Series, keywords: List[str]) -> Optional[Any]:
    """
    Return first non-empty row value whose column name contains any keyword.
    """
    for col in row.index:
        col_s = str(col)
        if any(k in col_s for k in keywords):
            val = row.get(col)
            if val is not None and str(val).strip() not in ("", "-", "nan", "None"):
                return val
    return None


def _parse_dividend_plan_to_per_share(plan_text: str) -> Optional[float]:
    """Parse per-share cash dividend from Chinese plan text."""
    text = _safe_str(plan_text)
    if not text:
        return None

    for pattern in (
        r"(?:每)?\s*10\s*股?\s*派(?:发)?\s*([0-9]+(?:\.[0-9]+)?)\s*元",
        r"10\s*派\s*([0-9]+(?:\.[0-9]+)?)\s*元",
    ):
        match = re.search(pattern, text)
        if match:
            parsed = _safe_float(match.group(1))
            if parsed is not None and parsed > 0:
                return parsed / 10.0

    match_per_share = re.search(r"每\s*股\s*派(?:发)?\s*([0-9]+(?:\.[0-9]+)?)\s*元", text)
    if match_per_share:
        parsed = _safe_float(match_per_share.group(1))
        if parsed is not None and parsed > 0:
            return parsed
    return None


def _extract_cash_dividend_per_share(row: pd.Series) -> Optional[float]:
    """Extract pre-tax cash dividend per share from a row."""
    plan_text = _safe_str(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["plan_text"]))
    # Keep pre-tax semantics; skip explicit after-tax plans unless pre-tax marker exists.
    if "税后" in plan_text and "税前" not in plan_text and "含税" not in plan_text:
        return None

    direct = _safe_float(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["per_share"]))
    if direct is not None and direct > 0:
        return direct
    return _parse_dividend_plan_to_per_share(plan_text)


def _filter_rows_by_code(
    df: pd.DataFrame, stock_code: str, *, require_code: bool = False,
) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    code_cols = [c for c in df.columns if any(k in str(c) for k in ("代码", "股票代码", "证券代码", "symbol", "ts_code"))]
    if not code_cols:
        if require_code:
            raise ValueError("Market-wide result is missing a stock code column")
        return df

    target = _normalize_code(stock_code)
    for col in code_cols:
        try:
            series = df[col].astype(str).map(_normalize_code)
            filtered = df[series == target]
            if not filtered.empty:
                return filtered
        except Exception:
            continue
    return pd.DataFrame()


def _recent_report_dates(now: Optional[datetime] = None) -> List[str]:
    """Bound report-period fallback to the two most recently completed quarters."""
    now = now or datetime.now()
    quarter_start = datetime(now.year, (now.month - 1) // 3 * 3 + 1, 1)
    dates = []
    for _ in range(2):
        end = quarter_start - timedelta(days=1)
        dates.append(end.strftime("%Y%m%d"))
        quarter_start = datetime(end.year, (end.month - 1) // 3 * 3 + 1, 1)
    return dates


def _normalize_report_date(value: Any) -> Optional[str]:
    parsed = _safe_datetime(value)
    return parsed.date().isoformat() if parsed else None


def _earnings_forecast_summary(row: pd.Series) -> str:
    """Read disclosure text by exact column, never an announcement date/rate."""
    for column in ("业绩变动", "业绩变动原因", "预告类型", "预告", "摘要"):
        value = row.get(column)
        if isinstance(value, str) and value.strip().lower() not in ("", "-", "nan", "none", "nat", "<na>"):
            return value.strip()[:200]
    return ""


def _earnings_quick_summary(row: pd.Series) -> str:
    """Summarize AkShare's numeric quick-report columns, excluding metadata."""
    fields = (
        ("营业收入-营业收入", "营业收入", "元"),
        ("营业收入-同比增长", "营收同比", "%"),
        ("净利润-净利润", "净利润", "元"),
        ("净利润-同比增长", "净利润同比", "%"),
        ("每股收益", "每股收益", "元"),
        ("净资产收益率", "净资产收益率", "%"),
    )
    parts = []
    for column, label, unit in fields:
        value = _safe_float(row.get(column))
        if value is not None and math.isfinite(value):
            parts.append(f"{label}{value:.12g}{unit}")
    return "；".join(parts)[:200]


def _build_dividend_payload(
    dividend_df: pd.DataFrame,
    stock_code: str,
    max_events: int = 5,
) -> Dict[str, Any]:
    work_df = _filter_rows_by_code(dividend_df, stock_code)
    if work_df.empty:
        return {}

    now_date = datetime.now().date()
    ttm_start_date = now_date - timedelta(days=365)
    dedupe_keys = set()
    events: List[Dict[str, Any]] = []

    for _, row in work_df.iterrows():
        if not isinstance(row, pd.Series):
            continue
        ex_dt = _safe_datetime(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["ex_dividend_date"]))
        record_dt = _safe_datetime(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["record_date"]))
        announce_dt = _safe_datetime(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["announce_date"]))
        event_dt = ex_dt or record_dt or announce_dt
        if event_dt is None:
            continue
        event_date = event_dt.date()
        if event_date > now_date:
            continue

        per_share = _extract_cash_dividend_per_share(row)
        if per_share is None or per_share <= 0:
            continue

        dedupe_key = (event_date.isoformat(), round(per_share, 6))
        if dedupe_key in dedupe_keys:
            continue
        dedupe_keys.add(dedupe_key)

        events.append(
            {
                "event_date": event_date.isoformat(),
                "ex_dividend_date": ex_dt.date().isoformat() if ex_dt else None,
                "record_date": record_dt.date().isoformat() if record_dt else None,
                "announcement_date": announce_dt.date().isoformat() if announce_dt else None,
                "cash_dividend_per_share": round(per_share, 6),
                "is_pre_tax": True,
            }
        )

    if not events:
        return {}

    events.sort(key=lambda item: item.get("event_date") or "", reverse=True)
    ttm_events: List[Dict[str, Any]] = []
    for item in events:
        event_dt = _safe_datetime(item.get("event_date"))
        if event_dt is None:
            continue
        event_date = event_dt.date()
        if ttm_start_date <= event_date <= now_date:
            ttm_events.append(item)

    return {
        "events": events[:max(1, max_events)],
        "ttm_event_count": len(ttm_events),
        "ttm_cash_dividend_per_share": (
            round(sum(float(item.get("cash_dividend_per_share") or 0.0) for item in ttm_events), 6)
            if ttm_events else None
        ),
        "coverage": "cash_dividend_pre_tax",
        "as_of": now_date.isoformat(),
    }


def _extract_latest_row(df: pd.DataFrame, stock_code: str) -> Optional[pd.Series]:
    """
    Select the most relevant row for the given stock.
    """
    if df is None or df.empty:
        return None

    code_cols = [c for c in df.columns if any(k in str(c) for k in ("代码", "股票代码", "证券代码", "ts_code", "symbol"))]
    target = _normalize_code(stock_code)
    if code_cols:
        for col in code_cols:
            try:
                series = df[col].astype(str).map(_normalize_code)
                matched = df[series == target]
                if not matched.empty:
                    return matched.iloc[0]
            except Exception:
                continue
        return None

    # Fallback: use latest row
    return df.iloc[0]


def _financial_abstract_row(df: pd.DataFrame) -> Optional[pd.Series]:
    """Normalize Sina's metric rows and report-period columns into one row."""
    periods = [c for c in df.columns if re.fullmatch(r"\d{8}", str(c)) and _normalize_report_date(str(c))]
    if not periods:
        return None
    period = max(periods, key=str)
    metrics = df.drop_duplicates(subset=["指标"]).set_index("指标")[period]
    # Include AkShare's unit-bearing labels; exact aliases keep percentages
    # separate from amounts and preserve qualifiers such as weighted ROE.
    aliases = {
        "营业总收入": ["营业总收入", "营业收入", "营业总收入(元)"],
        "归母净利润": ["归母净利润", "归属于母公司股东的净利润", "归属净利润(元)"],
        "经营活动产生的现金流量净额": [
            "经营活动产生的现金流量净额", "经营活动产生的现金流量净额(元)", "经营现金流量净额(元)", "经营现金流量净额",
        ],
        "营业收入同比": ["营业总收入同比增长率", "营业收入同比增长率", "营业总收入同比增长(%)", "营业总收入增长率"],
        "净利润同比": ["净利润同比增长率", "归母净利润同比增长率", "归属净利润同比增长(%)", "归属母公司净利润增长率"],
        "净资产收益率": ["净资产收益率", "净资产收益率(加权)", "净资产收益率(%)", "净资产收益率(加权)(%)", "净资产收益率(ROE)"],
        "毛利率": ["销售毛利率", "毛利率", "销售毛利率(%)"],
    }
    values = {"报告期": str(period)}
    for key, names in aliases.items():
        for name in names:
            value = _safe_float(metrics.get(name))
            if value is not None and math.isfinite(value):
                values[key] = value
                break
    return pd.Series(values)


class AkshareFundamentalAdapter:
    """AkShare adapter for fundamentals, capital flow and dragon-tiger signals."""

    _market_frames = OrderedDict()
    _market_frames_lock = Lock()
    _market_frame_sources = {"stock_sector_fund_flow_rank", "stock_yjyg_em", "stock_yjkb_em", "stock_institute_hold"}

    def _fetch_frame(self, name, fn, kwargs):
        if name not in self._market_frame_sources:
            return fn(**kwargs)
        # These endpoints return an entire market table. Filter by the requested
        # symbol only after reading the completed table, including on cache hits.
        key = (fn, tuple(sorted(kwargs.items())))
        with self._market_frames_lock:
            hit = self._market_frames.get(key)
            if hit and time.monotonic() - hit[0] < 300:
                self._market_frames.move_to_end(key)
                return hit[1]
        frame = fn(**kwargs)
        if isinstance(frame, pd.DataFrame) and not frame.empty:
            with self._market_frames_lock:
                self._market_frames[key] = (time.monotonic(), frame)
                self._market_frames.move_to_end(key)
                while len(self._market_frames) > 12:
                    self._market_frames.popitem(last=False)
        return frame

    def _read_frames(self, groups):
        runner = fundamental_frame_runner.get()
        if runner is None:
            return {name: read() for name, read in groups.items()}
        return runner(groups)

    def get_sina_industry_rankings(self, top_n: int = 5):
        """Return industry price changes from Sina's single market-wide table."""
        frame, _, _ = self._call_df_candidates([("stock_sector_spot", {"indicator": "新浪行业"})])
        if frame is None or not {"板块", "涨跌幅"}.issubset(frame.columns):
            return [], []
        sectors = frame[["板块", "涨跌幅"]].rename(columns={"板块": "name", "涨跌幅": "change_pct"}).copy()
        sectors["change_pct"] = pd.to_numeric(sectors["change_pct"], errors="coerce")
        sectors = sectors[sectors["name"].map(lambda name: isinstance(name, str) and bool(name.strip()))]
        sectors = sectors[sectors["change_pct"].between(-math.inf, math.inf, inclusive="neither")]
        return (sectors.nlargest(top_n, "change_pct").to_dict("records"),
                sectors.nsmallest(top_n, "change_pct").to_dict("records"))

    def _call_df_candidates(
        self,
        candidates: List[Tuple[str, Dict[str, Any]]],
        *,
        stock_code: Optional[str] = None,
    ) -> Tuple[Optional[pd.DataFrame], Optional[str], List[str]]:
        errors: List[str] = []
        try:
            import akshare as ak
        except Exception as exc:
            return None, None, [f"import_akshare:{type(exc).__name__}"]

        for func_name, kwargs in candidates:
            deadline = fundamental_frame_deadline.get()
            if deadline is not None and time.monotonic() >= deadline:
                errors.append(f"{func_name}:deadline")
                break
            fn = getattr(ak, func_name, None)
            if fn is None:
                continue
            try:
                df = self._fetch_frame(func_name, fn, kwargs)
                if isinstance(df, pd.Series):
                    df = df.to_frame().T
                if isinstance(df, pd.DataFrame) and not df.empty and stock_code is not None:
                    # Market-wide endpoints must contain the requested stock.
                    # A nonempty table for other stocks must not stop fallback.
                    df = _filter_rows_by_code(df, stock_code, require_code=True)
                if isinstance(df, pd.DataFrame) and not df.empty:
                    if func_name == "stock_gdfx_top_10_em" and kwargs.get("date"):
                        df = df.copy(deep=False)
                        df.attrs["report_date"] = _normalize_report_date(kwargs["date"])
                    elif func_name == "stock_institute_hold" and re.fullmatch(r"\d{4}[1-4]", str(kwargs.get("symbol"))):
                        quarter = str(kwargs["symbol"])
                        month = int(quarter[-1]) * 3
                        period = pd.Period(f"{quarter[:4]}-{month:02d}", freq="M")
                        df = df.copy(deep=False)
                        df.attrs["report_date"] = period.end_time.date().isoformat()
                    return df, func_name, errors
            except Exception as exc:
                errors.append(f"{func_name}:{type(exc).__name__}")
                continue
        return None, None, errors

    def get_fundamental_bundle(self, stock_code: str) -> Dict[str, Any]:
        """
        Return normalized fundamental blocks from AkShare with partial tolerance.
        """
        result: Dict[str, Any] = {
            "status": "not_supported",
            "growth": {},
            "earnings": {},
            "institution": {},
            "source_chain": [],
            "errors": [],
        }

        # Reuse the provider's market mapping after package initialization;
        # importing it at module scope would cycle through data_provider.base.
        from .akshare_fetcher import _to_sina_tx_symbol

        shareholder_symbol = _to_sina_tx_symbol(stock_code)
        stock_code = _normalize_code(stock_code)
        report_dates = _recent_report_dates()

        read = self._call_df_candidates
        frames = self._read_frames({
            "financial": partial(read, [
                ("stock_financial_abstract", {"symbol": stock_code}),
                ("stock_financial_analysis_indicator", {"symbol": stock_code}),
            ]),
            "forecast": partial(read, [("stock_yjyg_em", {"date": d}) for d in report_dates], stock_code=stock_code),
            "quick": partial(read, [("stock_yjkb_em", {"date": d}) for d in report_dates], stock_code=stock_code),
            "dividend": partial(read, [
                ("stock_fhps_detail_em", {"symbol": stock_code}),
                ("stock_history_dividend_detail", {"symbol": stock_code, "indicator": "分红", "date": ""}),
                ("stock_dividend_cninfo", {"symbol": stock_code}),
            ]),
            "institution": partial(read, [
                ("stock_institute_hold", {"symbol": f"{d[:4]}{int(d[4:6]) // 3}"}) for d in report_dates
            ], stock_code=stock_code),
            "top10": partial(read, [
                ("stock_gdfx_top_10_em", {"symbol": shareholder_symbol, "date": d}) for d in report_dates
            ]),
        })
        fin_df, fin_source, fin_errors = frames["financial"]
        result["errors"].extend(fin_errors)
        if fin_df is not None:
            row = _financial_abstract_row(fin_df) if "指标" in fin_df else _extract_latest_row(fin_df, stock_code)
            if row is not None:
                revenue_yoy = _safe_float(_pick_by_keywords(row, ["营业收入同比", "营收同比", "收入同比", "同比增长"]))
                profit_yoy = _safe_float(_pick_by_keywords(row, ["净利润同比", "净利同比", "归母净利润同比"]))
                roe = _safe_float(_pick_by_keywords(row, ["净资产收益率", "ROE", "净资产收益"]))
                gross_margin = _safe_float(_pick_by_keywords(row, ["毛利率"]))
                report_date = _normalize_report_date(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["report_date"]))
                is_wide = "指标" in fin_df
                revenue = _safe_float(
                    row.get("营业总收入") if is_wide else _pick_by_keywords(row, ["营业总收入", "营业收入", "营收"])
                )
                net_profit_parent = _safe_float(
                    row.get("归母净利润") if is_wide else _pick_by_keywords(row, ["归母净利润", "母公司股东净利润", "净利润"])
                )
                operating_cash_flow = _safe_float(
                    _pick_by_keywords(row, ["经营活动产生的现金流量净额", "经营现金流", "经营活动现金流"])
                )
                growth_payload = {
                    "revenue_yoy": revenue_yoy,
                    "net_profit_yoy": profit_yoy,
                    "roe": roe,
                    "gross_margin": gross_margin,
                }
                financial_report_payload = {
                    "report_date": report_date,
                    "revenue": revenue,
                    "net_profit_parent": net_profit_parent,
                    "operating_cash_flow": operating_cash_flow,
                    "roe": roe,
                }
                if any(v is not None for k, v in financial_report_payload.items() if k != "report_date"):
                    result["earnings"]["financial_report"] = financial_report_payload
                if any(v is not None for v in growth_payload.values()):
                    result["growth"] = growth_payload
                if result["growth"] or result["earnings"].get("financial_report"):
                    result["source_chain"].append(f"growth:{fin_source}")

        # Earnings forecast
        forecast_df, forecast_source, forecast_errors = frames["forecast"]
        result["errors"].extend(forecast_errors)
        if forecast_df is not None:
            row = _extract_latest_row(forecast_df, stock_code)
            if row is not None:
                summary = _earnings_forecast_summary(row)
                if summary:
                    result["earnings"]["forecast_summary"] = summary
                    result["source_chain"].append(f"earnings_forecast:{forecast_source}")

        # Earnings quick report
        quick_df, quick_source, quick_errors = frames["quick"]
        result["errors"].extend(quick_errors)
        if quick_df is not None:
            row = _extract_latest_row(quick_df, stock_code)
            if row is not None:
                summary = _earnings_quick_summary(row)
                if summary:
                    result["earnings"]["quick_report_summary"] = summary
                    result["source_chain"].append(f"earnings_quick:{quick_source}")

        # Dividend details (cash dividend, pre-tax)
        dividend_df, dividend_source, dividend_errors = frames["dividend"]
        result["errors"].extend(dividend_errors)
        if dividend_df is not None:
            dividend_payload = _build_dividend_payload(dividend_df, stock_code, max_events=5)
            if dividend_payload:
                result["earnings"]["dividend"] = dividend_payload
                result["source_chain"].append(f"dividend:{dividend_source}")

        # Institution / top shareholders
        inst_df, inst_source, inst_errors = frames["institution"]
        result["errors"].extend(inst_errors)
        if inst_df is not None:
            row = _extract_latest_row(inst_df, stock_code)
            if row is not None:
                disclosed = {}
                for column, field in (
                    ("机构数", "institution_count"), ("机构数变化", "institution_count_change"),
                    ("持股比例", "institution_holding_pct"), ("占流通股比例", "institution_float_holding_pct"),
                ):
                    value = _safe_float(row.get(column))
                    if value is not None and math.isfinite(value):
                        disclosed[field] = value
                if disclosed:
                    result["institution"].update(disclosed)
                    if inst_df.attrs.get("report_date"):
                        result["institution"]["institution_report_date"] = inst_df.attrs["report_date"]
                    result["source_chain"].append(f"institution:{inst_source}")

        top10_df, top10_source, top10_errors = frames["top10"]
        result["errors"].extend(top10_errors)
        if top10_df is not None:
            row = _extract_latest_row(top10_df, stock_code)
            if row is not None:
                holders = []
                for _, holder in _filter_rows_by_code(top10_df, stock_code).head(10).iterrows():
                    name = holder.get("股东名称")
                    shares = _safe_float(holder.get("持股数"))
                    if isinstance(name, str) and name.strip() and shares is not None and math.isfinite(shares):
                        holders.append({"name": name.strip(), "shares": shares})
                if holders:
                    result["institution"]["top_holders"] = holders
                    if top10_df.attrs.get("report_date"):
                        result["institution"]["holder_report_date"] = top10_df.attrs["report_date"]
                elif len(top10_df) == 1:
                    holder_change = _safe_float(row.get("增减"))
                    if holder_change is not None and math.isfinite(holder_change):
                        result["institution"]["top10_holder_change"] = holder_change
                if holders or "top10_holder_change" in result["institution"]:
                    result["source_chain"].append(f"top10:{top10_source}")

        result["block_errors"] = {
            "growth": fin_errors, "earnings": fin_errors + forecast_errors + quick_errors + dividend_errors,
            "institution": inst_errors + top10_errors,
        }
        prefixes = {"growth": ("growth:",), "earnings": ("earnings_", "dividend:"),
                    "institution": ("institution:", "top10:")}
        if result["earnings"].get("financial_report"):
            prefixes["earnings"] += ("growth:",)
        durations = {source: frame.attrs["read_duration_ms"] for frame, source, _ in frames.values()
                     if frame is not None and "read_duration_ms" in frame.attrs}
        result["block_sources"] = {
            block: [
                {"provider": entry, "result": "ok", "duration_ms": durations[entry.split(":", 1)[1]]}
                if entry.split(":", 1)[1] in durations else entry
                for entry in result["source_chain"] if entry.startswith(allowed)
            ]
            for block, allowed in prefixes.items()
        }

        has_content = bool(result["growth"] or result["earnings"] or result["institution"])
        result["status"] = "partial" if has_content else "not_supported"
        return result

    def get_capital_flow(self, stock_code: str, top_n: int = 5) -> Dict[str, Any]:
        """
        Return stock + sector capital flow.
        """
        result: Dict[str, Any] = {
            "status": "not_supported",
            "stock_flow": {},
            "sector_rankings": {"top": [], "bottom": []},
            "source_chain": [],
            "errors": [],
        }

        from .akshare_fetcher import _to_sina_tx_symbol

        market = _to_sina_tx_symbol(stock_code)[:2]
        stock_code = _normalize_code(stock_code)
        frames = self._read_frames({
            "individual_flow": partial(self._call_df_candidates, [
                ("stock_individual_fund_flow", {"stock": stock_code, "market": market}),
            ]),
            "sector_flow": partial(self._call_df_candidates, [("stock_sector_fund_flow_rank", {})]),
        })
        stock_df, stock_source, stock_errors = frames["individual_flow"]
        result["errors"].extend(stock_errors)
        if stock_df is not None and "日期" in stock_df:
            dates = pd.to_datetime(stock_df["日期"], errors="coerce")
            if dates.notna().any():
                row = stock_df.loc[dates.idxmax()]
                net_inflow = _safe_float(row.get("主力净流入-净额"))
                if net_inflow is not None and math.isfinite(net_inflow):
                    result["stock_flow"] = {
                        "main_net_inflow": net_inflow,
                        "inflow_5d": None,
                        "inflow_10d": None,
                    }
                    result["stock_flow_date"] = dates.max().date().isoformat()
                    result["source_chain"].append(f"capital_stock:{stock_source}")

        sector_df, sector_source, sector_errors = frames["sector_flow"]
        result["errors"].extend(sector_errors)
        if sector_df is not None:
            name_col = next((c for c in sector_df.columns if any(k in str(c) for k in ("板块", "行业", "名称", "name"))), None)
            flow_col = "今日主力净流入-净额" if "今日主力净流入-净额" in sector_df else None
            if name_col and flow_col:
                work_df = sector_df[[name_col, flow_col]].copy()
                work_df[flow_col] = pd.to_numeric(work_df[flow_col], errors="coerce")
                work_df = work_df.loc[work_df[flow_col].between(-math.inf, math.inf, inclusive="neither")]
                top_df = work_df.nlargest(top_n, flow_col)
                bottom_df = work_df.nsmallest(top_n, flow_col)
                result["sector_rankings"] = {
                    "top": [{"name": _safe_str(r[name_col]), "net_inflow": float(r[flow_col])} for _, r in top_df.iterrows()],
                    "bottom": [{"name": _safe_str(r[name_col]), "net_inflow": float(r[flow_col])} for _, r in bottom_df.iterrows()],
                }
                result["source_chain"].append(f"capital_sector:{sector_source}")

        has_content = bool(result["stock_flow"] or result["sector_rankings"]["top"] or result["sector_rankings"]["bottom"])
        result["status"] = "partial" if has_content else "not_supported"
        return result

    def get_dragon_tiger_flag(self, stock_code: str, lookback_days: int = 20) -> Dict[str, Any]:
        """
        Return dragon-tiger signal in lookback window.
        """
        result: Dict[str, Any] = {
            "status": "not_supported",
            "is_on_list": None,
            "recent_count": None,
            "latest_date": None,
            "source_chain": [],
            "errors": [],
        }

        from src.core.trading_calendar import get_market_now

        today = get_market_now("cn").date()
        start = today - timedelta(days=max(1, lookback_days) - 1)
        df, source, errors = self._call_df_candidates([
            ("stock_lhb_stock_detail_date_em", {"symbol": _normalize_code(stock_code)}),
            ("stock_lhb_detail_em", {
                "start_date": start.strftime("%Y%m%d"), "end_date": today.strftime("%Y%m%d"),
            }),
        ])
        result["errors"].extend(errors)
        if df is None:
            return result

        # Try code filter
        code_cols = [c for c in df.columns if any(k in str(c) for k in ("代码", "股票代码", "证券代码"))]
        target = _normalize_code(stock_code)
        matched = pd.DataFrame()
        for col in code_cols:
            try:
                series = df[col].astype(str).map(_normalize_code)
                cur = df[series == target]
                if not cur.empty:
                    matched = cur
                    break
            except Exception:
                continue
        if matched.empty:
            result["source_chain"].append(f"dragon_tiger:{source}")
            if code_cols and source != "stock_lhb_stock_detail_date_em":
                result.update(status="ok", is_on_list=False, recent_count=0)
            else:
                result["status"] = "partial"
            return result

        date_col = next((c for c in ("交易日", "上榜日", "日期", "交易日期") if c in matched), None)
        parsed = pd.to_datetime(matched[date_col], errors="coerce") if date_col else None
        if parsed is not None and parsed.notna().all():
            recent = {d for d in parsed.dt.date if start <= d <= today}
            result.update(status="ok", is_on_list=bool(recent), recent_count=len(recent),
                          latest_date=max(recent).isoformat() if recent else None)
        else:
            result["status"] = "partial"
        result["source_chain"].append(f"dragon_tiger:{source}")
        return result
