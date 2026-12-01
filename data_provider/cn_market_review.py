"""Session-dated mainland index closes and exchange-wide stock turnover."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import logging
import math

import requests


logger = logging.getLogger(__name__)
_MAIN_INDICES = (
    ('sh000001', '上证指数'), ('sz399001', '深证成指'), ('sz399006', '创业板指'),
    ('sh000688', '科创50'), ('sh000016', '上证50'), ('sh000300', '沪深300'),
)


def _get_json(url, params, referer):
    response = requests.get(url, params=params, headers={'Referer': referer, 'User-Agent': 'Mozilla/5.0'},
                            timeout=(3, 5))
    response.raise_for_status()
    return response.json()


def _single(values):
    """Missing or duplicate observations cannot establish this session's value."""
    first, = values
    return first


def _dated_index_row(symbol_name, day):
    symbol, name = symbol_name
    code = symbol[2:]
    iso = day.isoformat()
    try:
        if symbol.startswith('sh'):
            compact = day.strftime('%Y%m%d')
            result = _get_json(f'https://yunhq.sse.com.cn:32042/v1/sh1/dayk/{code}', {
                'date': compact, 'begin': -2, 'end': -1,
                'select': 'date,open,high,low,close,prevClose,volume,amount',
            }, 'https://www.sse.com.cn/')
            if result['code'] != code:
                return None
            row = _single(r for r in result['kline'] if str(r[0]) == compact)
            opening, high, low, close, previous, volume, amount = map(float, row[1:])
            source = 'sse'
        else:
            payload = _get_json('https://hq.cnindex.com.cn/market/market/getIndexDailyDataWithDataFormat', {
                'indexCode': code, 'startDate': (day - timedelta(days=30)).isoformat(),
                'endDate': iso, 'frequency': 'day',
            }, 'https://www.cnindex.com.cn/')['data']
            if payload['indexCode'] != code:
                return None
            rows = [dict(zip(payload['item'], values, strict=True)) for values in payload['data']]
            row = _single(r for r in rows if r['timestamp'] == iso)
            prior = max((r for r in rows if r['timestamp'] < iso), key=lambda r: r['timestamp'])
            opening, high, low, close, previous = map(float, (row['open'], row['high'], row['low'], row['close'], prior['close']))
            # CNI publishes turnover in 100 million CNY and volume in million shares.
            # The shared index DTO uses CNY and 100-share lots respectively.
            amount, volume = float(row['amount']) * 1e8, float(row['volume']) * 1e4
            if not math.isclose(close - previous, float(row['chg']), abs_tol=0.002):
                return None
            source = 'cnindex'
        if not all(math.isfinite(v) and v > 0 for v in (opening, high, low, close, previous)):
            return None
        if not low <= min(opening, close) <= max(opening, close) <= high:
            return None
        if not all(math.isfinite(v) and v >= 0 for v in (amount, volume)):
            return None
        return {'code': symbol, 'name': name, 'trade_date': iso, 'source': source,
                'current': close, 'open': opening, 'high': high, 'low': low, 'prev_close': previous,
                'change': round(close - previous, 5), 'change_pct': round((close - previous) / previous * 100, 5),
                'amount': amount, 'volume': volume, 'amplitude': round((high - low) / previous * 100, 5)}
    except (requests.RequestException, KeyError, TypeError, ValueError, IndexError) as exc:
        logger.info('[MarketReview] No dated index close for %s on %s: %s', symbol, iso, exc)
        return None


def dated_main_indices(trade_date: str) -> list[dict]:
    day = date.fromisoformat(trade_date)
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = pool.map(lambda item: _dated_index_row(item, day), _MAIN_INDICES)
        return [row for row in rows if row is not None]


def exchange_stock_turnover(trade_date: str) -> dict | None:
    """Read all-stock totals in 100 million CNY. Composite index amounts cover a different universe."""
    day = date.fromisoformat(trade_date)
    iso, compact = day.isoformat(), day.strftime('%Y%m%d')
    try:
        sh = _get_json('https://query.sse.com.cn/commonQuery.do', {
            'sqlId': 'COMMON_SSE_SJ_GPSJ_CJGK_MRGK_C', 'PRODUCT_CODE': '01,02,03,11,17',
            'type': 'inParams', 'SEARCH_DATE': iso,
        }, 'https://www.sse.com.cn/')
        sh_stocks = _single(row for row in sh['result'] if row['PRODUCT_CODE'] == '17' and row['TRADE_DATE'] == compact)
        sz = _get_json('https://www.szse.cn/api/report/ShowReport/data', {
            'SHOWTYPE': 'JSON', 'CATALOGID': '1803_sczm', 'TABKEY': 'tab1', 'txtQueryDate': iso,
        }, 'https://www.szse.cn/')
        sheet = _single(s for s in sz if s['metadata']['catalogid'] == '1803_sczm' and s['metadata']['tabkey'] == 'tab1')
        if sheet['metadata']['subname'] != iso or '亿元' not in sheet['metadata']['cols']['cjje']:
            return None
        sz_stocks = _single(row for row in sheet['data'] if row['lbmc'] == '股票')
        sh_amount, sz_amount = (Decimal(str(v).replace(',', '')) for v in (sh_stocks['TRADE_AMT'], sz_stocks['cjje']))
        if not all(v.is_finite() and v > 0 for v in (sh_amount, sz_amount)):
            return None
        return {'trade_date': iso, 'sh_amount': float(sh_amount), 'sz_amount': float(sz_amount),
                'total_amount': float(sh_amount + sz_amount), 'source': 'sse_szse_official'}
    except (requests.RequestException, KeyError, TypeError, ValueError, InvalidOperation) as exc:
        logger.info('[MarketReview] No complete exchange stock turnover for %s: %s', iso, exc)
        return None
