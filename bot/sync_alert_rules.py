# -*- coding: utf-8 -*-
"""Recompute price alert rules from the same levels the daily card uses.

Trend stocks:   reduce = MA20,        stop = MA20 x 0.97, target = 20d high
Limit-up (🔥):  reduce = close x 0.95, stop = reduce x 0.97, target = close x 1.05

Rules are prefixed with ``AUTO·`` so re-running only replaces its own rules and
never touches hand-made ones.
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import requests

from bot.daily_card import _levels, collect

try:  # standalone runs (watchdog) need the .env values too
    from dotenv import load_dotenv

    load_dotenv(os.path.join(ROOT, ".env"))
except Exception:  # pragma: no cover - optional
    pass

BASE = os.getenv("DSA_BASE_URL", "http://127.0.0.1:8000")
PREFIX = "AUTO·"


def _session() -> requests.Session:
    password = os.getenv("DSA_ADMIN_PASSWORD", "")
    session = requests.Session()
    if password:
        resp = session.post(f"{BASE}/api/v1/auth/login", json={"password": password}, timeout=20)
        if resp.status_code != 200:
            raise SystemExit(f"login failed: {resp.status_code} {resp.text[:120]}")
    return session


def main() -> int:
    groups, _snapshot = collect()
    positions = [p for g in groups for p in g["positions"]]
    if not positions:
        print("no positions")
        return 2

    session = _session()
    existing = session.get(f"{BASE}/api/v1/alerts/rules", params={"page_size": 200}, timeout=20).json()
    items = existing.get("items") or []
    removed = 0
    for rule in items:
        if str(rule.get("name", "")).startswith(PREFIX):
            resp = session.delete(f"{BASE}/api/v1/alerts/rules/{rule['id']}", timeout=20)
            if resp.status_code < 400:
                removed += 1
    print(f"removed {removed} auto rules")

    created = 0
    for pos in positions:
        code = pos["code"]
        reduce_line, stop_line, target, mode = _levels(code)
        if not reduce_line or not stop_line:
            print(f"skip {code}: no levels")
            continue
        tag = "情绪" if mode == "sentiment" else "趋势"
        specs = [
            (f"{PREFIX}{code}·减仓({tag})", "below", reduce_line, "warning", 900),
            (f"{PREFIX}{code}·止损({tag})", "below", stop_line, "critical", 900),
            (f"{PREFIX}{code}·止盈({tag})", "above", target, "info", 1800),
        ]
        for name, direction, price, severity, cooldown in specs:
            payload = {
                "name": name,
                "target_scope": "single_symbol",
                "target": code,
                "alert_type": "price_cross",
                "parameters": {"direction": direction, "price": round(float(price), 3)},
                "severity": severity,
                "enabled": True,
                "cooldown_policy": {"cooldown_seconds": cooldown},
            }
            resp = session.post(f"{BASE}/api/v1/alerts/rules", json=payload, timeout=20)
            if resp.status_code in (200, 201):
                created += 1
            else:
                print(f"  FAIL {name}: {resp.status_code} {resp.text[:120]}")
    print(f"created {created} rules")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
