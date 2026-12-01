# -*- coding: utf-8 -*-
"""Inspect locally stored bot conversations (Feishu / Web / API share one DB).

Usage:
    python -m bot.chat_log                # list sessions
    python -m bot.chat_log <session_id>   # print that session's messages
    python -m bot.chat_log --tail 20      # print latest 20 messages across sessions
"""
from __future__ import annotations

import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "data", "stock_analysis.db")


def _conn() -> sqlite3.Connection:
    if not os.path.exists(DB):
        raise SystemExit(f"database not found: {DB}")
    return sqlite3.connect(DB)


def list_sessions() -> None:
    con = _conn()
    cur = con.cursor()
    cur.execute(
        "select session_id, count(*) as n, min(created_at), max(created_at) "
        "from conversation_messages group by session_id order by max(created_at) desc"
    )
    rows = cur.fetchall()
    if not rows:
        print("no conversations stored yet")
        return
    for session_id, count, first, last in rows:
        print(f"{session_id}\n    {count} 条 | {first} → {last}")


def show_session(session_id: str) -> None:
    con = _conn()
    cur = con.cursor()
    cur.execute(
        "select role, content, created_at from conversation_messages "
        "where session_id = ? order by id",
        (session_id,),
    )
    rows = cur.fetchall()
    if not rows:
        print(f"no messages for {session_id}")
        return
    for role, content, created in rows:
        text = (content or "").replace("\n", " ")
        print(f"[{created}] {role}: {text[:300]}")


def tail(limit: int) -> None:
    con = _conn()
    cur = con.cursor()
    cur.execute("select session_id, role, content, created_at from conversation_messages order by id desc limit ?", (limit,))
    for session_id, role, content, created in reversed(cur.fetchall()):
        text = (content or "").replace("\n", " ")
        print(f"[{created}] {session_id} | {role}: {text[:200]}")


def main() -> int:
    args = sys.argv[1:]
    if not args:
        list_sessions()
    elif args[0] == "--tail":
        tail(int(args[1]) if len(args) > 1 else 20)
    else:
        show_session(args[0])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
