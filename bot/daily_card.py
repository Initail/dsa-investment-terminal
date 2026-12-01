# -*- coding: utf-8 -*-
"""Daily holdings card, grouped by brokerage account.

Each account gets its own table plus a policy line derived from its commission
and permissions, because the two accounts should not be traded the same way.

Run: ``python -m bot.daily_card``
"""
from __future__ import annotations

import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.feishu_card import _kline, _ma, _token, render_chart, send_card, upload_image

# Commission / permission notes per broker (edit here when something changes).
ACCOUNT_POLICY = {
    "财信": {
        "commission": "万8（单边约 0.08%）",
        "permission": "有创业板权限",
        "style": "可做短线，但来回成本约 0.16%，日内只做 3% 以上空间",
    },
    "中信": {
        "commission": "万0.5",
        "permission": "无创业板权限",
        "style": "只做主板、低频持有，单笔周期 ≥ 2 周，不做 T",
    },
}


def _symbol(code: str) -> str:
    code = str(code).strip()
    return ("sh" if code.startswith(("6", "9", "5")) else "sz") + code


def _levels(code: str) -> tuple[float | None, float | None, float | None, str]:
    """Return (reduce, stop, target, mode).

    ``mode`` is "sentiment" for a stock that just closed at/near the limit-up:
    for those the MA20 is meaningless (it sits 20-30% below), so the stop is the
    breakout day's low instead.
    """
    bars = _kline(_symbol(code), 60)
    if len(bars) < 21:
        return None, None, None, "trend"
    closes = [b["close"] for b in bars]
    ma5 = _ma(closes, 5)[-1]
    ma20 = _ma(closes, 20)[-1]
    hi20 = max(closes[-20:])
    last = bars[-1]
    prev = bars[-2]["close"] or last["close"]
    day_pct = (last["close"] - prev) / prev * 100 if prev else 0

    if day_pct >= 9.5:  # limit-up (10% main board / 20% ChiNext both >= 9.5)
        # 涨停票的均线离得太远，改用"回撤止盈"：回撤 5% 减半、再 3% 清，
        # 次日溢价 5% 作为减仓目标。
        close = last["close"]
        reduce = max(ma5 or close, close * 0.95)
        stop = reduce * 0.97
        target = close * 1.05
        return round(reduce, 3), round(stop, 3), round(target, 3), "sentiment"
    if ma20 is None:
        return None, None, None, "trend"
    return round(ma20, 3), round(ma20 * 0.97, 3), round(hi20, 3), "trend"


def _fmt(value: float | None, digits: int = 2) -> str:
    return f"{value:.{digits}f}" if value else "—"


def _pnl_cell(pct: float | None, digits: int = 1) -> str:
    """A-share convention: up = red, down = green (lark_md font tag)."""
    if pct is None:
        return "—"
    color = "red" if pct >= 0 else "green"
    return f"<font color='{color}'>{pct:+.{digits}f}%</font>"


def _policy_for(broker: str) -> dict | None:
    for key, policy in ACCOUNT_POLICY.items():
        if key in (broker or ""):
            return policy
    return None


def collect() -> list[dict]:
    from src.services.portfolio_service import PortfolioService

    snapshot = PortfolioService().get_portfolio_snapshot(include_realtime=True)
    groups = []
    for account in snapshot.get("accounts") or []:
        positions = []
        for pos in account.get("positions") or []:
            qty = pos.get("quantity") or 0
            if not qty:
                continue
            code = str(pos.get("symbol") or "")
            price = pos.get("last_price")
            cost = pos.get("avg_cost")
            pnl_pct = ((price - cost) / cost * 100) if (price and cost) else None
            positions.append({
                "code": code,
                "qty": qty,
                "cost": cost,
                "price": price,
                "mv": pos.get("market_value_base") or 0,
                "pnl": pos.get("unrealized_pnl_base") or 0,
                "pnl_pct": pnl_pct,
            })
        if positions:
            positions.sort(key=lambda r: -r["mv"])
            groups.append({
                "name": account.get("account_name") or account.get("name") or "账户",
                "broker": account.get("broker") or "",
                "mv": account.get("total_market_value") or 0,
                "cash": account.get("total_cash") or 0,
                "pnl": account.get("unrealized_pnl") or 0,
                "positions": positions,
            })
    groups.sort(key=lambda g: -g["mv"])
    return groups, snapshot


def _names(codes: list[str]) -> dict[str, str]:
    try:
        from data_provider.base import DataFetcherManager

        mgr = DataFetcherManager()
        names = {}
        for code in codes:
            quote = mgr.get_realtime_quote(code)
            if quote and getattr(quote, "name", ""):
                names[code] = quote.name
        return names
    except Exception:
        return {}


def _level_cell(line: float | None, price: float | None, kind: str) -> str:
    """Render a level with a readable distance.

    Lower lines (减仓/止损) show how much more the price has to fall to reach them;
    once broken they say 已破 instead of a positive number. The target shows the
    remaining upside, or 已到 when it is basically reached.
    """
    if not line:
        return "—"
    if not price:
        return _fmt(line)
    gap = (line - price) / price * 100
    if kind in ("reduce", "stop"):
        if gap >= 0:
            return f"{line:.2f} ⚠已破"
        return f"{line:.2f} (-{abs(gap):.1f}%)"
    if gap <= 0.2:
        return f"{line:.2f} 已到"
    return f"{line:.2f} (+{gap:.1f}%)"


def _account_table(group: dict, names: dict[str, str]) -> tuple[dict, list[str], list[str]]:
    columns = [
        {"name": "name", "display_name": "标的", "data_type": "text", "width": "auto"},
        {"name": "price", "display_name": "现价 / 成本", "data_type": "lark_md", "width": "auto"},
        {"name": "pnl", "display_name": "浮盈", "data_type": "lark_md", "width": "auto"},
        {"name": "levels", "display_name": "减仓 / 止损 / 止盈", "data_type": "lark_md", "width": "auto"},
        {"name": "weight", "display_name": "仓位", "data_type": "text", "width": "auto"},
    ]
    rows, watch, sentiment = [], [], []
    for pos in group["positions"]:
        name = names.get(pos["code"], pos["code"])
        weight = (pos["mv"] / group["mv"] * 100) if group["mv"] else 0
        reduce_line, stop_line, target, mode = _levels(pos["code"])
        tag = "🔥" if mode == "sentiment" else ""
        rows.append({
            "name": f"{tag}{name} {pos['code']}",
            "price": f"{_fmt(pos['price'])}\n<font color='grey'>成本 {_fmt(pos['cost'])}</font>",
            "pnl": _pnl_cell(pos["pnl_pct"]),
            "levels": (
                f"减 {_level_cell(reduce_line, pos['price'], 'reduce')}\n"
                f"止 {_level_cell(stop_line, pos['price'], 'stop')}\n"
                f"盈 {_level_cell(target, pos['price'], 'target')}"
            ),
            "weight": f"{weight:.1f}%",
        })
        if mode == "sentiment":
            sentiment.append(name)
        if reduce_line and pos["price"]:
            if pos["price"] < reduce_line:
                watch.append(f"🔴 {name} 已跌破减仓线 {reduce_line}（现价 {_fmt(pos['price'])}）")
            else:
                gap = (pos["price"] - reduce_line) / pos["price"] * 100
                if gap < 4:
                    watch.append(f"🟠 {name} 距减仓线 {gap:.1f}%，跌破 {reduce_line} 减半")
    table = {
        "tag": "table",
        "page_size": 10,
        "row_height": "high",
        "header_style": {"text_align": "left", "text_size": "normal", "background_style": "grey", "bold": True},
        "columns": columns,
        "rows": rows,
    }
    return table, watch, sentiment


def build() -> tuple[str, dict]:
    groups, snapshot = collect()
    if not groups:
        raise RuntimeError("no positions found")

    codes = [p["code"] for g in groups for p in g["positions"]]
    names = _names(codes)

    total_equity = snapshot.get("total_equity") or 0
    total_pnl = snapshot.get("unrealized_pnl") or 0
    total_cash = snapshot.get("total_cash") or 0

    elements: list[dict] = []
    png = render_chart("sh000001", "上证指数 · 近 60 日")
    token_note = None

    summary = (
        f"**总资产 {total_equity:,.0f}** ｜ 浮盈亏 **{total_pnl:+,.0f}** ｜ 现金 {total_cash:,.0f}"
        f" ｜ {len(groups)} 个账户"
    )
    elements.append({"tag": "div", "text": {"tag": "lark_md", "content": summary}})

    all_watch: list[str] = []
    all_sentiment: list[str] = []
    for group in groups:
        policy = _policy_for(group["broker"])
        title = f"**{group['name']}** ｜ 市值 {group['mv']:,.0f} ｜ 浮盈 {group['pnl']:+,.0f}"
        elements.append({"tag": "hr"})
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": title}})
        table, watch, sentiment = _account_table(group, names)
        elements.append(table)
        all_watch.extend(watch)
        all_sentiment.extend(sentiment)
        if policy:
            elements.append({
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        f"<font color='grey'>费率 {policy['commission']} ｜ {policy['permission']} ｜ "
                        f"打法：{policy['style']}</font>"
                    ),
                },
            })

    if not all_watch:
        all_watch = ["暂无临近减仓线的标的，按表内价位挂好条件单即可"]
    footer = "**明日盯盘**\n" + "\n".join(f"- {w}" for w in all_watch[:8])
    if all_sentiment:
        unique_sentiment = "、".join(dict.fromkeys(all_sentiment))
        footer += f"\n\n🔥 **情绪票**（{unique_sentiment}）：次日不封板先减半，别等均线"
    footer += "\n\n价位为规则位：趋势票 减仓=MA20、止损=MA20×0.97；情绪票(🔥) 减仓=MA5、止损=涨停日最低×0.98。不是 AI 判断。"

    card = {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": f"持仓日报 · {datetime.now().strftime('%m-%d')}"}, "template": "blue"},
        "elements": ([{"tag": "img", "img_key": None}] if False else []) + elements + [
            {"tag": "hr"},
            {"tag": "div", "text": {"tag": "lark_md", "content": footer}},
            {"tag": "note", "elements": [{"tag": "plain_text", "content": "DSA 持仓雷达 · 虾家三少 · " + datetime.now().strftime("%m-%d %H:%M")}]},
        ],
    }
    return card, png


def main() -> int:
    from src.config import get_config

    config = get_config()
    app_id = getattr(config, "feishu_app_id", "") or os.getenv("FEISHU_APP_ID", "")
    secret = getattr(config, "feishu_app_secret", "") or os.getenv("FEISHU_APP_SECRET", "")
    chat_id = getattr(config, "feishu_chat_id", "") or os.getenv("FEISHU_CHAT_ID", "")
    if not (app_id and secret and chat_id):
        print("feishu app credentials / chat id missing")
        return 2

    card, png = build()
    token = _token(app_id, secret)
    key = upload_image(token, png) if png else None
    if key:
        card["elements"].insert(0, {"tag": "img", "img_key": key, "alt": {"tag": "plain_text", "content": "上证指数"}})
    resp = send_card(chat_id, card, token)
    print("daily card:", resp.get("code"), resp.get("msg"))
    if resp.get("code") != 0:
        print(str(resp)[:300])
    return 0 if resp.get("code") == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
