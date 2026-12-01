"""Offline OCR layout, account isolation, numeric corroboration and atomic preview tests."""
from datetime import date
from io import BytesIO
import os
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont
import pytest

from bot.feishu_trade_image import recognize_trade_image


def layout(rows):
    """Two OCR engines return positioned words, with completely different tokenization."""
    chinese, numeric = [], []
    for y, row in enumerate(rows):
        for x, value in enumerate(row):
            if not value:
                continue
            left = 120 * x + 50 - len(value) * 4
            for i, ch in enumerate(value):
                chinese.append((ch, left + i * 8, 50 + y * 32, 8, 16))
            if value[0] in '-0123456789':
                numeric.append((value, left, 50 + y * 32, len(value) * 8, 16))
    return chinese, numeric


def recognize(rows, mutate=None):
    zh, en = layout(rows)
    if mutate:
        mutate(en)
    with patch('bot.feishu_trade_image._ocr_words', return_value=(zh, en, None)):
        return recognize_trade_image(b'image', default_date=date(2026, 12, 1))


def test_holdings_with_daily_activity_reconcile_without_fills_or_account_identifier():
    result = recognize([
        ['财信证券-模拟12345678'],
        ['证券代码', '证券名称', '股票余额', '成本价', '市价', '当日买入', '当日卖出'],
        ['000001', '平安银行', '400', '12.520', '12.50', '100', '200'],
    ])
    assert result['kind'] == 'holdings' and result['trades'] == []
    assert result['account'] == '财信'
    assert result['holdings'][0]['symbol'] == '000001'
    assert result['holdings'][0]['quantity'] == 400
    assert result['holdings'][0]['unit_cost'] == 12.52
    assert result['holdings'][0]['buy_today'] == 100
    assert '000001' in result['summary'] and '400' in result['summary']
    assert '12345678' not in str(result)


HEADERS = ['成交日期', '成交时间', '证券代码', '买卖标志', '成交数量', '成交价格', '成交金额', '手续费', '印花税']
BUY = ['20261130', '09:35:00', '000001', '买入', '400', '12.50', '5000.00', '5.00', '0']
SELL = ['20261130', '09:36:00', '000001', '卖出', '-200', '12.65', '2530.00', '5.00', '1.44']


def test_explicit_statement_reads_full_columns_in_order_and_preserves_optional_costs():
    r = recognize([['中信证券'], HEADERS, BUY, SELL])
    assert r['kind'] == 'trades' and r['account'] == '中信'
    assert r['trades'] == [
        dict(account='中信', trade_date=date(2026, 11, 30), execution_time='09:35:00', symbol='000001',
             side='buy', quantity=400, price=12.50, fee=5.0, tax=0),
        dict(account='中信', trade_date=date(2026, 11, 30), execution_time='09:36:00', symbol='000001',
             side='sell', quantity=200, price=12.65, fee=5.0, tax=1.44),
    ]
    assert recognize([['中信证券'], HEADERS[:-2], BUY[:-2]])['trades'][0]['fee'] is None


def test_incomplete_cropped_or_uncorroborated_statement_never_returns_a_partial_batch():
    for idx, bad in [(0, '日期未知'), (1, '25:32:14'), (2, '1'), (3, '证券...'),
                     (4, '-2.1'), (5, ''), (6, '123.45'), (7, ''), (8, '—')]:
        broken = SELL.copy()
        broken[idx] = bad
        r = recognize([['中信证券'], HEADERS, BUY, broken])
        assert r['kind'] == 'unknown' and not r['trades'], (idx, r)
    def wrong_number(words):
        i = next(i for i, w in enumerate(words) if w[0] == '12.50')
        words[i] = ('12.80', *words[i][1:])
    assert not recognize([['中信证券'], HEADERS, BUY], wrong_number)['trades']
    assert not recognize([['中信证券'], HEADERS, BUY, ['20261130']])['trades']
    assert not recognize([['中信证券'], HEADERS, *([BUY] * 13)])['trades']


def test_account_must_be_visible_above_statement_and_general_incomplete_screens_have_help():
    for title in ['历史成交', '财信证券 中信证券', '中信建投证券']:
        r = recognize([[title], HEADERS, BUY])
        assert not r['trades'] and '券商' in r['summary']
    r = recognize([['财信证券'], ['历史成交'], ['成交时间', '成交价', '成交量', '成交额']])
    assert r['kind'] == 'unknown' and '代码' in r['summary']


def test_invalid_or_oversized_image_returns_safe_help_before_ocr():
    for content in (b'', b'not a screenshot'):
        r = recognize_trade_image(content, default_date=date.today())
        assert r['kind'] == 'unknown' and r['trades'] == []
    image = Image.new('1', (10000, 10000))
    out = BytesIO()
    image.save(out, format='PNG')
    assert recognize_trade_image(out.getvalue(), default_date=date.today())['kind'] == 'unknown'


def test_broker_snapshot_requires_position_and_cash_totals_to_reconcile_and_unique_codes():
    summary = [['中信证券'], ['可用金额', '1000.00', '股票市值', '2400.00'], ['总资产', '3400.00']]
    headers = ['证券代码', '证券名称', '股票余额', '成本价', '当前价', '浮动盈亏', '最新市值']
    row = ['000001', '平安银行', '200', '11.505', '12.00', '99.00', '2400.00']
    r = recognize([*summary, headers, row])
    assert r['snapshot_complete']
    assert r['totals'] == {'cash': 1000, 'market_value': 2400, 'total_equity': 3400}
    holding, = r['holdings']
    assert (holding['name'], holding['price'], holding['market_value'], holding['unrealized_pnl']) == (
        '平安银行', 12, 2400, 99)
    assert not recognize([*summary, headers, row, row])['snapshot_complete']
    assert not recognize([*summary, headers, [*row[:-1], '240.00']])['snapshot_complete']
    assert not recognize([*summary, headers, row, ['不清', '某股', '300']])['snapshot_complete']
    assert not recognize([*summary[:2], ['总资产', '9999.99'], headers, row])['snapshot_complete']
    assert recognize([*summary, ['持仓日期', '2026-11-30'], headers, row])['as_of'] == '2026-11-30'
    assert recognize([*summary, ['报告日期', '2026-02-30'], headers, row])['snapshot_complete'] is False
    assert recognize([*summary, ['持仓盈亏', '100.01'], headers, row])['snapshot_complete'] is False


@pytest.mark.skipif(os.name != "nt", reason="Windows local recognizers required")
def test_native_ocr_can_prepare_a_fully_labelled_statement_without_uploading():
    font_path = Path(os.environ["SystemRoot"]) / "Fonts/msyh.ttc"
    if not font_path.is_file():
        pytest.skip("Chinese UI font unavailable")
    font = ImageFont.truetype(str(font_path), 30)
    im = Image.new("RGB", (1740, 270), "white")
    draw = ImageDraw.Draw(im)
    draw.text((40, 12), "财信证券", font=font, fill="black")
    for y, row in ((100, HEADERS[:-2]), (175, BUY[:-2])):
        for i, cell in enumerate(row):
            draw.text((20+i*245, y), cell, font=font, fill="black")
    out = BytesIO()
    im.save(out, format="PNG")
    result = recognize_trade_image(out.getvalue(), default_date=date(2026, 12, 1))
    if "OCR 语言功能" in result["summary"]:
        pytest.skip("Windows Chinese and English OCR features unavailable")
    assert result["kind"] == "trades", result["summary"]
    fill, = result["trades"]
    assert (fill["account"], fill["trade_date"], fill["symbol"], fill["side"],
            fill["quantity"], fill["price"], fill["execution_time"]) == (
        "财信", date(2026, 11, 30), "000001", "buy", 400, 12.5, "09:35:00")

