import json
from dataclasses import replace
from types import SimpleNamespace

from bot.commands.chat import ChatCommand
from bot.feishu_group_analysis import run_scoped_chat
from bot.feishu_group_scope import FeishuGroupScope
from bot.models import BotMessage, ChatType
from scripts.check_feishu_group_replies import find_issues, record_check
from src.agent.tools.registry import ToolDefinition, ToolRegistry


def row(message_id, sender_type, stamp, *, sender_id="ou_user", text="/help", parent=None, mention="ou_bot"):
    return {"message_id": message_id, "sender": {"sender_type": sender_type, "id": sender_id},
            "create_time": str(stamp * 1000), "msg_type": "text", "parent_id": parent,
            "mentions": [{"id": mention}], "body": {"content": text}}


def test_patrol_ignores_idle_traffic_and_accepts_only_the_bound_bot_final_reply():
    ok = row("ok", "user", 100)
    other = row("other", "user", 100, mention="ou_other_bot")
    wrong_reply = row("wrong", "app", 102, sender_id="cli_other", parent="ok")
    final = row("final", "app", 103, sender_id="cli_bot", parent="ok")
    assert find_issues([], "ou_bot", "cli_bot", set(), set(), 0, 1000) == set()
    assert find_issues([ok, other, wrong_reply, final], "ou_bot", "cli_bot", {"ok"}, set(), 0, 1000) == set()
    assert find_issues([ok, wrong_reply], "ou_bot", "cli_bot", {"ok"}, set(), 0, 1000) == {("reply_timeout", "ok")}


def test_patrol_distinguishes_failure_missing_inbound_timeout_and_withdrawal():
    messages = [row(key, "user", 100) for key in ("error", "not_received", "delivered", "late", "timeout")]
    withdrawn = dict(row("withdrawn", "user", 100), deleted=True)
    replies = [row("error-reply", "app", 101, sender_id="cli_bot", parent="error", text="❌ 错误：无法识别标的"),
               row("late-reply", "app", 750, sender_id="cli_bot", parent="late"),
               row("ack", "app", 101, sender_id="cli_bot", parent="timeout", text="收到，正在分析…")]
    assert find_issues(messages + replies + [withdrawn], "ou_bot", "cli_bot",
                       {"error", "delivered", "timeout", "late"}, {"delivered"}, 0, 1000) == {
        ("error_reply", "error"), ("missing_inbound", "not_received"),
        ("delivery_failed", "delivered"), ("reply_timeout", "timeout"), ("slow_reply", "late"),
    }


def test_patrol_deduplicates_failures_and_records_outage_after_recovery(tmp_path):
    state = tmp_path / "state.json"
    log = tmp_path / "patrol.log"
    outage = {("service_unavailable", "")}
    assert record_check(state, log, 1000, outage)["new"] == 1
    assert record_check(state, log, 1100, outage)["new"] == 0
    assert record_check(state, log, 1200, set())["issues"] == 0
    assert record_check(state, log, 1300, outage)["new"] == 1
    assert json.loads(state.read_text())["last_checked"] == 1300


def test_bound_group_checks_sender_and_account_binding_before_analysis(monkeypatch):
    scope = FeishuGroupScope("oc_group", "ou_bot", "ou_owner", ())
    monkeypatch.setattr("bot.commands.chat.feishu_group_scope", lambda _message: scope)
    monkeypatch.setattr("bot.commands.chat.get_config", lambda: SimpleNamespace(agent_mode=True))
    original = "分析下我的持仓"
    msg = BotMessage("feishu", "message", "ou_owner", "owner", "oc_group", ChatType.GROUP, original)
    assert "暂停" in ChatCommand().execute(msg, [original]).text
    scope = replace(scope, account_ids=(1,))
    assert "暂停" in ChatCommand().execute(replace(msg, user_id="ou_other"), [original]).text


def test_bound_group_tool_registry_limits_portfolio_to_verified_evidence(monkeypatch):
    original = ToolRegistry()

    def unscoped_snapshot(**_arguments):
        raise AssertionError("The unscoped portfolio tool must never run")

    original.register(ToolDefinition("get_portfolio_snapshot", "snapshot", [], unscoped_snapshot))
    monkeypatch.setattr("src.agent.factory.get_tool_registry", lambda _config: original)
    evidence = {"accounts": [{"account_id": 1}], "quotes": {"600410": {"time": "2026-11-30T11:30:00+08:00", "source": "tencent"}}}
    monkeypatch.setattr("bot.feishu_group_analysis.load_evidence", lambda _question, ids: evidence if ids == (1,) else None)

    def build(_config, *, skills, tool_registry):
        def chat(*, message, session_id):
            if message == "公开行情":
                assert "get_portfolio_snapshot" not in tool_registry
            else:
                tool = tool_registry.get("get_portfolio_snapshot")
                assert tool.handler(account_id=999)["snapshot"] == evidence
            return SimpleNamespace(success=True, content="已分析")

        return SimpleNamespace(chat=chat)

    monkeypatch.setattr("src.agent.factory.build_agent_executor", build)
    assert run_scoped_chat(None, "公开行情", "public", None, ()).content == "已分析"
    result = run_scoped_chat(None, "我的持仓", "portfolio", None, (1,))
    assert "2026-11-30T11:30:00+08:00" in result.content
