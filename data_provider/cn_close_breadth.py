"""Dated Shanghai/Shenzhen A-share closing breadth from Legu's public market activity page."""
from datetime import date, datetime, time
import logging
import re
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
import requests


logger = logging.getLogger(__name__)
SOURCE = "乐咕乐股·沪深A股市场赚钱效应"
URL = "https://legulegu.com/stockdata/market-activity"
_FIELDS = {"上涨": "up_count", "下跌": "down_count", "平盘": "flat_count",
           "涨停": "limit_up_count", "跌停": "limit_down_count"}


def _parse_close(page: bytes, target: date) -> dict:
    soup = BeautifulSoup(page, "lxml", from_encoding="utf-8")
    stamp = soup.select_one(".market-activity-meta .market-activity-time")
    if stamp is None:
        return {}
    try:
        local = datetime.strptime(stamp.get_text(strip=True), "%Y-%m-%d %H:%M:%S").replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    except ValueError:
        return {}
    if local.date() != target or local.time() < time(15):
        return {}

    activity_tables = soup.select(".market-activity-chart-right-side-table table")
    for table in activity_tables or soup.find_all("table"):
        counts = {}
        for row in table.find_all("tr"):
            cells = row.find_all(["td", "th"], recursive=False)
            for label, raw in zip(cells[::2], cells[1::2]):
                field = _FIELDS.get(label.get_text(strip=True))
                if field is None:
                    continue
                value = raw.get_text(strip=True)
                if field in counts:
                    counts[field] = None  # conflicting/ambiguous layout
                elif re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)", value):
                    counts[field] = int(value.replace(",", ""))
                else:
                    counts[field] = None
        if not activity_tables and not {"up_count", "down_count", "flat_count"}.issubset(counts):
            continue
        if all(counts.get(key) == 0 for key in ("up_count", "down_count", "flat_count")):
            return {}
        for limit, breadth in (("limit_up_count", "up_count"), ("limit_down_count", "down_count")):
            if counts.get(limit) is not None and counts.get(breadth) is not None and counts[limit] > counts[breadth]:
                counts[limit] = None
        fields = {key: SOURCE for key, value in counts.items() if value is not None}
        if fields:
            return {**counts, "trade_date": target.isoformat(), "provider_timestamp": local.isoformat(),
                    "source": SOURCE, "source_url": URL, "scope": "沪深A股（停牌另列）", "field_sources": fields}
    return {}


def get_cn_close_breadth(trade_date: str | date) -> dict:
    """Return only the requested session's closing values; upstream publishes the latest close."""
    try:
        target = date.fromisoformat(trade_date) if isinstance(trade_date, str) else trade_date
        # Match the request used by AkShare's stock_market_activity_legu adapter,
        # with bounded I/O and named fields instead of positional table columns.
        from akshare.utils.cons import headers

        response = requests.get(URL, headers=headers, timeout=(3, 5))
        response.raise_for_status()
        return _parse_close(response.content, target)
    except (requests.RequestException, ValueError) as exc:
        logger.info("Dated A-share breadth unavailable for %s (%s)", trade_date, type(exc).__name__)
        return {}
