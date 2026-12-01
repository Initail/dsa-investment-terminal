"""Deterministic, side-effect-free parsing of explicit Feishu trade entries."""

import math
import re
from datetime import date, time


_COMMANDS = {"记账", "/记账", "/trade"}
_ACCOUNTS = {"中信", "财信"}
_SIDES = {"买入": "buy", "卖出": "sell"}
_COSTS = {"手续费": "fee", "税费": "tax"}
_MAX_FILLS = 12
_CLOCK = re.compile(r"[0-9]{2}:[0-9]{2}:[0-9]{2}")
_DECIMAL = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_HINT_TOKEN = re.compile(r"(?:[0-9.:+-]+股?|(?:手续费|税费)[0-9.:+-]*)")


def _nonempty_lines(text: str) -> list[tuple[int, str]]:
    return [(n, line.strip()) for n, line in enumerate(text.splitlines(), 1) if line.strip()]


def _looks_like_fill(line: str) -> bool:
    """Recognize ledger-shaped bare text without consuming prose about a brokerage or stock."""
    words = line.split()
    if _CLOCK.fullmatch(words[0]):
        words.pop(0)
    if not words or words.pop(0) not in _ACCOUNTS:
        return False
    if words and _CLOCK.fullmatch(words[0]):
        words.pop(0)
    if not words or words.pop(0) not in _SIDES:
        return False
    return bool(words) and all(_HINT_TOKEN.fullmatch(word) for word in words)


def is_trade_message(text: str) -> bool:
    """Explicit commands also match when malformed so the sender can correct them."""
    lines = _nonempty_lines(text)
    if not lines:
        return False
    if lines[0][1].split(maxsplit=1)[0] in _COMMANDS:
        return True
    # Keep the entire batch local when the first fill signals ledger intent, even if a later row is malformed.
    for _, line in lines:
        if line.split(maxsplit=1)[0] != "日期":
            return _looks_like_fill(line)
    return False


def _amount(raw: str, label: str, *, allow_zero: bool = False) -> float:
    if not _DECIMAL.fullmatch(raw):
        raise ValueError(f"{label}须为十进制数。")
    amount = float(raw)
    if not math.isfinite(amount) or (not allow_zero and amount == 0):
        raise ValueError(f"{label}数值无效。")
    return amount


def _fill(line: str, trade_date: date) -> dict:
    words = line.split()
    clocks = []
    if words and _CLOCK.fullmatch(words[0]):
        clocks.append(words.pop(0))
    if len(words) > 1 and _CLOCK.fullmatch(words[1]):
        clocks.append(words.pop(1))
    if len(words) < 5:
        raise ValueError("成交不完整。请按“账户 买入/卖出 六位代码 数量 价格”填写。")
    account, side, symbol, quantity_text, price_text, *extras = words
    if account not in _ACCOUNTS:
        raise ValueError("账户须明确写为“中信”或“财信”。")
    if side not in _SIDES:
        raise ValueError("方向须明确写为“买入”或“卖出”。")
    if not re.fullmatch(r"[0-9]{6}", symbol):
        raise ValueError("证券代码须为六位数字。")
    quantity_match = re.fullmatch(r"([0-9]+)股?", quantity_text)
    if not quantity_match:
        raise ValueError("数量须为正整数股。")
    digits = quantity_match[1].lstrip("0")
    # The portfolio ledger stores quantities as doubles. Do not round a share count.
    if not digits or len(digits) > 16 or int(digits) > 2**53 - 1:
        raise ValueError("股数无效或超出可精确记录的范围。")
    quantity = int(digits)
    price = _amount(price_text, "成交价")
    costs = {"fee": None, "tax": None}
    extra_iter = iter(extras)
    for token in extra_iter:
        if _CLOCK.fullmatch(token):
            clocks.append(token)
            continue
        charge = re.fullmatch(r"(手续费|税费)(.*)", token)
        if not charge:
            raise ValueError("价格后只接受成交时间、手续费和税费。")
        label, raw = charge.groups()
        field = _COSTS[label]
        if costs[field] is not None:
            raise ValueError(f"{label}重复。")
        costs[field] = _amount(raw or next(extra_iter, ""), label, allow_zero=True)

    if len(clocks) > 1:
        raise ValueError("每笔只能填写一个成交时间。")
    if clocks:
        try:
            time.fromisoformat(clocks[0])
        except ValueError:
            raise ValueError("成交时间须为有效的 HH:MM:SS。") from None
    if not math.isfinite(quantity * price + (costs["fee"] or 0) + (costs["tax"] or 0)):
        raise ValueError("成交总额超出可记录的范围。")
    return {
        "account": account, "trade_date": trade_date, "symbol": symbol, "side": _SIDES[side],
        "quantity": quantity, "price": price, **costs, "execution_time": clocks[0] if clocks else None,
    }


def parse_trade_message(text: str, *, default_date: date) -> list[dict]:
    """Parse the whole batch in submitted order, or raise ValueError without returning any rows."""
    lines = _nonempty_lines(text)
    if lines:
        n, first = lines[0]
        words = first.split(maxsplit=1)
        if words[0] in _COMMANDS:
            lines[:1] = [(n, words[1])] if len(words) == 2 else []

    trade_date = default_date
    seen_date = False
    fills = []
    for n, line in lines:
        try:
            words = line.split(maxsplit=1)
            if words[0] == "日期":
                if seen_date or fills:
                    raise ValueError("日期只能在首笔成交前填写一次。")
                if len(words) != 2 or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", words[1]):
                    raise ValueError("日期格式须为 YYYY-MM-DD。")
                try:
                    trade_date = date.fromisoformat(words[1])
                except ValueError:
                    raise ValueError("日期不存在，请核对年月日。") from None
                seen_date = True
            else:
                if len(fills) >= _MAX_FILLS:
                    raise ValueError(f"每条消息最多 {_MAX_FILLS} 笔，请分批发送。")
                fills.append(_fill(line, trade_date))
        except ValueError as exc:
            raise ValueError(f"第 {n} 行：{exc}") from None
    if not fills:
        raise ValueError("请至少填写一笔成交，例如“财信 卖出 000001 200股 12.50”。")
    return fills

