from datetime import date
import io
import json
from unittest.mock import Mock

import pytest
from lark_oapi.api.im.v1 import P2ImMessageReceiveV1

from bot.feishu_group_scope import FeishuGroupScope
from bot.platforms import feishu_stream

OWNER = "ou_VerifiedOwner"
CHAT = "oc_PrivateChat"


def _image_event(*, sender=OWNER, chat_type="p2p", key="img_v3_LocalFixture"):
    return P2ImMessageReceiveV1({"event": {
        "sender": {"sender_id": {"open_id": sender}},
        "message": {
            "message_id": "om_Fixture", "chat_id": CHAT, "chat_type": chat_type,
            "message_type": "image", "content": json.dumps({"image_key": key}),
            "create_time": "1796119200000",
        },
    }})


def test_authorized_image_event_is_preserved_for_processing(monkeypatch):
    monkeypatch.setattr(feishu_stream, "load_scope", lambda: FeishuGroupScope("oc_Group", "ou_Bot", OWNER, (1, 2)))
    handler = feishu_stream.FeishuStreamHandler(Mock(), Mock())
    try:
        received = handler._parse_event_message(_image_event())
        assert received is not None
        assert received.image_key == "img_v3_LocalFixture"
        assert not received.content
    finally:
        handler.shutdown()


def test_only_the_bound_owner_in_private_can_reach_image_download(monkeypatch):
    monkeypatch.setattr(feishu_stream, "load_scope", lambda: FeishuGroupScope("oc_Group", "ou_Bot", OWNER, (1, 2)))
    reply = Mock()
    handler = feishu_stream.FeishuStreamHandler(Mock(), reply)
    try:
        for event in (_image_event(sender="ou_Unrelated"), _image_event(chat_type="group"), _image_event(key="bad/key")):
            handler.handle_message(event)
        reply.download_message_image.assert_not_called()
    finally:
        handler.shutdown()


def test_download_uses_bound_message_resource_and_rejects_oversized_payload(monkeypatch):
    monkeypatch.setattr(feishu_stream, "MAX_TRADE_IMAGE_BYTES", 8)
    client = object.__new__(feishu_stream.FeishuReplyClient)
    client._client = Mock()
    get = client._client.im.v1.message_resource.get
    get.return_value.success.return_value = True
    get.return_value.file = io.BytesIO(b"12345678")
    assert client.download_message_image(message_id="om_Fixture",image_key="img_Fixture") == b"12345678"
    req = get.call_args.args[0]
    assert (req.message_id,req.file_key,req.type) == ("om_Fixture","img_Fixture","image")
    get.return_value.file = io.BytesIO(b"123456789")
    with pytest.raises(ValueError, match="12 MB"):
        client.download_message_image(message_id="om_Fixture",image_key="img_Fixture")


def test_holdings_image_returns_read_only_diff_without_the_agent_or_trade_staging(monkeypatch):
    from bot import feishu_trade_image

    monkeypatch.setattr(feishu_stream, "load_scope", lambda: FeishuGroupScope("oc_Group", "ou_Bot", OWNER, (1, 2)))
    engine = Mock(return_value={"kind": "holdings", "account": "财信", "summary": "已识别持仓", "holdings": [
        {"symbol": "600111", "quantity": 300},
    ]})
    monkeypatch.setattr(feishu_trade_image, "recognize_trade_image", engine)
    service = Mock()
    monkeypatch.setattr(feishu_stream, "TradingBatchService", service)
    from src.services import portfolio_service
    portfolio = Mock()
    portfolio.list_accounts.return_value = [
        {"id": 1, "market": "cn", "broker": "财信证券"},
        {"id": 2, "market": "cn", "broker": "中信证券"},
    ]
    portfolio.get_portfolio_snapshot.return_value = {"accounts": [
        {"account_id": 1, "positions": [{"symbol": "600111", "quantity": 0}]},
    ]}
    monkeypatch.setattr(portfolio_service,"PortfolioService",lambda:portfolio)
    on_message, reply = Mock(), Mock()
    reply.download_message_image.return_value = b"local fixture"
    handler = feishu_stream.FeishuStreamHandler(on_message, reply)
    handler._executor.submit = Mock(side_effect=lambda fn, *args: fn(*args))
    try:
        handler.handle_message(_image_event())
        text = reply.reply_text.call_args.kwargs["text"]
        assert "600111：截图 300，账本 0" in text and "完整持仓表" in text
        assert portfolio.get_portfolio_snapshot.call_args.kwargs["read_only"]
        reply.reply_card.assert_not_called()
        service.assert_not_called()
        on_message.assert_not_called()
    finally:
        handler.shutdown()


def test_complete_holdings_auto_update_only_the_bound_broker_snapshot(monkeypatch):
    from bot import feishu_trade_image
    from src.services import broker_holding_snapshot

    monkeypatch.setattr(feishu_stream, "load_scope", lambda: FeishuGroupScope("oc_Group", "ou_Bot", OWNER, (1, 2)))
    result = {"kind": "holdings", "account": "财信", "summary": "已识别持仓", "snapshot_complete": True,
              "totals": {"cash": 100, "market_value": 1000, "total_equity": 1100},
              "holdings": [{"symbol": "600111", "quantity": 100, "market_value": 1000, "price": 10}]}
    monkeypatch.setattr(feishu_trade_image, "recognize_trade_image", Mock(return_value=result))
    snapshot = Mock()
    snapshot.return_value.save.return_value = {"saved": True, "reason": "saved"}
    monkeypatch.setattr(broker_holding_snapshot, "BrokerHoldingSnapshotService", snapshot)
    service, on_message, reply = Mock(), Mock(), Mock()
    monkeypatch.setattr(feishu_stream, "TradingBatchService", service)
    reply.download_message_image.return_value = b"local fixture"
    handler = feishu_stream.FeishuStreamHandler(on_message, reply)
    handler._holding_image_account = Mock(return_value=1)
    handler._compare_holding_image = Mock(return_value="")
    handler._executor.submit = Mock(side_effect=lambda fn, *args: fn(*args))
    try:
        handler.handle_message(_image_event())
        saved = snapshot.return_value.save.call_args.kwargs
        assert saved["account_id"] == 1
        assert saved["cash"] == 100 and saved["holdings"] == result["holdings"]
        assert saved["source_id"].startswith("feishu-funds-image:")
        assert saved["observed_at"].tzinfo is not None
        assert "券商快照已更新" in reply.reply_text.call_args.kwargs["text"]
        service.assert_not_called()
        on_message.assert_not_called()
    finally:
        handler.shutdown()


def test_recognized_statement_enters_existing_confirm_card_flow_without_auto_writing(monkeypatch):
    from bot import feishu_trade_image

    monkeypatch.setattr(feishu_stream, "load_scope", lambda: FeishuGroupScope("oc_Group", "ou_Bot", OWNER, (1, 2)))
    trade = {"account": "财信", "symbol": "600111", "quantity": 300, "trade_date": date(2026,12,1)}
    monkeypatch.setattr(feishu_trade_image, "recognize_trade_image",
                        Mock(return_value={"kind": "trades", "trades": [trade]}))
    service = Mock()
    service.return_value.stage.return_value = {
        "status": "pending", "rows": [], "trade_count": 1, "duplicate_count": 0, "token": "fixture",
    }
    monkeypatch.setattr(feishu_stream, "TradingBatchService", service)
    on_message, reply = Mock(), Mock()
    reply.download_message_image.return_value = b"local fixture"
    handler = feishu_stream.FeishuStreamHandler(on_message, reply)
    handler._executor.submit = Mock(side_effect=lambda fn, *args: fn(*args))
    try:
        handler.handle_message(_image_event())
        service.return_value.stage.assert_called_once_with(owner_id=OWNER,chat_id=CHAT,message_id="om_Fixture",
                                                            trades=[trade],account_ids=(1,2))
        card = reply.reply_card.call_args.args[0]
        assert card["header"]["title"]["content"] == "成交记账预演"
        service.return_value.confirm.assert_not_called()
        on_message.assert_not_called()
    finally:
        handler.shutdown()


def test_complete_holdings_comparison_reports_cash_and_ledger_only_positions(monkeypatch):
    from src.services import portfolio_service

    portfolio = Mock()
    portfolio.get_portfolio_snapshot.return_value = {"accounts": [{
        "account_id": 1, "total_cash": 2000.00, "positions": [{"symbol": "000001", "quantity": 300}],
    }]}
    monkeypatch.setattr(portfolio_service, "PortfolioService", lambda: portfolio)
    result = {"snapshot_complete": True, "totals": {"cash": 3250.25}, "holdings": []}
    summary = feishu_stream.FeishuStreamHandler._compare_holding_image(result, 1, date(2026, 12, 1))
    assert "000001：截图 0，账本 300" in summary
    assert "截图 3,250.25，账本 2,000.00，截图比账本 +1,250.25 元" in summary
    portfolio.get_portfolio_snapshot.assert_called_once_with(account_id=1, as_of=date(2026, 12, 1), read_only=True)
