from datetime import date, datetime, timezone
import json
from unittest.mock import Mock

import pytest

from bot.feishu_group_scope import FeishuGroupScope
from bot.models import BotMessage, ChatType
from bot.platforms import feishu_stream
from src.config import Config
from src.services.portfolio_service import PortfolioService
from src.storage import DatabaseManager


OWNER = "ou_VerifiedOwner"
CHAT = "oc_PrivateChat"


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("", encoding="utf-8")
    monkeypatch.setenv("ENV_FILE", str(env))
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "portfolio.sqlite"))
    Config.reset_instance()
    DatabaseManager.reset_instance()
    portfolio = PortfolioService()
    caixin = portfolio.create_account(name="财信-测试", broker="财信证券", market="cn", base_currency="CNY")["id"]
    citic = portfolio.create_account(name="中信-测试", broker="中信证券", market="cn", base_currency="CNY")["id"]
    for account, quantity in ((caixin, 1100), (citic, 400)):
        portfolio.record_trade(account_id=account, symbol="600410", trade_date=date(2026, 11, 27),
                               side="buy", quantity=quantity, price=18)
    monkeypatch.setattr(feishu_stream, "load_scope", lambda: FeishuGroupScope("oc_AuthorizedGroup", "ou_Bot", OWNER, (caixin, citic)))
    try:
        yield portfolio, caixin, citic
    finally:
        DatabaseManager.reset_instance()
        Config.reset_instance()


def test_trade_text_stays_out_of_group_chat_and_agent(monkeypatch):
    monkeypatch.setattr(feishu_stream, "load_scope", lambda: FeishuGroupScope("oc_AuthorizedGroup", "ou_Bot", OWNER, (1, 2)))
    on_message = Mock()
    reply = Mock()
    handler = feishu_stream.FeishuStreamHandler(on_message, reply)
    message = BotMessage(
        platform="feishu", message_id="om_Event", user_id=OWNER, user_name=OWNER,
        chat_id="oc_AuthorizedGroup", chat_type=ChatType.GROUP,
        content="财信 卖出 000530 400股 14.30",
    )
    try:
        handler._process_message(message)
        on_message.assert_not_called()
        reply.reply_card.assert_not_called()
        assert "私聊" in reply.reply_text.call_args.kwargs["text"]
        assert "000530" not in reply.reply_text.call_args.kwargs["text"]
    finally:
        handler.shutdown()


def test_trade_text_is_hidden_from_incoming_logs(caplog):
    reply = Mock()
    handler = feishu_stream.FeishuStreamHandler(Mock(), reply)
    message = BotMessage(
        platform="feishu", message_id="om_Event", user_id=OWNER, user_name=OWNER,
        chat_id=CHAT, chat_type=ChatType.PRIVATE,
        content="财信 卖出 000530 400股 14.30",
    )
    try:
        with caplog.at_level("INFO"):
            handler._log_incoming_message(message)
        assert "trade text omitted" in caplog.text
        assert "000530" not in caplog.text
    finally:
        handler.shutdown()


def test_card_transport_sends_structured_buttons_and_can_replace_them():
    client = object.__new__(feishu_stream.FeishuReplyClient)
    client._client = Mock()
    message = client._client.im.v1.message
    message.reply.return_value.success.return_value = True
    message.patch.return_value.success.return_value = True
    draft = {"elements": [{"tag": "action", "actions": [{"value": {"action": "portfolio_trade_confirm"}}]}]}
    receipt = {"elements": []}

    assert client.reply_card(draft, message_id="om_UserMessage")
    request = message.reply.call_args.args[0]
    assert request.request_body.msg_type == "interactive"
    assert json.loads(request.request_body.content) == draft

    assert client.update_card(receipt, message_id="om_Card")
    request = message.patch.call_args.args[0]
    assert json.loads(request.request_body.content) == receipt


def test_private_message_and_card_callback_confirm_a_mixed_batch_once(ledger):
    from lark_oapi.api.im.v1 import P2ImMessageReceiveV1
    from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTrigger

    portfolio, caixin, citic = ledger
    body = "财信 卖出 600410 100股 22.99\n财信 买入 600410 100股 22.60\n中信 卖出 600410 100股 22.88"
    stamp = str(int(datetime(2026, 11, 30, 2, tzinfo=timezone.utc).timestamp() * 1000))
    reply = Mock()
    on_message = Mock()
    handler = feishu_stream.FeishuStreamHandler(on_message, reply)
    # Run the real callbacks inline so all writes and outbound SDK payloads can be asserted.
    handler._executor.submit = Mock(side_effect=lambda fn, *args: fn(*args))

    def text_event(message_id, sender=OWNER):
        return P2ImMessageReceiveV1({"event": {
            "sender": {"sender_id": {"open_id": sender}},
            "message": {"message_id": message_id, "chat_id": CHAT, "chat_type": "p2p",
                        "message_type": "text", "create_time": stamp,
                        "content": json.dumps({"text": body})},
        }})

    def callback(value, user=OWNER, chat=CHAT):
        return P2CardActionTrigger({"event": {
            "operator": {"open_id": user},
            "action": {"tag": "button", "value": value},
            "context": {"open_message_id": "om_Card", "open_chat_id": chat},
        }})

    try:
        handler.handle_message(text_event("om_Unrelated", sender="ou_Unrelated"))
        reply.reply_card.assert_not_called()
        handler.handle_message(text_event("om_Trade"))
        on_message.assert_not_called()
        card = reply.reply_card.call_args.args[0]
        assert card["header"]["title"]["content"] == "成交记账预演"
        assert "成交后数量 1000" in str(card)
        assert "成交后数量 1100" in str(card)
        assert "成交后数量 300" in str(card)
        assert "费税待核" in str(card)
        assert portfolio.list_trade_events(account_id=caixin)["total"] == 1
        assert portfolio.list_trade_events(account_id=citic)["total"] == 1
        value = next(element["actions"][0]["value"] for element in card["elements"] if element["tag"] == "action")
        assert handler.handle_card_action(callback(value, user="ou_Unrelated")).toast.type == "error"
        handler.handle_card_action(callback(value, chat="oc_DifferentChat"))
        assert portfolio.list_trade_events(account_id=caixin)["total"] == 1
        reply.update_card.assert_not_called()

        assert handler.handle_card_action(callback(value)).toast.type == "info"
        receipt = reply.update_card.call_args.args[0]
        assert receipt["header"]["title"]["content"] == "成交已记账"
        assert all(element["tag"] != "action" for element in receipt["elements"])
        after = [portfolio.list_trade_events(account_id=aid, date_from=date(2026, 11, 30)) for aid in (caixin, citic)]
        assert [[item["side"] for item in sorted(account["items"], key=lambda row: row["id"])] for account in after] == [
            ["sell", "buy"], ["sell"],
        ]
        assert all("待" in item["note"] for account in after for item in account["items"])

        handler.handle_card_action(callback(value))
        handler.handle_message(text_event("om_TradeSentAgain"))
        assert reply.reply_card.call_args.args[0]["header"]["title"]["content"] == "成交已记账"
        assert portfolio.list_trade_events(account_id=caixin)["total"] == 3
        assert portfolio.list_trade_events(account_id=citic)["total"] == 2
    finally:
        handler.shutdown()
