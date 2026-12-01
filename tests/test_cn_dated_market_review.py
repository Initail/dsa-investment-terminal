"""Dated index levels and Shanghai/Shenzhen exchange stock-turnover contracts."""
from copy import deepcopy
from unittest.mock import patch

import pytest

from data_provider.base import DataFetcherManager


DAY = '2026-11-27'
SSE = {'result': [
    {'TRADE_DATE': '20261127', 'PRODUCT_CODE': '01', 'TRADE_AMT': '6090.9'},
    {'TRADE_DATE': '20261127', 'PRODUCT_CODE': '17', 'TRADE_AMT': '9306.19'},
]}
SZSE = [{'metadata': {'catalogid': '1803_sczm', 'tabkey': 'tab1', 'subname': DAY,
                      'cols': {'cjje': '成交金额<br>(亿元)'}},
         'data': [{'lbmc': '股票', 'cjje': '10,712.87'}, {'lbmc': '基金', 'cjje': '1,495.26'}]}]


def manager():
    return DataFetcherManager(fetchers=[])


def test_official_turnover_excludes_funds_and_duplicate_subtotals():
    with patch('data_provider.cn_market_review._get_json', side_effect=[SSE, SZSE]) as get:
        result = manager().get_cn_market_turnover(DAY)
    assert result == dict(trade_date=DAY, sh_amount=9306.19, sz_amount=10712.87,
                          total_amount=20019.06, source='sse_szse_official')
    assert get.call_args_list[0].args[1]['SEARCH_DATE'] == DAY
    assert get.call_args_list[1].args[1]['txtQueryDate'] == DAY


@pytest.mark.parametrize('error', ['wrong_sh_date', 'wrong_sz_date', 'wrong_units', 'missing_sz', 'zero', 'nan', 'duplicate'])
def test_official_turnover_fails_closed_on_partial_mixed_or_undated_observations(error):
    sh, sz = deepcopy(SSE), deepcopy(SZSE)
    if error == 'wrong_sh_date': sh['result'][1]['TRADE_DATE'] = '20261126'
    if error == 'wrong_sz_date': sz[0]['metadata']['subname'] = '2026-11-26'
    if error == 'wrong_units': sz[0]['metadata']['cols']['cjje'] = '成交额（万元）'
    if error == 'missing_sz': sz[0]['data'].pop(0)
    if error == 'zero': sh['result'][1]['TRADE_AMT'] = '0'
    if error == 'nan': sz[0]['data'][0]['cjje'] = 'NaN'
    if error == 'duplicate': sz[0]['data'].append(sz[0]['data'][0])
    with patch('data_provider.cn_market_review._get_json', side_effect=[sh, sz]):
        assert manager().get_cn_market_turnover(DAY) is None


def test_large_official_index_returns_are_computed_from_dated_levels_without_magnitude_clipping():
    def exchange(url, params, referer):
        if '/dayk/' in url:
            code = url.rsplit('/', 1)[-1]
            return {'code': code, 'kline': [[20261127, 1177.476, 1347.617, 1174.133, 1346.254, 1169.991, 14328750, 131589966251]]}
        return {'data': {'indexCode': params['indexCode'], 'item': ['timestamp', 'open', 'high', 'low', 'close', 'chg', 'amount', 'volume'],
                         'data': [[DAY, 2202.8218, 2444.6015, 2199.228, 2443.9643, 254.1409, 2490.96, 4413.68],
                                  ['2026-11-26', 2213.120, 2227.408, 2155.010, 2189.8234, 6.2397, 1432.37, 2443.32]]}}
    with patch('data_provider.cn_market_review._get_json', side_effect=exchange):
        rows = {r['code']: r for r in manager().get_main_indices(region='cn', trade_date=DAY)}
    assert len(rows) == 6 and all(r['trade_date'] == DAY for r in rows.values())
    assert rows['sh000688']['change_pct'] == pytest.approx(15.0653, abs=.001)
    assert rows['sz399006']['change_pct'] == pytest.approx(11.6055, abs=.001)
    assert rows['sz399006']['amount'] == pytest.approx(249096000000)
    assert rows['sz399006']['prev_close'] == 2189.8234


def test_unrelated_symbols_dates_or_nonpositive_prev_close_do_not_supply_dated_quotes():
    def wrong_quotes(url, params, referer):
        if '/dayk/' in url:
            code = url.rsplit('/', 1)[-1]
            row = [20261125 if code == '000001' else 20261127, 11, 14, 10, 12, 0 if code == '000688' else 10, 12, 23]
            return {'code': code if code in ('000001', '000688') else '000905', 'kline': [row]}
        return {'data': {'indexCode': '399999', 'item': [], 'data': []}}
    with patch('data_provider.cn_market_review._get_json', side_effect=wrong_quotes):
        assert manager().get_main_indices(region='cn', trade_date=DAY) == []
