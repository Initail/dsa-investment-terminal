# -*- coding: utf-8 -*-
"""Per-user strategy selection chosen from a Feishu card button.

Stored in a small JSON file so the bot can read it without touching the DB
session-state contract (the web chat keeps its own selection).
"""
from __future__ import annotations

import json
import os
import threading

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PATH = os.path.join(_ROOT, "data", "skill_prefs.json")
_LOCK = threading.Lock()

PRESETS = {
    "starter": ("我不懂，帮我选", ["bull_trend", "shrink_pullback"]),
    "trend": ("趋势跟踪", ["bull_trend", "ma_golden_cross", "shrink_pullback"]),
    "theme": ("短线题材", ["hot_theme", "volume_breakout", "dragon_head"]),
    "reversal": ("抄底反转", ["bottom_volume", "rsi_mean_reversion", "bollinger_squeeze"]),
}

NAME_MAP = {
    "bull_trend": "默认多头趋势",
    "ma_golden_cross": "均线金叉",
    "shrink_pullback": "缩量回踩",
    "hot_theme": "热点题材",
    "volume_breakout": "放量突破",
    "dragon_head": "龙头策略",
    "bottom_volume": "底部放量",
    "rsi_mean_reversion": "RSI/KDJ 均值回归",
    "bollinger_squeeze": "布林带收口突破",
}


def _load() -> dict:
    if not os.path.exists(_PATH):
        return {}
    try:
        with open(_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def _save(data: dict) -> None:
    os.makedirs(os.path.dirname(_PATH), exist_ok=True)
    tmp = _PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, _PATH)


def get_selection(user_id: str) -> list[str]:
    with _LOCK:
        entry = _load().get(user_id) or {}
        return [s for s in entry.get("skills") or [] if isinstance(s, str)]


def get_label(user_id: str) -> str:
    with _LOCK:
        entry = _load().get(user_id) or {}
        return entry.get("label") or ""


def set_preset(user_id: str, preset_id: str) -> str:
    preset = PRESETS.get(preset_id)
    if not preset:
        return ""
    label, skills = preset
    with _LOCK:
        data = _load()
        data[user_id] = {"preset": preset_id, "label": label, "skills": skills}
        _save(data)
    return label


def clear(user_id: str) -> None:
    with _LOCK:
        data = _load()
        data.pop(user_id, None)
        _save(data)


def hint_for(user_id: str) -> str:
    """Prefix injected into the user's message so the agent adopts the view."""
    label = get_label(user_id)
    if not label:
        return ""
    skills = get_skill_names(user_id)
    return f"【本轮分析视角：{label}（{'、'.join(skills)}）】" if skills else f"【本轮分析视角：{label}】"


def get_skill_names(user_id: str) -> list[str]:
    return [NAME_MAP.get(s, s) for s in get_selection(user_id)]
