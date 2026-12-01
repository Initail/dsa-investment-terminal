"""Feishu cards for previews and receipts from the local trade ledger."""

from collections import defaultdict
from decimal import Decimal


def _text(value: str) -> dict:
    return {"tag": "plain_text", "content": value}


def _number(value) -> str:
    return format(Decimal(str(value)).normalize(), "f")


def trade_batch_card(result: dict) -> dict:
    status = result["status"]
    if status == "confirmed":
        title = "成交已记账"
        summary = f"本批入账 {result['inserted_count']} 笔，已存在 {result['duplicate_count']} 笔。"
    elif status == "cancelled":
        title = "已取消成交记账"
        summary = "本批成交没有写入本地账本。"
    else:
        title = "成交记账预演"
        new_count = result["trade_count"] - result["duplicate_count"]
        summary = f"预计新增 {new_count} 笔，已存在 {result['duplicate_count']} 笔。请在 30 分钟内核对并确认。"

    elements = [{"tag": "div", "text": _text(summary)}]
    if status != "cancelled":
        accounts = defaultdict(list)
        for row in result["rows"]:
            accounts[row["account_name"]].append(row)
        for account, rows in accounts.items():
            lines = [account]
            for row in rows:
                side = "买入" if row["side"] == "buy" else "卖出"
                stamp = f"{row['trade_date']} {row.get('execution_time') or ''}".strip()
                fees = "费税待核" if row.get("fee") is None and row.get("tax") is None else " · ".join(
                    f"{label}待核" if row.get(key) is None else f"{label} {_number(row[key])} 元"
                    for key, label in (("fee", "手续费"), ("tax", "税费"))
                )
                outcome = "已存在" if row.get("duplicate") else f"成交后数量 {_number(row['after_quantity'])}"
                detail = f"{stamp} · {side} {row['symbol']} {_number(row['quantity'])} × {_number(row['price'])} 元"
                lines.append(f"{detail}\n{fees} · {outcome}")
            elements.append({"tag": "div", "text": _text("\n\n".join(lines))})

    if status == "pending":
        elements.append({"tag": "action", "actions": [
            {"tag": "button", "text": _text(label), "type": variant,
             "value": {"action": action, "token": result["token"]}}
            for label, variant, action in (
                ("确认入账", "primary", "portfolio_trade_confirm"),
                ("取消", "default", "portfolio_trade_cancel"),
            )
        ]})

    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"title": _text(title), "template": "blue" if status == "pending" else "grey"},
        "elements": elements,
    }
