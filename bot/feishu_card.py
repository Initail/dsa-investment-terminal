# -*- coding: utf-8 -*-
"""Feishu rich reply: interactive card + locally rendered trend chart.

Standalone module so the bot can reuse it without pulling in the web stack.
"""
from __future__ import annotations

import io
import json
import os
from datetime import datetime
from typing import Any, Optional

import requests
from PIL import Image, ImageDraw, ImageFont

FEISHU_BASE = "https://open.feishu.cn/open-apis"
TENCENT_KLINE = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"

BG = (18, 22, 31)
GRID = (38, 44, 58)
TEXT = (229, 231, 235)
MUTED = (138, 148, 168)
UP = (240, 74, 74)
DOWN = (34, 197, 94)
MA5 = (245, 158, 11)
MA20 = (90, 107, 232)


def _token(app_id: str, app_secret: str) -> str:
    resp = requests.post(
        f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=20,
    ).json()
    return resp["tenant_access_token"]


def _kline(symbol: str, count: int = 60) -> list[dict[str, Any]]:
    """symbol like 'sz000001'; returns daily bars (close, volume)."""
    params = {
        "param": f"{symbol},day,,,{count},qfq",
    }
    data = requests.get(TENCENT_KLINE, params=params, timeout=15).json()
    node = (data.get("data") or {}).get(symbol) or {}
    rows = node.get("qfqday") or node.get("day") or []
    bars = []
    for r in rows:
        # [date, open, close, high, low, volume, ...]
        try:
            bars.append({
                "date": r[0],
                "open": float(r[1]),
                "close": float(r[2]),
                "high": float(r[3]),
                "low": float(r[4]),
                "volume": float(r[5]),
            })
        except (IndexError, TypeError, ValueError):
            continue
    return bars


def _ma(values: list[float], n: int) -> list[Optional[float]]:
    out: list[Optional[float]] = []
    for i in range(len(values)):
        if i + 1 < n:
            out.append(None)
        else:
            out.append(sum(values[i + 1 - n: i + 1]) / n)
    return out


def _font(size: int):
    for name in ("msyh.ttc", "msyhbd.ttc", "simhei.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def render_chart(symbol: str, title: str, bars: Optional[list[dict]] = None) -> Optional[bytes]:
    """Render a 900x360 dark-theme price chart (close + MA5 + MA20 + volume)."""
    bars = bars if bars is not None else _kline(symbol)
    if len(bars) < 10:
        return None

    w, h = 900, 380
    pad_l, pad_r, pad_t, pad_b = 56, 16, 44, 62
    plot_h = h - pad_t - pad_b
    img = Image.new("RGB", (w, h), BG)
    d = ImageDraw.Draw(img)
    f_title = _font(18)
    f_small = _font(13)

    closes = [b["close"] for b in bars]
    ma5, ma20 = _ma(closes, 5), _ma(closes, 20)
    lo, hi = min(closes), max(closes)
    span = max(hi - lo, hi * 0.02)
    lo -= span * 0.08
    hi += span * 0.08

    n = len(bars)
    step = (w - pad_l - pad_r) / max(n - 1, 1)

    def xy(i: int, price: float) -> tuple[float, float]:
        x = pad_l + i * step
        y = pad_t + (hi - price) / (hi - lo) * plot_h
        return x, y

    # grid + price labels
    for k in range(4):
        price = lo + (hi - lo) * k / 3
        y = pad_t + (hi - price) / (hi - lo) * plot_h
        d.line([(pad_l, y), (w - pad_r, y)], fill=GRID, width=1)
        d.text((6, y - 8), f"{price:.2f}", font=f_small, fill=MUTED)

    # volume bars (bottom 22%)
    vol_top = pad_t + plot_h + 8
    vol_h = 34
    vmax = max(b["volume"] for b in bars) or 1
    for i, b in enumerate(bars):
        x = pad_l + i * step
        vh = b["volume"] / vmax * vol_h
        color = UP if b["close"] >= b["open"] else DOWN
        d.line([(x, vol_top + vol_h - vh), (x, vol_top + vol_h)], fill=color, width=max(1, int(step * 0.6)))

    # lines
    for series, color in ((ma20, MA20), (ma5, MA5)):
        pts = [xy(i, p) for i, p in enumerate(series) if p is not None]
        if len(pts) > 1:
            d.line(pts, fill=color, width=2)
    d.line([xy(i, c) for i, c in enumerate(closes)], fill=TEXT, width=2)

    # last point marker
    lx, ly = xy(n - 1, closes[-1])
    color = UP if closes[-1] >= bars[-1]["open"] else DOWN
    d.ellipse([lx - 4, ly - 4, lx + 4, ly + 4], fill=color)

    # title + legend
    d.text((pad_l, 14), title, font=f_title, fill=TEXT)
    legend = [("收盘", TEXT), ("MA5", MA5), ("MA20", MA20)]
    x = w - pad_r - 210
    for label, color in legend:
        d.line([(x, 24), (x + 16, 24)], fill=color, width=3)
        d.text((x + 22, 16), label, font=f_small, fill=MUTED)
        x += 70

    d.text((pad_l, h - 20), f"{bars[0]['date']} → {bars[-1]['date']}", font=f_small, fill=MUTED)
    d.text((w - pad_r - 90, h - 20), f"{closes[-1]:.2f}", font=f_small, fill=color)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def upload_image(token: str, png: bytes) -> Optional[str]:
    resp = requests.post(
        f"{FEISHU_BASE}/im/v1/images",
        headers={"Authorization": f"Bearer {token}"},
        data={"image_type": "message"},
        files={"image": ("chart.png", png, "image/png")},
        timeout=30,
    ).json()
    if resp.get("code") == 0:
        return (resp.get("data") or {}).get("image_key")
    print("upload failed:", resp.get("code"), resp.get("msg"))
    return None


def build_card(title: str, markdown: str, image_key: Optional[str] = None, template: str = "blue") -> dict:
    elements: list[dict] = []
    if image_key:
        elements.append({"tag": "img", "img_key": image_key, "alt": {"tag": "plain_text", "content": title}})
    elements.append({"tag": "div", "text": {"tag": "lark_md", "content": markdown}})
    elements.append({"tag": "hr"})
    elements.append({
        "tag": "note",
        "elements": [{"tag": "plain_text", "content": "DSA 持仓雷达 · 虾家三少 · " + datetime.now().strftime("%m-%d %H:%M")}],
    })
    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
        "elements": elements,
    }


def send_card(chat_id: str, card: dict, token: str) -> dict:
    return requests.post(
        f"{FEISHU_BASE}/im/v1/messages",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        params={"receive_id_type": "chat_id"},
        json={"receive_id": chat_id, "msg_type": "interactive", "content": json.dumps(card, ensure_ascii=False)},
        timeout=30,
    ).json()

COMPARE_COLORS = [
    (90, 107, 232),   # indigo
    (240, 74, 74),    # red
    (34, 197, 94),    # green
    (245, 158, 11),   # amber
    (168, 85, 247),   # purple
    (34, 211, 238),   # cyan
]


def render_compare_chart(items: list[tuple[str, str]], title: str = "持仓对比（归一化=100）", days: int = 60) -> Optional[bytes]:
    """Normalized multi-symbol trend chart. items = [(tencent_symbol, label), ...]."""
    series: list[tuple[str, list[float], list[str]]] = []
    for symbol, label in items:
        bars = _kline(symbol, days)
        if len(bars) < 10:
            continue
        closes = [b["close"] for b in bars]
        base = closes[0] or 1.0
        series.append((label, [c / base * 100 for c in closes], [b["date"] for b in bars]))
    if not series:
        return None

    w, h = 900, 400
    pad_l, pad_r, pad_t, pad_b = 56, 16, 46, 54
    plot_h = h - pad_t - pad_b
    img = Image.new("RGB", (w, h), BG)
    d = ImageDraw.Draw(img)
    f_title, f_small = _font(18), _font(13)

    length = min(len(s[1]) for s in series)
    values = [v for _, vals, _ in series for v in vals[-length:]]
    lo, hi = min(values), max(values)
    span = max(hi - lo, 1.0)
    lo -= span * 0.08
    hi += span * 0.08
    step = (w - pad_l - pad_r) / max(length - 1, 1)

    for k in range(4):
        val = lo + (hi - lo) * k / 3
        y = pad_t + (hi - val) / (hi - lo) * plot_h
        d.line([(pad_l, y), (w - pad_r, y)], fill=GRID, width=1)
        d.text((8, y - 8), f"{val:.0f}", font=f_small, fill=MUTED)

    d.line([(pad_l, pad_t + (hi - 100) / (hi - lo) * plot_h),
            (w - pad_r, pad_t + (hi - 100) / (hi - lo) * plot_h)], fill=(70, 78, 96), width=1)

    for idx, (label, vals, dates) in enumerate(series):
        color = COMPARE_COLORS[idx % len(COMPARE_COLORS)]
        pts = [(pad_l + i * step, pad_t + (hi - v) / (hi - lo) * plot_h) for i, v in enumerate(vals[-length:])]
        d.line(pts, fill=color, width=2)
        x = w - pad_r - 300 + (idx % 3) * 100
        y = 16 + (idx // 3) * 18
        d.line([(x, y + 6), (x + 14, y + 6)], fill=color, width=3)
        d.text((x + 20, y), label[:8], font=f_small, fill=TEXT)

    d.text((pad_l, 16), title, font=f_title, fill=TEXT)
    d.text((pad_l, h - 20), f"{series[0][2][-length]} → {series[0][2][-1]}", font=f_small, fill=MUTED)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
def build_table_card(
    title: str,
    summary_md: str,
    columns: list[dict],
    rows: list[dict],
    image_key: Optional[str] = None,
    footer_md: Optional[str] = None,
    template: str = "blue",
) -> dict:
    """Card with a native Feishu table element (lark_md has no table syntax)."""
    elements: list[dict] = []
    if image_key:
        elements.append({"tag": "img", "img_key": image_key, "alt": {"tag": "plain_text", "content": title}})
    if summary_md:
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": summary_md}})
    elements.append({
        "tag": "table",
        "page_size": 10,
        "row_height": "low",
        "header_style": {"text_align": "left", "text_size": "normal", "background_style": "grey", "bold": True},
        "columns": columns,
        "rows": rows,
    })
    if footer_md:
        elements.append({"tag": "hr"})
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": footer_md}})
    elements.append({
        "tag": "note",
        "elements": [{"tag": "plain_text", "content": "DSA 持仓雷达 · 虾家三少 · " + datetime.now().strftime("%m-%d %H:%M")}],
    })
    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
        "elements": elements,
    }
def build_skill_card(selected_label: str = "") -> dict:
    """Card with four strategy preset buttons (card.action.trigger callbacks)."""
    buttons = []
    for preset_id, (label, _skills) in (
        ("starter", ("我不懂，帮我选", [])),
        ("trend", ("趋势跟踪", [])),
        ("theme", ("短线题材", [])),
        ("reversal", ("抄底反转", [])),
    ):
        buttons.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": label},
            "type": "default" if selected_label != label else "primary",
            "value": {"action": "skill_preset", "preset": preset_id},
        })
        buttons.append({"tag": "button", "text": {"tag": "plain_text", "content": " "}, "type": "text", "disabled": True})
    # remove trailing spacer
    if buttons:
        buttons.pop()
    status = f"当前：**{selected_label}**" if selected_label else "当前：未选择（默认通用分析）"
    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": "选一套看盘视角"}, "template": "indigo"},
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": status}},
            {"tag": "action", "actions": buttons[:8]},
            {"tag": "note", "elements": [{"tag": "plain_text", "content": "选完直接问股票就行，比如「贵州茅台还能拿吗」"}]},
        ],
    }