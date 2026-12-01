"""Offline contract for the Feishu trade-entry text syntax."""

from datetime import date

import pytest

from bot.feishu_trade_parser import is_trade_message, parse_trade_message


DEFAULT_DATE = date(2026, 11, 30)


def parse(text):
    return parse_trade_message(text, default_date=DEFAULT_DATE)


def test_bare_fill_keeps_leading_zero_and_distinguishes_absent_costs_from_zero():
    text = "财信 卖出 000530 400股 14.30"
    assert is_trade_message(text)
    assert parse(text) == [{
        "account": "财信", "trade_date": DEFAULT_DATE, "symbol": "000530", "side": "sell",
        "quantity": 400, "price": 14.3, "fee": None, "tax": None, "execution_time": None,
    }]


@pytest.mark.parametrize("command", ["记账", "/记账", "/trade"])
@pytest.mark.parametrize("separator", [" ", "\n"])
def test_explicit_command_can_start_on_its_own_line_or_before_a_fill(command, separator):
    message = command + separator + "中信 买入 600000 100 8.55 手续费0 税费 0"
    assert is_trade_message(message)
    fill, = parse(message)
    assert (fill["account"], fill["side"], fill["fee"], fill["tax"]) == ("中信", "buy", 0.0, 0.0)


def test_shared_date_does_not_sort_or_merge_accounts_or_same_symbol_fills():
    text = ("日期 2026-11-27\n"
            "09:32:04 财信 卖出 000530 400股 14.30 税费2.86 手续费5\n"
            "财信 09:31:14 买入 000530 100股 14.25 手续费 5\n"
            "中信 买入 600000 50股 8.55 09:31:00\n")
    assert is_trade_message(text)
    rows = parse(text)
    assert [r["execution_time"] for r in rows] == ["09:32:04", "09:31:14", "09:31:00"]
    assert [r["side"] for r in rows] == ["sell", "buy", "buy"]
    assert [r["account"] for r in rows] == ["财信", "财信", "中信"]
    assert {r["trade_date"] for r in rows} == {date(2026, 11, 27)}
    assert (rows[0]["fee"], rows[0]["tax"]) == (5, 2.86)
    assert (rows[1]["fee"], rows[1]["tax"]) == (5, None)


@pytest.mark.parametrize("message", [
    "买入 000530 好吗？", "财信 卖出 000530 怎么看", "财信 买入 600000 100股 8.55 合适吗？",
    "记账功能怎么用", "/trader 600000", "请分析中信证券", "/analyze 600000", "",
    "这是我的交易计划\n财信 买入 000530 100股 14.30", "日期 2026-11-30\n今天行情如何？",
])
def test_normal_chat_and_other_commands_do_not_enter_trade_flow(message):
    assert not is_trade_message(message)


@pytest.mark.parametrize("header, error_line", [("", 2), ("日期 2026-11-27\n", 3)])
@pytest.mark.parametrize("bad_tail", ["财信 卖出 000530 50O股 14.30", "还有一笔待核对"])
def test_first_bare_fill_keeps_erroneous_batch_in_trade_flow(header, error_line, bad_tail):
    text = header + "中信 买入 600000 100股 8.55\n" + bad_tail
    assert is_trade_message(text)
    with pytest.raises(ValueError, match=f"第 {error_line} 行"):
        parse(text)


@pytest.mark.parametrize("row", [
    "财信 买入 000530 100股", "中信建投 买入 000530 100股 14.3", "财信证券 买入 000530 100股 14.3",
    "中信 持有 000530 100股 14.3", "财信 卖出 530 100股 14.3",
    "财信 卖出 000530.SZ 100股 14.3", "财信 买入 000530 -100股 14.3",
    "财信 买入 000530 100.5股 14.3", "财信 买入 000530 0股 14.3",
    "财信 买入 000530 100股 0", "财信 买入 000530 100股 -4",
    "财信 买入 000530 100股 nan", "财信 买入 000530 100股 1e5", "财信 买入 000530 100股 12abc",
    "财信 买入 000530 100股 14.3 手续费-5", "财信 买入 000530 100股 14.3 税费",
    "财信 买入 000530 100股 14.3 手续费1 手续费2", "财信 买入 000530 100股 14.3 佣金5",
    "财信 买入 000530 100股 14.3 24:00:00", "财信 买入 000530 100股 14.3 09:65:70",
    "09:01:02 财信 买入 000530 100股 14.3 09:02:03", "日期 2026-11-28",
])
def test_invalid_second_fill_rejects_whole_message_with_its_original_line_number(row):
    text = "/trade\n财信 买入 000530 100股 14.25\n" + row
    assert is_trade_message(text)
    with pytest.raises(ValueError, match="第 3 行"):
        parse(text)


@pytest.mark.parametrize("body", ["", "日期 2026-11-30", "日期 2026-02-30\n中信 买入 600000 100 9",
                                  "日期 20261130\n中信 买入 600000 100 9",
                                  "日期 2026-11-29\n日期 2026-11-30\n中信 买入 600000 100 9"])
def test_empty_or_invalid_date_does_not_fall_back_to_today(body):
    text = "/记账\n" + body
    assert is_trade_message(text)
    with pytest.raises(ValueError):
        parse(text)


def test_trade_row_cap_and_incomplete_bare_intent():
    row = "财信 买入 000530 100股 14.25"
    assert len(parse("\n".join([row] * 12))) == 12
    with pytest.raises(ValueError, match="12"):
        parse("\n".join([row] * 13))
    assert is_trade_message("财信 买入 000530 100股")
    with pytest.raises(ValueError, match="第 1 行"):
        parse("财信 买入 000530 100股")

