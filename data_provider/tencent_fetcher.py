# -*- coding: utf-8 -*-
"""Tencent direct daily K-line fetcher for A-share fallback routing."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from .realtime_types import RealtimeSource, UnifiedRealtimeQuote, safe_float, safe_int

try:
    import exchange_calendars as xcals
except ImportError:  # pragma: no cover - dependency is present in supported installs
    xcals = None

from .base import BaseFetcher, DataFetchError, STANDARD_COLUMNS, normalize_stock_code, is_bse_code

logger = logging.getLogger(__name__)

_MAX_KLINE_BARS = 800


class TencentFetcher(BaseFetcher):
    """Fetch qfq daily K-line data from Tencent's direct quote endpoint."""

    name = "TencentFetcher"
    # This direct endpoint is the last-resort A-share daily fallback. Keeping
    # it at priority 0 made a single Efinance failure skip the richer built-in
    # fallback chain and try Tencent before AkShare/PyTDX/Baostock/YFinance.
    priority = 5
    allow_empty_daily_data = True

    _KLINE_ENDPOINT = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    _QUOTE_ENDPOINT = "https://qt.gtimg.cn/q"
    _HTTP_TIMEOUT_SECONDS = 8

    def __init__(self) -> None:
        self.priority = _read_tencent_priority()

    # ------------------------------------------------------------------
    # Realtime quote: one batched request covers every tracked symbol and
    # the result is reused for TENCENT_QUOTE_CACHE_SECONDS, so a polling
    # worker evaluating N symbols costs one HTTP round-trip instead of N.
    # ------------------------------------------------------------------
    def get_realtime_quote(self, stock_code: str) -> Optional[UnifiedRealtimeQuote]:
        """Return a TENCENT realtime quote for an A-share symbol."""
        symbol = _to_tencent_symbol(stock_code)
        if not symbol:
            return None
        row = _get_batch_quotes([symbol]).get(symbol)
        if not row or not row.get("price"):
            return None
        return UnifiedRealtimeQuote(
            code=normalize_stock_code(stock_code),
            name=row.get("name") or "",
            source=RealtimeSource.TENCENT,
            price=row["price"],
            change_pct=row.get("pct"),
            change_amount=row.get("change"),
            volume=row.get("volume"),
            amount=row.get("amount"),
            volume_ratio=row.get("volume_ratio"),
            turnover_rate=row.get("turnover"),
            amplitude=row.get("amplitude"),
            open_price=row.get("open"),
            high=row.get("high"),
            low=row.get("low"),
            pre_close=row.get("prev"),
            circ_mv=row.get("circ_mv"),
            total_mv=row.get("total_mv"),
            provider_timestamp=row.get("timestamp"),
            market="cn",
            currency="CNY",
            data_quality="ok",
        )

    def _fetch_raw_data(self, stock_code: str, start_date: str, end_date: str) -> pd.DataFrame:
        symbol = _to_tencent_symbol(stock_code)
        if not symbol:
            raise DataFetchError(f"TencentFetcher unsupported stock code: {stock_code}")

        lookback = _estimate_lookback_days(start_date=start_date, end_date=end_date)
        explicit_start = _format_tencent_date(start_date)
        explicit_end = _format_tencent_date(end_date)
        explicit_window = (
            f"{explicit_start},{explicit_end}"
            if explicit_start and explicit_end
            else ","
        )
        response = requests.get(
            self._KLINE_ENDPOINT,
            params={"param": f"{symbol},day,{explicit_window},{lookback},qfq"},
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json,text/plain,*/*"},
            timeout=self._HTTP_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        payload = response.json()
        rows = _extract_kline_rows(payload, symbol=symbol)
        if not rows:
            logger.info("TencentFetcher empty daily history for %s", stock_code)
            return _empty_daily_frame()

        df = pd.DataFrame(rows)
        first_returned_date = _first_returned_date(df)
        if first_returned_date and _is_capped_history_incomplete(
            first_returned_date=first_returned_date,
            start_date=start_date,
            lookback=lookback,
            returned_rows=len(rows),
        ):
            logger.info(
                "TencentFetcher incomplete capped daily history for %s: first_date=%s requested_start=%s",
                stock_code,
                first_returned_date,
                start_date,
            )
            return _empty_daily_frame()

        df = df[(df["date"] >= start_date) & (df["date"] <= end_date)]
        if df.empty:
            logger.info(
                "TencentFetcher daily history outside requested range for %s: %s~%s",
                stock_code,
                start_date,
                end_date,
            )
            return _empty_daily_frame()
        return df

    def _normalize_data(self, df: pd.DataFrame, stock_code: str) -> pd.DataFrame:
        normalized = df.copy()
        for column in ("open", "high", "low", "close", "volume", "amount"):
            if column in normalized.columns:
                normalized[column] = pd.to_numeric(normalized[column], errors="coerce")
        if "pct_chg" not in normalized.columns:
            normalized["pct_chg"] = normalized["close"].pct_change().fillna(0.0) * 100
        normalized = normalized[["date", "open", "high", "low", "close", "volume", "amount", "pct_chg"]]
        return normalized

    def get_stock_name(self, stock_code: str) -> Optional[str]:
        symbol = _to_tencent_symbol(stock_code)
        if not symbol:
            return None
        try:
            response = requests.get(
                f"{self._QUOTE_ENDPOINT}={symbol}",
                headers={"Referer": "https://finance.qq.com", "User-Agent": "Mozilla/5.0"},
                timeout=self._HTTP_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            response.encoding = "gbk"
            content = response.text.strip()
            data_start = content.find('"')
            data_end = content.rfind('"')
            if data_start == -1 or data_end <= data_start:
                return None
            fields = content[data_start + 1:data_end].split("~")
            if len(fields) <= 2 or fields[2].strip() != symbol[2:]:
                return None
            name = fields[1].strip()
            return name or None
        except Exception:
            logger.debug(
                "TencentFetcher stock name lookup failed for %s",
                stock_code,
                exc_info=True,
            )
            return None


def _to_tencent_symbol(stock_code: str) -> str:
    raw_code = (stock_code or "").strip().upper()
    code = normalize_stock_code(stock_code)
    if not code or not code.isdigit() or len(code) != 6:
        return ""
    if raw_code.startswith(("SH", "SS")) or raw_code.endswith((".SH", ".SS")):
        return f"sh{code}"
    if raw_code.startswith("SZ") or raw_code.endswith(".SZ"):
        return f"sz{code}"
    if raw_code.startswith("BJ") or raw_code.endswith(".BJ"):
        return f"bj{code}"
    if is_bse_code(code):
        return f"bj{code}"
    if code.startswith(("6", "5", "9")):
        return f"sh{code}"
    return f"sz{code}"


_QUOTE_BATCH_TTL_SECONDS = 2.0
_QUOTE_BATCH_LOCK = threading.Lock()
_QUOTE_CACHE: "OrderedDict[str, tuple[float, dict[str, Any]]]" = OrderedDict()
_RECENT_SYMBOLS: "OrderedDict[str, float]" = OrderedDict()
_MAX_BATCH_SYMBOLS = 60


def parse_tencent_quote_timestamp(value: str) -> Optional[str]:
    """Tencent field 30 is exchange-local time, including for the single-symbol endpoint."""
    if len(value) != 14 or not value.isdigit():
        return None
    try:
        local_time = datetime.strptime(value, "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return local_time.replace(tzinfo=ZoneInfo("Asia/Shanghai")).isoformat()


def parse_tencent_volume(fields: list[str], amount_yuan: Optional[float]) -> Optional[int]:
    """Normalize reported volume to shares; Tencent can return shares or 100-share lots."""
    raw_volume = safe_int(fields[6]) if len(fields) > 6 else None
    if raw_volume is None and len(fields) > 36:
        raw_volume = safe_int(fields[36])
    if not raw_volume:
        return raw_volume

    price = safe_float(fields[3])
    turnover_pct = safe_float(fields[38]) if len(fields) > 38 else None
    float_cap_yi = safe_float(fields[44]) if len(fields) > 44 else None
    lot_volume = raw_volume * 100
    if amount_yuan and price and price > 0:
        # A traded share's average price lies inside the session range. If
        # Tencent omits the range, only accept a quote within a factor of two.
        low = safe_float(fields[34]) or price / 2
        high = safe_float(fields[33]) or price * 2
        shares_fit = low <= amount_yuan / raw_volume <= high
        lots_fit = low <= amount_yuan / lot_volume <= high
        if shares_fit != lots_fit:
            return raw_volume if shares_fit else lot_volume
    if price and price > 0 and turnover_pct and turnover_pct > 0 and float_cap_yi and float_cap_yi > 0:
        expected_shares = (float_cap_yi * 100_000_000 / price) * (turnover_pct / 100)
        if abs(raw_volume - expected_shares) <= abs(lot_volume - expected_shares):
            return raw_volume
    return lot_volume


def parse_tencent_amount(fields: list[str]) -> Optional[float]:
    """Prefer the precise yuan turnover in field 35 over the wan-yuan total in field 37."""
    if len(fields) > 35:
        parts = fields[35].split("/")
        if len(parts) >= 3:
            precise_amount = safe_float(parts[2])
            if precise_amount is not None:
                return precise_amount
    amount_wan = safe_float(fields[37]) if len(fields) > 37 else None
    return amount_wan * 10_000 if amount_wan is not None else None


def _parse_quote_line(line: str) -> Optional[tuple[str, dict[str, Any]]]:
    """Parse one `v_sh600410="..."` record into a normalized dict."""
    line = line.strip().rstrip(";")
    if '="' not in line:
        return None
    symbol = line.split("=", 1)[0].strip().removeprefix("v_").lower()
    body = line.split('="', 1)[1].strip('"')
    fields = body.split("~")
    if len(fields) < 50:
        return None

    def num(index: int) -> Optional[float]:
        try:
            return float(fields[index])
        except (TypeError, ValueError, IndexError):
            return None

    price = num(3)
    if not price:
        return None

    circ_mv_yi = num(44)
    total_mv_yi = num(45)
    amount = parse_tencent_amount(fields)
    return symbol, {
        "name": fields[1].strip(),
        "price": price,
        "prev": num(4),
        "open": num(5),
        "high": num(33),
        "low": num(34),
        "change": num(31),
        "pct": num(32),
        "volume": parse_tencent_volume(fields, amount),
        "amount": amount,
        "turnover": num(38),
        "amplitude": num(43),
        "circ_mv": circ_mv_yi * 1e8 if circ_mv_yi is not None else None,
        "total_mv": total_mv_yi * 1e8 if total_mv_yi is not None else None,
        "volume_ratio": num(49),
        "pe_ratio": num(39),
        "timestamp": parse_tencent_quote_timestamp(fields[30].strip()),
    }


def _fetch_quote_text(symbols: list[str]) -> str:
    url = "https://qt.gtimg.cn/q=" + ",".join(symbols)
    response = requests.get(
        url,
        timeout=5,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Referer": "https://gu.qq.com/",
        },
    )
    response.raise_for_status()
    return response.content.decode("gbk", "replace")


def _get_batch_quotes(symbols: list[str]) -> dict[str, dict[str, Any]]:
    """Return cached quotes for symbols, refetching one batch when stale."""
    with _QUOTE_BATCH_LOCK:
        now = time.monotonic()
        fresh = all(
            symbol in _QUOTE_CACHE and now - _QUOTE_CACHE[symbol][0] <= _QUOTE_BATCH_TTL_SECONDS
            for symbol in symbols
        )
        if fresh:
            return {symbol: _QUOTE_CACHE[symbol][1] for symbol in symbols if symbol in _QUOTE_CACHE}

        for symbol in symbols:
            _RECENT_SYMBOLS[symbol] = now
        while len(_RECENT_SYMBOLS) > _MAX_BATCH_SYMBOLS:
            _RECENT_SYMBOLS.popitem(last=False)
        batch = list(dict.fromkeys([*_RECENT_SYMBOLS.keys(), *symbols]))[:_MAX_BATCH_SYMBOLS]

        try:
            text = _fetch_quote_text(batch)
        except Exception as exc:  # noqa: BLE001 - preserve still-fresh rows in a mixed batch
            logger.warning("Tencent batch quote request failed: %s", exc)
            text = ""

        fetched: dict[str, dict[str, Any]] = {}
        for line in text.split(";"):
            parsed = _parse_quote_line(line)
            if parsed:
                fetched[parsed[0]] = parsed[1]
        stamp = time.monotonic()
        for symbol, row in fetched.items():
            _QUOTE_CACHE[symbol] = (stamp, row)
        while len(_QUOTE_CACHE) > 200:
            _QUOTE_CACHE.popitem(last=False)
        if fetched:
            logger.debug("Tencent batch quote refreshed %d symbol(s)", len(fetched))
        return {
            symbol: _QUOTE_CACHE[symbol][1] for symbol in symbols
            if symbol in _QUOTE_CACHE and stamp - _QUOTE_CACHE[symbol][0] <= _QUOTE_BATCH_TTL_SECONDS
        }


def _read_tencent_priority() -> int:
    raw_value = os.getenv("TENCENT_PRIORITY", "5")
    try:
        return int(str(raw_value).strip())
    except (TypeError, ValueError):
        logger.warning(
            "TENCENT_PRIORITY=%r is not a valid integer; falling back to 5",
            raw_value,
        )
        return 5


def _estimate_lookback_days(*, start_date: str, end_date: str) -> int:
    try:
        start = datetime.strptime(start_date, "%Y-%m-%d")
        end = datetime.strptime(end_date, "%Y-%m-%d")
        calendar_days = max(1, (end - start).days + 1)
    except ValueError:
        calendar_days = 90
    # Trading days are sparse over calendar days; add margin for holidays/suspensions.
    return max(30, min(_MAX_KLINE_BARS, int(calendar_days * 1.8) + 20))


def _empty_daily_frame() -> pd.DataFrame:
    return pd.DataFrame(columns=STANDARD_COLUMNS)


def _first_returned_date(df: pd.DataFrame) -> Optional[str]:
    if "date" not in df.columns or df.empty:
        return None
    dates = pd.to_datetime(df["date"], errors="coerce").dropna()
    if dates.empty:
        return None
    return dates.min().strftime("%Y-%m-%d")


def _is_capped_history_incomplete(
    *,
    first_returned_date: str,
    start_date: str,
    lookback: int,
    returned_rows: int,
) -> bool:
    hit_cap = lookback >= _MAX_KLINE_BARS and returned_rows >= _MAX_KLINE_BARS
    if not hit_cap:
        return False
    try:
        first = datetime.strptime(first_returned_date, "%Y-%m-%d")
        requested_start = datetime.strptime(start_date, "%Y-%m-%d")
    except ValueError:
        return False
    return first > _first_trading_date_on_or_after(requested_start)


def _first_trading_date_on_or_after(start_date: datetime) -> datetime:
    if xcals is not None:
        try:
            cal = xcals.get_calendar("XSHG")
            session = cal.date_to_session(start_date.date(), direction="next")
            return datetime.combine(session.date(), datetime.min.time())
        except Exception:
            pass

    current = start_date
    while current.weekday() >= 5:
        current += timedelta(days=1)
    return current


def _format_tencent_date(date_text: str) -> Optional[str]:
    try:
        return datetime.strptime(date_text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


def _is_star_market(symbol: str) -> bool:
    """Return True for STAR Market codes (688xxx, and 689xxx CDRs).

    Accepts Tencent symbols (``sh688111``), bare codes (``688111``) and
    suffixed codes (``688111.SH``).
    """
    code = (symbol or "").strip().lower()
    if code[:2] in ("sh", "sz", "bj"):
        code = code[2:]
    return code.startswith(("688", "689"))


def _lots_to_shares(volume: Any, symbol: str = "") -> Any:
    """Convert Tencent daily K-line volume to shares.

    Tencent reports volume in lots (手, 100 shares) for most A-shares, but in
    shares (股) for STAR Market stocks (688/689). Multiplying STAR Market volume
    by 100 inflates it 100x (Refs #2350).
    """
    try:
        value = float(volume)
    except (TypeError, ValueError):
        return volume
    return value if _is_star_market(symbol) else value * 100


def _extract_kline_rows(payload: dict[str, Any], *, symbol: str) -> list[dict[str, Any]]:
    data = payload.get("data") if isinstance(payload, dict) else None
    item = data.get(symbol) if isinstance(data, dict) else None
    if not isinstance(item, dict):
        return []
    rows = item.get("qfqday") or item.get("day") or []
    result: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        amount: Optional[Any] = row[6] if len(row) > 6 else None
        result.append(
            {
                "date": str(row[0]),
                "open": row[1],
                "close": row[2],
                "high": row[3],
                "low": row[4],
                "volume": _lots_to_shares(row[5], symbol),
                "amount": amount,
            }
        )
    return result
