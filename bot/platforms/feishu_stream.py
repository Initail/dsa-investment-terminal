# -*- coding: utf-8 -*-
"""
===================================
飞书 Stream 模式适配器
===================================

使用飞书官方 lark-oapi SDK 的 WebSocket 长连接模式接入机器人，
无需公网 IP 和 Webhook 配置。

优势：
- 不需要公网 IP 或域名
- 不需要配置 Webhook URL
- 通过 WebSocket 长连接接收消息
- 更简单的接入方式
- 内置自动重连和心跳保活

依赖：
pip install lark-oapi

飞书长连接文档：
https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/server-side-sdk/python--sdk/handle-events
"""

import hashlib
import json
import logging
import re
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from decimal import Decimal
from typing import Optional, Callable
from zoneinfo import ZoneInfo
import time

logger = logging.getLogger(__name__)

FEISHU_DOMAIN = "https://open.feishu.cn"
LARK_DOMAIN = "https://open.larksuite.com"
MAX_TRADE_IMAGE_BYTES = 12 * 1024 * 1024
_TRADE_IMAGE_KEY = re.compile(r"img_[A-Za-z0-9_-]{1,124}")

# 尝试导入飞书 SDK
try:
    import lark_oapi as lark
    from lark_oapi import ws
    from lark_oapi.api.im.v1 import (
        P2ImMessageReceiveV1,
        ReplyMessageRequest,
        ReplyMessageRequestBody,
        CreateMessageRequest,
        CreateMessageRequestBody,
        PatchMessageRequest,
        PatchMessageRequestBody,
        GetMessageResourceRequest,
    )
    from lark_oapi.core.const import (
        FEISHU_DOMAIN as SDK_FEISHU_DOMAIN,
        LARK_DOMAIN as SDK_LARK_DOMAIN,
    )

    FEISHU_DOMAIN = SDK_FEISHU_DOMAIN
    LARK_DOMAIN = SDK_LARK_DOMAIN
    FEISHU_SDK_AVAILABLE = True
except ImportError:
    FEISHU_SDK_AVAILABLE = False
    logger.warning("[Feishu Stream] lark-oapi SDK not installed, Stream mode unavailable")
    logger.warning("[Feishu Stream] Please run: pip install lark-oapi")

from bot.models import BotMessage, BotResponse, ChatType
from bot.feishu_group_scope import feishu_group_scope, is_portfolio_question, load_scope
from bot.feishu_trade_parser import is_trade_message, parse_trade_message
from bot.feishu_trade_cards import trade_batch_card
from src.formatters import format_feishu_markdown, chunk_content_by_max_bytes
from src.config import get_config
from src.repositories.portfolio_repo import PortfolioBusyError
from src.services.feishu_trade_service import TradingBatchService


def _resolve_feishu_domain(domain: Optional[str]) -> str:
    """Resolve the configured Feishu/Lark region to an SDK API domain."""
    raw_domain = str(domain or "feishu").strip().lower()
    if raw_domain in ("feishu", FEISHU_DOMAIN.lower()):
        return FEISHU_DOMAIN
    if raw_domain in ("lark", LARK_DOMAIN.lower()):
        return LARK_DOMAIN

    logger.warning(
        "[Feishu Stream] Invalid FEISHU_DOMAIN=%s, falling back to feishu",
        raw_domain,
    )
    return FEISHU_DOMAIN


class FeishuReplyClient:
    """
    飞书消息回复客户端

    使用飞书 API 发送回复消息。
    """

    def __init__(
            self,
            app_id: str,
            app_secret: str,
            domain: Optional[str] = None
    ):
        """
        Args:
            app_id: 飞书应用 ID
            app_secret: 飞书应用密钥
            domain: 飞书 API 区域（feishu/lark）或 SDK API 域名
        """
        if not FEISHU_SDK_AVAILABLE:
            raise ImportError("lark-oapi SDK 未安装")

        config = get_config()
        configured_domain = (
            domain
            if domain is not None
            else getattr(config, 'feishu_domain', 'feishu')
        )
        self._domain = _resolve_feishu_domain(configured_domain)

        self._client = lark.Client.builder() \
            .app_id(app_id) \
            .app_secret(app_secret) \
            .domain(self._domain) \
            .log_level(lark.LogLevel.WARNING) \
            .build()

        # 获取配置的最大字节数
        self._max_bytes = getattr(config, 'feishu_max_bytes', 20000)

    def download_message_image(self, *, message_id: str, image_key: str) -> bytes:
        request = (GetMessageResourceRequest.builder().message_id(message_id).file_key(image_key)
                   .type("image").build())
        response = self._client.im.v1.message_resource.get(request)
        if not response.success() or response.file is None:
            logger.warning("Feishu message image download failed: code=%s", response.code)
            raise ValueError("暂时无法读取这张飞书图片，请重新发送原图。若仍失败，请检查飞书应用的消息资源读取权限。")
        with response.file as stream:
            content = stream.read(MAX_TRADE_IMAGE_BYTES + 1)
        if not content or len(content) > MAX_TRADE_IMAGE_BYTES:
            raise ValueError("图片为空或大于 12 MB，请裁出券商表格再发送。")
        return content

    def reply_card(self, card: dict, *, message_id: str) -> bool:
        body = ReplyMessageRequestBody.builder().content(json.dumps(card, ensure_ascii=False)).msg_type("interactive").build()
        request = ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
        response = self._client.im.v1.message.reply(request)
        if not response.success():
            logger.warning("Feishu card reply failed: code=%s", response.code)
        return response.success()

    def update_card(self, card: dict, *, message_id: str) -> bool:
        body = PatchMessageRequestBody.builder().content(json.dumps(card, ensure_ascii=False)).build()
        request = PatchMessageRequest.builder().message_id(message_id).request_body(body).build()
        response = self._client.im.v1.message.patch(request)
        if not response.success():
            logger.warning("Feishu card update failed: code=%s", response.code)
        return response.success()

    def _send_interactive_card(self, content: str, message_id: Optional[str] = None,
                               chat_id: Optional[str] = None,
                               receive_id_type: str = "chat_id",
                               at_user: bool = False, user_id: Optional[str] = None,
                               title: Optional[str] = None,
                               image_key: Optional[str] = None) -> bool:
        """
        发送交互卡片消息（支持 Markdown 渲染）

        Args:
            content: Markdown 格式的内容
            message_id: 原消息 ID（回复时使用）
            chat_id: 会话 ID（主动发送时使用）
            receive_id_type: 接收者 ID 类型
            at_user: 是否 @用户
            user_id: 用户 open_id（at_user=True 时需要）

        Returns:
            是否发送成功
        """
        try:
            # 如果需要 @用户，在内容前添加 @ 标记
            final_content = content
            if at_user and user_id:
                final_content = f"<at user_id=\"{user_id}\"></at> {content}"

            # 构建交互卡片 payload
            elements: list[dict] = []
            if image_key:
                elements.append({
                    "tag": "img",
                    "img_key": image_key,
                    "alt": {"tag": "plain_text", "content": title or "trend"},
                })
            elements.append({
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": final_content
                }
            })
            elements.append({"tag": "hr"})
            elements.append({
                "tag": "action",
                "actions": [{
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "换策略"},
                    "type": "default",
                    "value": {"action": "open_skill_card"},
                }],
            })
            elements.append({
                "tag": "note",
                "elements": [{"tag": "plain_text", "content": "DSA 持仓雷达 · 虾家三少"}],
            })

            card_data: dict = {"config": {"wide_screen_mode": True}, "elements": elements}
            if title:
                card_data["header"] = {
                    "title": {"tag": "plain_text", "content": title[:60]},
                    "template": "blue",
                }

            content_json = json.dumps(card_data)

            if message_id:
                # 回复消息
                request = ReplyMessageRequest.builder() \
                    .message_id(message_id) \
                    .request_body(
                    ReplyMessageRequestBody.builder()
                    .content(content_json)
                    .msg_type("interactive")
                    .build()
                ) \
                    .build()
                response = self._client.im.v1.message.reply(request)
            else:
                # 主动发送消息
                request = CreateMessageRequest.builder() \
                    .receive_id_type(receive_id_type) \
                    .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(chat_id)
                    .content(content_json)
                    .msg_type("interactive")
                    .build()
                ) \
                    .build()
                response = self._client.im.v1.message.create(request)

            if not response.success():
                logger.error(
                    f"[Feishu Stream] Failed to send interactive card: code={response.code}, "
                    f"msg={response.msg}, log_id={response.get_log_id()}"
                )
                return False

            logger.debug("[Feishu Stream] Interactive card sent successfully")
            return True

        except Exception as e:
            logger.error(f"[Feishu Stream] Interactive card send exception: {e}")
            return False

    def reply_text(self, message_id: str, text: str, at_user: bool = False,
                   user_id: Optional[str] = None,
                   title: Optional[str] = None,
                   image_key: Optional[str] = None) -> bool:
        """
        回复文本消息（支持交互卡片和分段发送）

        Args:
            message_id: 原消息 ID
            text: 回复文本
            at_user: 是否 @用户
            user_id: 用户 open_id（at_user=True 时需要）

        Returns:
            是否发送成功
        """
        # 将文本转换为飞书 Markdown 格式
        formatted_text = format_feishu_markdown(text)

        # 检查是否需要分段发送
        content_bytes = len(formatted_text.encode('utf-8'))
        if content_bytes > self._max_bytes:
            logger.info(
                f"[Feishu Stream] Reply message content too long ({content_bytes} bytes), sending in chunks"
            )
            return self._send_to_chat_chunked(
                formatted_text,
                lambda chunk: self._send_interactive_card(
                    chunk,
                    message_id=message_id,
                    at_user=at_user,
                    user_id=user_id,
                    title=title,
                    image_key=image_key,
                ),
            )

        # 单条消息，使用交互卡片
        return self._send_interactive_card(
            formatted_text, message_id=message_id, at_user=at_user, user_id=user_id,
            title=title, image_key=image_key,
        )

    def send_to_chat(self, chat_id: str, text: str,
                     receive_id_type: str = "chat_id") -> bool:
        """
        发送消息到指定会话（支持交互卡片和分段发送）

        Args:
            chat_id: 会话 ID
            text: 消息文本
            receive_id_type: 接收者 ID 类型，默认 chat_id

        Returns:
            是否发送成功
        """
        # 将文本转换为飞书 Markdown 格式
        formatted_text = format_feishu_markdown(text)

        # 检查是否需要分段发送
        content_bytes = len(formatted_text.encode('utf-8'))
        if content_bytes > self._max_bytes:
            logger.info(
                f"[Feishu Stream] Outbound message content too long ({content_bytes} bytes), sending in chunks"
            )
            return self._send_to_chat_chunked(
                formatted_text,
                lambda chunk: self._send_interactive_card(
                    chunk,
                    chat_id=chat_id,
                    receive_id_type=receive_id_type,
                ),
            )

        # 单条消息，使用交互卡片
        return self._send_interactive_card(formatted_text, chat_id=chat_id, receive_id_type=receive_id_type)

    def _send_to_chat_chunked(self, content: str, send_func: Callable[[str], bool]) -> bool:
        """
        分批发送消息（支持交互卡片和分段发送）

        Args:
            content: 消息文本
            send_func: 发送单个分片的函数，返回是否发送成功

        Returns:
            是否全部发送成功
        """
        chunks = chunk_content_by_max_bytes(content, self._max_bytes, add_page_marker=True)
        success_count = 0
        for i, chunk in enumerate(chunks):
            if send_func(chunk):
                success_count += 1
            else:
                logger.error(f"[Feishu Stream] Failed to send message: {chunk}")
            if i < len(chunks) - 1:
                time.sleep(1)
        return success_count == len(chunks)


_CHART_INTENT_WORDS = (
    "走势", "趋势", "k线", "K线", "技术", "技术面", "形态", "均线", "支撑", "压力",
    "背离", "买点", "卖点", "止损", "止盈", "加仓", "减仓", "清仓", "怎么操作",
    "怎么走", "明天", "明天要", "图", "分析一下",
    "能拿", "还能拿", "该不该", "要不要", "怎么办", "怎么处理", "如何操作", "该卖", "该买",
)

_CHART_SKIP_WORDS = ("持仓一览", "盈亏", "大盘", "复盘", "策略", "历史", "状态", "新闻", "公告", "配置")


def _wants_chart(text: str) -> bool:
    """Rule-based intent gate: attach a chart only for technical/action questions.

    A bare stock code is not enough — "持仓怎么样" must not trigger a chart,
    while "贵州茅台明天怎么操作" must.
    """
    body = (text or "").strip()
    if len(body) < 4:
        return False
    if any(word in body for word in _CHART_INTENT_WORDS):
        return True
    if body.startswith(("/analyze", "/ask")):
        return True
    return False


_COMPARE_INTENT_WORDS = ("对比", "比较", "谁强", "强弱", "表现", "排名", "相对", "跑赢", "跑输")


def _wants_compare(text: str) -> bool:
    body = (text or "").strip()
    return len(body) >= 4 and any(word in body for word in _COMPARE_INTENT_WORDS)


_STRATEGY_CARD_WORDS = ("/策略", "/skill", "/skills", "策略卡片", "策略选择", "选策略", "换策略", "切换策略")


def _wants_strategy_card(text: str) -> bool:
    """Open the strategy picker for short requests like "策略卡片" or "/策略"."""
    body = (text or "").strip()
    if not body or len(body) > 16:
        return False
    if any(ch.isdigit() for ch in body):
        return False
    return any(word in body for word in _STRATEGY_CARD_WORDS)


class FeishuStreamHandler:
    """
    飞书 Stream 模式消息处理器

    将 SDK 的事件转换为统一的 BotMessage 格式，
    并调用命令分发器处理。
    """

    def __init__(
            self,
            on_message: Callable[[BotMessage], BotResponse],
            reply_client: FeishuReplyClient
    ):
        """
        Args:
            on_message: 消息处理回调函数，接收 BotMessage 返回 BotResponse
            reply_client: 飞书回复客户端
        """
        self._on_message = on_message
        self._reply_client = reply_client
        self._logger = logger
        # Different conversations can run in parallel, but one conversation
        # must stay FIFO so multi-turn chat and replies do not get reordered.
        self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="feishu-msg")
        self._pending_messages: dict[str, deque[BotMessage]] = {}
        self._active_conversations: set[str] = set()
        self._queue_lock = threading.Lock()
        self._shutdown = False

    def _conversation_key(self, bot_message: BotMessage) -> str:
        """Return the ordering key used for per-conversation FIFO processing."""
        if bot_message.chat_type == ChatType.PRIVATE:
            return bot_message.chat_id or bot_message.user_id or bot_message.message_id

        chat_id = bot_message.chat_id or "unknown-chat"
        user_id = bot_message.user_id or "unknown-user"
        return f"{chat_id}:{user_id}"

    def _enqueue_message(self, bot_message: BotMessage) -> None:
        """Queue a message and start a worker when its conversation is idle."""
        if self._shutdown:
            self._logger.debug("[Feishu Stream] Handler already stopped, dropping message")
            return

        conversation_key = self._conversation_key(bot_message)
        should_start_worker = False

        with self._queue_lock:
            self._pending_messages.setdefault(conversation_key, deque()).append(bot_message)
            if conversation_key not in self._active_conversations:
                self._active_conversations.add(conversation_key)
                should_start_worker = True

        if should_start_worker:
            try:
                self._executor.submit(self._drain_conversation, conversation_key)
            except RuntimeError as exc:
                with self._queue_lock:
                    self._active_conversations.discard(conversation_key)
                    self._pending_messages.pop(conversation_key, None)
                self._logger.error("[Feishu Stream] Failed to start message handler thread: %s", exc)

    def _drain_conversation(self, conversation_key: str) -> None:
        """Drain one conversation queue in FIFO order."""
        while True:
            with self._queue_lock:
                queue = self._pending_messages.get(conversation_key)
                if not queue:
                    self._pending_messages.pop(conversation_key, None)
                    self._active_conversations.discard(conversation_key)
                    return
                bot_message = queue.popleft()

            self._process_message(bot_message)

    def _build_rich_parts(self, bot_message: BotMessage) -> tuple[Optional[str], Optional[str]]:
        """Return (card_title, image_key) with a locally rendered trend chart.

        Only builds a chart when the user's message names a 6-digit A-share code;
        every other reply stays text-only to keep latency low.
        """
        import re

        text = bot_message.content or ""
        if not _wants_chart(text):
            return None, None
        match = re.search(r"(?<!\d)(\d{6})(?!\d)", text)
        code = match.group(1) if match else ""
        if not code:
            # Fall back to a Chinese name (e.g. "贵州茅台") resolved via the shared index.
            try:
                from src.services.name_to_code_resolver import resolve_name_to_code

                for candidate in re.findall(r"[\u4e00-\u9fa5]{2,6}", text)[:4]:
                    resolved = resolve_name_to_code(candidate)
                    if resolved:
                        code = resolved
                        break
            except Exception:
                code = ""
        if not code:
            return None, None
        try:
            from bot.feishu_card import _token, render_chart, upload_image
            from src.config import get_config

            config = get_config()
            app_id = getattr(config, "feishu_app_id", "") or ""
            app_secret = getattr(config, "feishu_app_secret", "") or ""
            if not app_id or not app_secret:
                return None, None
            symbol = ("sh" if code.startswith(("6", "9")) else "sz") + code
            png = render_chart(symbol, f"{code} · 近 60 日")
            if not png:
                return None, None
            image_key = upload_image(_token(app_id, app_secret), png)
            return f"{code} · 行情与操作", image_key
        except Exception as exc:  # chart is optional, never block the reply
            logger.warning("[Feishu Stream] chart build failed: %s", exc)
            return None, None

    def _try_compare_card(self, bot_message: BotMessage) -> bool:
        """Answer "我的持仓谁强" with a normalized multi-stock chart card."""
        if not _wants_compare(bot_message.content or ""):
            return False
        try:
            from bot.feishu_card import _kline, _token, render_compare_chart, upload_image
            from src.config import get_config

            config = get_config()
            codes = [c.strip() for c in str(getattr(config, "stock_list", "") or "").split(",") if c.strip()]
            if len(codes) < 2:
                return False
            items = [((("sh" if c.startswith(("6", "9")) else "sz") + c), c) for c in codes]
            perf = []
            for symbol, label in items:
                bars = _kline(symbol, 60)
                if len(bars) >= 10:
                    perf.append((label, (bars[-1]["close"] / bars[0]["close"] - 1) * 100))
            if not perf:
                return False
            perf.sort(key=lambda x: -x[1])
            lines = ["**60 日相对表现**（60 日前 = 100）", ""]
            for label, chg in perf:
                lines.append(f"- {'🟢' if chg >= 0 else '🔴'} **{label}** {chg:+.1f}%")
            best, worst = perf[0], perf[-1]
            lines.append("")
            lines.append(f"最强 **{best[0]} {best[1]:+.1f}%**，最弱 **{worst[0]} {worst[1]:+.1f}%**，首尾差 {best[1] - worst[1]:.1f} 个百分点。")

            png = render_compare_chart(items, "持仓对比 · 近 60 日（归一化=100）")
            key = upload_image(_token(config.feishu_app_id, config.feishu_app_secret), png) if png else None
            self._reply_client.reply_text(
                message_id=bot_message.message_id,
                text="\n".join(lines),
                at_user=True,
                user_id=bot_message.user_id,
                title="持仓强弱对比 · 近 60 日",
                image_key=key,
            )
            return True
        except Exception as exc:
            logger.warning("[Feishu Stream] compare card failed: %s", exc)
            return False

    def handle_card_action(self, data):
        """Dispatch card actions using the identity and chat supplied by Feishu."""
        try:
            event = getattr(data, "event", None)
            action = getattr(event, "action", None) or {}
            value = getattr(action, "value", None) or {}
            operator = getattr(getattr(event, "operator", None), "open_id", "") or ""
            context = getattr(event, "context", None)
            message_id = getattr(context, "open_message_id", None)
            kind = value.get("action") if isinstance(value, dict) else None
            if kind in ("portfolio_trade_confirm", "portfolio_trade_cancel"):
                return self._queue_trade_action(kind, value.get("token"), operator, context)
            preset = value.get("preset") if isinstance(value, dict) else None
            self._logger.info(
                "[Feishu Stream] card action: kind=%s preset=%s operator=%s", kind, preset, operator
            )
            if not operator:
                return
            from bot import skill_prefs

            if kind == "open_skill_card":
                if message_id:
                    from bot.feishu_card import build_skill_card

                    card = build_skill_card(skill_prefs.get_label(operator))
                    self._reply_client._send_interactive_card(
                        json.dumps(card, ensure_ascii=False),
                        message_id=message_id,
                    )
                return

            if not preset:
                return

            label = skill_prefs.set_preset(operator, preset)
            if not label:
                return
            if message_id:
                self._reply_client.reply_text(
                    message_id=message_id,
                    text=f"已切换到「{label}」。直接问股票就行，例如：贵州茅台还能拿吗",
                    at_user=True,
                    user_id=operator,
                )
        except Exception as exc:  # pragma: no cover - callback must never crash the stream
            self._logger.warning("[Feishu Stream] card action failed: %s", exc)

    @staticmethod
    def _trade_toast(text: str, *, error: bool = False):
        from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse

        return P2CardActionTriggerResponse({"toast": {"type": "error" if error else "info", "content": text}})

    def _queue_trade_action(self, kind, token, owner_id, context):
        scope = load_scope()
        chat_id = getattr(context, "open_chat_id", None)
        message_id = getattr(context, "open_message_id", None)
        if (not scope or not scope.account_ids or scope.user_id != owner_id or not chat_id or not message_id
                or not isinstance(token, str) or not token or len(token) > 128):
            return self._trade_toast("无法验证本次记账确认。", error=True)
        try:
            self._executor.submit(self._apply_trade_action, kind, token, owner_id, chat_id, message_id)
        except RuntimeError:
            return self._trade_toast("记账服务正在重启，请稍后重试。", error=True)
        return self._trade_toast("正在处理，结果会显示在卡片上。")

    def _apply_trade_action(self, kind, token, owner_id, chat_id, message_id):
        try:
            scope = load_scope()
            if not scope or not scope.account_ids or scope.user_id != owner_id:
                return
            service = TradingBatchService()
            action = service.confirm if kind == "portfolio_trade_confirm" else service.cancel
            result = action(token=token, owner_id=owner_id, chat_id=chat_id, account_ids=scope.account_ids)
        except ValueError as exc:
            self._reply_client.reply_text(message_id=message_id, text=str(exc))
            return
        except PortfolioBusyError:
            self._reply_client.reply_text(message_id=message_id, text="持仓账本暂忙，请稍后再点一次。")
            return
        except Exception as exc:
            self._logger.warning("Feishu trade action failed (%s)", type(exc).__name__)
            self._reply_client.reply_text(message_id=message_id, text="记账处理失败。可重新点确认核对结果。")
            return
        try:
            card = trade_batch_card(result)
            try:
                if self._reply_client.update_card(card, message_id=message_id):
                    return
            except Exception as exc:
                self._logger.warning("Feishu trade receipt update failed (%s)", type(exc).__name__)
            self._reply_client.reply_card(card, message_id=message_id)
        except Exception as exc:
            self._logger.warning("Feishu trade receipt failed (%s)", type(exc).__name__)

    def _send_trade_preview(self, message: BotMessage, account_ids, trades) -> None:
        result = TradingBatchService().stage(
            owner_id=message.user_id, chat_id=message.chat_id, message_id=message.message_id,
            trades=trades, account_ids=account_ids,
        )
        if not self._reply_client.reply_card(trade_batch_card(result), message_id=message.message_id):
            self._reply_client.reply_text(message_id=message.message_id, text="确认卡发送失败，请重发同一条成交消息。")

    @staticmethod
    def _holding_image_account(account: str | None, account_ids: tuple[int, ...]) -> int | None:
        from src.services.portfolio_service import PortfolioService

        broker = {"财信": "财信证券", "中信": "中信证券"}.get(account)
        if broker is None:
            return None
        candidates = [item["id"] for item in PortfolioService().list_accounts()
                      if item["id"] in account_ids and item["market"] == "cn" and item["broker"] == broker]
        return candidates[0] if len(candidates) == 1 else None

    @staticmethod
    def _compare_holding_image(result: dict, account_id: int | None, as_of: date) -> str:
        from src.services.portfolio_service import PortfolioService

        complete = result.get("snapshot_complete", False)
        holdings = result.get("holdings", [])
        if account_id is None or not (holdings or complete):
            return ""
        accounts = PortfolioService().get_portfolio_snapshot(account_id=account_id, as_of=as_of, read_only=True)["accounts"]
        if len(accounts) != 1 or accounts[0]["account_id"] != account_id:
            return ""
        account = accounts[0]
        ledger = {position["symbol"]: position["quantity"] for position in account["positions"]}
        quantities = {}
        for row in holdings:
            symbol, quantity = row.get("symbol"), row.get("quantity")
            if isinstance(symbol, str) and re.fullmatch(r"[0-9]{6}", symbol) and type(quantity) is int and quantity >= 0:
                quantities[symbol] = quantity
        if complete:
            for symbol in ledger.keys() - quantities.keys():
                quantities[symbol] = 0
        lines = []
        for symbol, quantity in sorted(quantities.items()):
            ledger_quantity = ledger.get(symbol, 0)
            if ledger_quantity != quantity:
                ledger_text = f"{ledger_quantity:,.8f}".rstrip("0").rstrip(".")
                lines.append(f"{symbol}：截图 {quantity:,d}，账本 {ledger_text}")
        if not lines and (quantities or complete):
            lines.append("持仓股数一致。" if complete else f"已读取的 {len(quantities)} 行股数一致。")
        if complete and account.get("total_cash") is not None:
            cent = Decimal("0.01")
            broker_cash = Decimal(str(result["totals"]["cash"])).quantize(cent)
            ledger_cash = Decimal(str(account["total_cash"])).quantize(cent)
            cash_difference = broker_cash - ledger_cash
            if cash_difference:
                lines.append(f"现金：截图 {broker_cash:,.2f}，账本 {ledger_cash:,.2f}，截图比账本 {cash_difference:+,.2f} 元。")
            else:
                lines.append(f"现金一致：{broker_cash:,.2f} 元。")
        return f"\n\n与 {as_of} 的成交账本核对：\n" + "\n".join(lines) if lines else ""

    @staticmethod
    def _save_holding_image(result: dict, account_id: int, image: bytes, observed_at: datetime) -> str:
        from src.services.broker_holding_snapshot import BrokerHoldingSnapshotService

        as_of = date.fromisoformat(str(result["as_of"])) if result.get("as_of") else observed_at.date()
        totals = result["totals"]
        fields = ("symbol", "name", "quantity", "unit_cost", "price", "market_value", "unrealized_pnl")
        record = BrokerHoldingSnapshotService().save(
            account_id=account_id, as_of=as_of, observed_at=observed_at,
            source_id="feishu-funds-image:" + hashlib.sha256(image).hexdigest(),
            cash=totals["cash"], market_value=totals["market_value"], total_equity=totals["total_equity"],
            holdings=[{key: row[key] for key in fields if key in row} for row in result["holdings"]],
        )
        if record["saved"]:
            return f"\n\n{as_of} 券商快照已更新，可在持仓页查看。"
        if record["reason"] == "older":
            return "\n\n已存在时间更晚的券商快照。"
        return "\n\n这张图对应的券商快照已存在。"

    def _process_trade_image(self, message: BotMessage) -> None:
        try:
            scope = load_scope()
            if message.chat_type != ChatType.PRIVATE or not scope or scope.user_id != message.user_id or not scope.account_ids:
                return
            if not message.chat_id or not message.message_id or not _TRADE_IMAGE_KEY.fullmatch(message.image_key or ""):
                return
            from bot.feishu_trade_image import recognize_trade_image

            image = self._reply_client.download_message_image(message_id=message.message_id, image_key=message.image_key)
            observed_at = message.timestamp.astimezone(ZoneInfo("Asia/Shanghai"))
            trading_date = observed_at.date()
            result = recognize_trade_image(image, default_date=trading_date)
            if result["kind"] == "trades" and result.get("trades"):
                self._send_trade_preview(message, scope.account_ids, result["trades"])
                return
            summary = result.get("summary") or "这张图片缺少可核对的成交数据，请发有完整表头的券商交割单。"
            if result["kind"] == "holdings":
                account_id = self._holding_image_account(result.get("account"), scope.account_ids)
                if result.get("snapshot_complete") and account_id is not None:
                    summary += self._save_holding_image(result, account_id, image, observed_at)
                elif account_id is None:
                    summary += "\n\n无法核对券商账户，请保留账户名称后重拍。"
                else:
                    summary += "\n\n请重发含完整持仓表和资金汇总的原图，以便核对后更新券商快照。"
                comparison_date = date.fromisoformat(str(result["as_of"])) if result.get("as_of") else trading_date
                try:
                    summary += self._compare_holding_image(result, account_id, comparison_date)
                except Exception as exc:
                    self._logger.warning("Feishu broker snapshot comparison unavailable (%s)", type(exc).__name__)
                    summary += "\n\n暂时无法读取成交账本进行对照。"
            self._reply_client.reply_text(message_id=message.message_id, text=summary)
        except ValueError as exc:
            self._reply_client.reply_text(message_id=message.message_id, text=str(exc))
        except PortfolioBusyError:
            self._reply_client.reply_text(message_id=message.message_id, text="持仓账本暂忙，请稍后重发原图。")
        except Exception as exc:
            self._logger.warning("Feishu trade image processing failed (%s)", type(exc).__name__)
            self._reply_client.reply_text(message_id=message.message_id, text="图片识别暂时失败，请发送清楚的原图或逐行发送成交。")

    def _process_trade_message(self, message: BotMessage) -> None:
        if message.chat_type != ChatType.PRIVATE:
            self._reply_client.reply_text(message_id=message.message_id, text="请在机器人私聊中使用成交记账。")
            return
        try:
            scope = load_scope()
            if not scope or not scope.account_ids or scope.user_id != message.user_id or not message.chat_id:
                self._reply_client.reply_text(message_id=message.message_id, text="该私聊账号未获成交记账授权。")
                return
            trading_date = message.timestamp.astimezone(ZoneInfo("Asia/Shanghai")).date()
            trades = parse_trade_message(message.content, default_date=trading_date)
            self._send_trade_preview(message, scope.account_ids, trades)
        except ValueError as exc:
            self._reply_client.reply_text(message_id=message.message_id, text=str(exc))
        except PortfolioBusyError:
            self._reply_client.reply_text(message_id=message.message_id, text="持仓账本暂忙，请稍后重发同一条消息。")
        except Exception as exc:
            self._logger.warning("Feishu trade preview failed (%s)", type(exc).__name__)
            self._reply_client.reply_text(message_id=message.message_id, text="成交预演失败，请稍后重试。")

    def _process_message(self, bot_message: BotMessage) -> None:
        """Execute command handling off the SDK callback thread."""
        try:
            if bot_message.image_key:
                self._process_trade_image(bot_message)
                return
            text = (bot_message.content or "").strip()
            if is_trade_message(text):
                self._process_trade_message(bot_message)
                return
            group_scope = feishu_group_scope(bot_message)
            if _wants_strategy_card(text):
                from bot.feishu_card import build_skill_card
                from bot import skill_prefs

                card = build_skill_card(skill_prefs.get_label(bot_message.user_id or ""))
                self._reply_client._send_interactive_card(
                    json.dumps(card, ensure_ascii=False),
                    message_id=bot_message.message_id,
                )
                return
            if group_scope is None and self._try_compare_card(bot_message):
                return
            # Natural-language questions run the agent (tools + LLM) and can take
            # tens of seconds; acknowledge immediately so the user knows it is working.
            plain_text = (bot_message.content or "").strip()
            binding_required = (group_scope is not None and is_portfolio_question(plain_text)
                                and (bot_message.user_id != group_scope.user_id or not group_scope.account_ids))
            if plain_text and not plain_text.startswith("/") and len(plain_text) <= 500 and not binding_required:
                try:
                    self._reply_client.reply_text(
                        message_id=bot_message.message_id,
                        text="收到，正在分析…" if group_scope else "收到，正在分析（约 20~40 秒）…",
                        at_user=False,
                    )
                except Exception as ack_exc:  # ack is best-effort
                    self._logger.warning("[Feishu Stream] ack reply failed: %s", ack_exc)

            title, image_key = self._build_rich_parts(bot_message) if group_scope is None else (None, None)
            response = self._on_message(bot_message)

            if response and response.text:
                sent = self._reply_client.reply_text(
                    message_id=bot_message.message_id,
                    text=response.text,
                    at_user=response.at_user,
                    user_id=bot_message.user_id if response.at_user else None,
                    title=title,
                    image_key=image_key,
                )
                if group_scope is not None:
                    self._logger.info("[Feishu Stream] Group reply completed: message_id=%s success=%s",
                                      bot_message.message_id, sent)
        except Exception as e:
            self._logger.error(f"[Feishu Stream] Async message processing failed: {e}")
            self._logger.exception(e)

    @staticmethod
    def _truncate_log_content(text: str, max_len: int = 200) -> str:
        """截断日志内容"""
        cleaned = text.replace("\n", " ").strip()
        if len(cleaned) > max_len:
            return f"{cleaned[:max_len]}..."
        return cleaned

    def _log_incoming_message(self, message: BotMessage) -> None:
        """记录收到的消息日志"""
        content = message.raw_content or message.content or ""
        if message.image_key:
            summary = "[trade image omitted]"
        elif is_trade_message(message.content):
            summary = "[trade text omitted]"
        else:
            summary = self._truncate_log_content(content)
        self._logger.info(
            "[Feishu Stream] Incoming message: msg_id=%s user_id=%s "
            "chat_id=%s chat_type=%s content=%s",
            message.message_id,
            message.user_id,
            message.chat_id,
            getattr(message.chat_type, "value", message.chat_type),
            summary,
        )

    def handle_message(self, event: 'P2ImMessageReceiveV1') -> None:
        """
        处理接收到的消息事件

        Args:
            event: 飞书消息接收事件
        """
        try:
            # 解析消息
            bot_message = self._parse_event_message(event)

            if bot_message is None:
                return

            self._log_incoming_message(bot_message)

            self._enqueue_message(bot_message)

        except Exception as e:
            self._logger.error(f"[Feishu Stream] Failed to process message: {e}")
            self._logger.exception(e)

    def _parse_event_message(self, event: 'P2ImMessageReceiveV1') -> Optional[BotMessage]:
        """
        解析飞书事件消息为统一格式

        Args:
            event: P2ImMessageReceiveV1 事件对象
        """
        try:
            event_data = event.event
            if event_data is None:
                return None

            message_data = event_data.message
            sender_data = event_data.sender

            if message_data is None:
                return None

            message_type = message_data.message_type or ""
            if message_type not in ("text", "image"):
                self._logger.debug(f"[Feishu Stream] Ignoring non-text message: {message_type}")
                return None

            content_str = message_data.content or "{}"
            image_key = None
            if message_type == "image":
                if message_data.chat_type != "p2p":
                    return None
                scope = load_scope()
                sender_id = getattr(getattr(sender_data, "sender_id", None), "open_id", None)
                if not scope or sender_id != scope.user_id or not scope.account_ids:
                    return None
                content_json = json.loads(content_str)
                image_key = content_json.get("image_key") if isinstance(content_json, dict) else None
                if not isinstance(image_key, str) or not _TRADE_IMAGE_KEY.fullmatch(image_key):
                    return None
                raw_content = ""
            else:
                try:
                    content_json = json.loads(content_str)
                    raw_content = content_json.get("text", "")
                except json.JSONDecodeError:
                    raw_content = content_str

            # 提取命令（去除 @机器人）
            content = self._extract_command(raw_content, message_data.mentions)
            mentioned = "@" in raw_content or bool(message_data.mentions)

            # 获取发送者信息
            user_id = ""
            if sender_data and sender_data.sender_id:
                user_id = sender_data.sender_id.open_id or sender_data.sender_id.user_id or ""

            # 获取会话类型
            chat_type_str = message_data.chat_type or ""
            if chat_type_str == "group":
                chat_type = ChatType.GROUP
                scope = load_scope()
                if scope and message_data.chat_id == scope.chat_id:
                    mentioned = any(getattr(getattr(m, "id", None), "open_id", None) == scope.bot_id
                                    for m in (message_data.mentions or []))
                    if not mentioned:
                        return None
            elif chat_type_str == "p2p":
                chat_type = ChatType.PRIVATE
            else:
                chat_type = ChatType.UNKNOWN

            # 创建时间
            create_time = message_data.create_time
            try:
                if create_time:
                    timestamp = datetime.fromtimestamp(int(create_time) / 1000)
                else:
                    timestamp = datetime.now()
            except (ValueError, TypeError):
                timestamp = datetime.now()

            # 构建原始数据
            raw_data = {
                "header": {
                    "event_id": event.header.event_id if event.header else "",
                    "event_type": event.header.event_type if event.header else "",
                    "create_time": event.header.create_time if event.header else "",
                    "token": event.header.token if event.header else "",
                    "app_id": event.header.app_id if event.header else "",
                },
                "event": {
                    "message_id": message_data.message_id,
                    "chat_id": message_data.chat_id,
                    "chat_type": message_data.chat_type,
                    "content": None if image_key else message_data.content,
                }
            }

            return BotMessage(
                platform="feishu",
                message_id=message_data.message_id or "",
                user_id=user_id,
                user_name=user_id,  # 飞书不直接返回用户名
                chat_id=message_data.chat_id or "",
                chat_type=chat_type,
                content=content,
                raw_content=raw_content,
                mentioned=mentioned,
                mentions=[m.key or "" for m in (message_data.mentions or [])],
                timestamp=timestamp,
                raw_data=raw_data,
                image_key=image_key,
            )

        except Exception as e:
            self._logger.error(f"[Feishu Stream] Failed to parse message: {e}")
            return None

    def _extract_command(self, text: str, mentions: list) -> str:
        """
        提取命令内容（去除 @机器人）

        飞书的 @用户 格式是：@_user_1, @_user_2 等

        Args:
            text: 原始消息文本
            mentions: @提及列表
        """
        # 方式1: 通过 mentions 列表移除（精确匹配）
        for mention in (mentions or []):
            key = getattr(mention, 'key', '') or ''
            if key:
                text = text.replace(key, '')

        # 方式2: 正则兜底，移除飞书 @用户 格式（@_user_N）
        # 当 mentions 为空或未正确传递时生效
        text = re.sub(r'@_user_\d+[^\S\r\n]*', '', text)

        # Trade entries use one fill per line. Ordinary chat keeps its existing normalization.
        if is_trade_message(text):
            return text.strip()
        return ' '.join(text.split())

    def shutdown(self, wait: bool = False) -> None:
        """Stop accepting new messages and tear down worker threads."""
        self._shutdown = True
        with self._queue_lock:
            self._pending_messages.clear()
            self._active_conversations.clear()
        self._executor.shutdown(wait=wait)


class FeishuStreamClient:
    """
    飞书 Stream 模式客户端

    封装 lark-oapi SDK 的 WebSocket 客户端，提供简单的启动接口。

    使用方式：
        client = FeishuStreamClient()
        client.start()  # 阻塞运行

        # 或者在后台运行
        client.start_background()
    """

    def __init__(
            self,
            app_id: Optional[str] = None,
            app_secret: Optional[str] = None,
            domain: Optional[str] = None
    ):
        """
        Args:
            app_id: 应用 ID（不传则从配置读取）
            app_secret: 应用密钥（不传则从配置读取）
            domain: 飞书 API 区域（feishu/lark）或 SDK API 域名
        """
        if not FEISHU_SDK_AVAILABLE:
            raise ImportError(
                "lark-oapi SDK 未安装。\n"
                "请运行: pip install lark-oapi"
            )

        from src.config import get_config
        config = get_config()

        self._app_id = app_id or getattr(config, 'feishu_app_id', None)
        self._app_secret = app_secret or getattr(config, 'feishu_app_secret', None)
        configured_domain = (
            domain
            if domain is not None
            else getattr(config, 'feishu_domain', 'feishu')
        )
        self._domain = _resolve_feishu_domain(configured_domain)

        if not self._app_id or not self._app_secret:
            raise ValueError(
                "飞书 Stream 模式需要配置 FEISHU_APP_ID 和 FEISHU_APP_SECRET"
            )

        self._ws_client: Optional[ws.Client] = None
        self._reply_client: Optional[FeishuReplyClient] = None
        self._message_handler: Optional[FeishuStreamHandler] = None
        self._background_thread: Optional[threading.Thread] = None
        self._running = False

    def _create_message_handler(self) -> Callable[[BotMessage], BotResponse]:
        """创建消息处理函数"""

        def handle_message(message: BotMessage) -> BotResponse:
            from bot.dispatcher import get_dispatcher
            dispatcher = get_dispatcher()
            return dispatcher.dispatch(message)

        return handle_message

    def _create_event_handler(self) -> 'lark.EventDispatcherHandler':
        """创建事件分发处理器"""
        # 创建回复客户端
        self._reply_client = FeishuReplyClient(
            self._app_id,
            self._app_secret,
            domain=self._domain,
        )

        # 创建消息处理器
        handler = FeishuStreamHandler(
            self._create_message_handler(),
            self._reply_client
        )
        self._message_handler = handler

        # 创建并注册事件处理器
        # 注意：encrypt_key 和 verification_token 在长连接模式下不是必需的
        # 但 SDK 要求传入（可以为空字符串）
        from src.config import get_config
        config = get_config()

        encrypt_key = getattr(config, 'feishu_encrypt_key', '') or ''
        verification_token = getattr(config, 'feishu_verification_token', '') or ''

        event_handler = lark.EventDispatcherHandler.builder(
            encrypt_key=encrypt_key,
            verification_token=verification_token,
            level=lark.LogLevel.WARNING
        ).register_p2_im_message_receive_v1(
            handler.handle_message
        ).register_p2_card_action_trigger(
            handler.handle_card_action
        ).build()

        return event_handler

    def start(self) -> None:
        """
        启动 Stream 客户端（阻塞）

        此方法会阻塞当前线程，直到客户端停止。
        """
        logger.info("[Feishu Stream] Starting...")

        # 创建事件处理器
        event_handler = self._create_event_handler()

        # 创建 WebSocket 客户端
        self._ws_client = ws.Client(
            app_id=self._app_id,
            app_secret=self._app_secret,
            event_handler=event_handler,
            domain=self._domain,
            log_level=lark.LogLevel.WARNING,
            auto_reconnect=True
        )

        self._running = True
        logger.info("[Feishu Stream] Client started, waiting for messages...")

        # 启动（阻塞）
        self._ws_client.start()

    def start_background(self) -> None:
        """
        在后台线程启动 Stream 客户端（非阻塞）

        适用于与其他服务（如 WebUI）同时运行的场景。
        """
        if self._background_thread and self._background_thread.is_alive():
            logger.warning("[Feishu Stream] Client is already running")
            return

        self._running = True
        self._background_thread = threading.Thread(
            target=self._run_in_background,
            daemon=True,
            name="FeishuStreamClient"
        )
        self._background_thread.start()
        logger.info("[Feishu Stream] Background client started")

    def _run_in_background(self) -> None:
        """后台运行（处理异常和重连）"""
        import time

        while self._running:
            try:
                self.start()
            except Exception as e:
                logger.error(f"[Feishu Stream] Runtime exception: {e}")
                if self._running:
                    logger.info("[Feishu Stream] Reconnecting in 5 seconds...")
                    time.sleep(5)

    def stop(self) -> None:
        """停止客户端"""
        self._running = False
        if self._message_handler is not None:
            self._message_handler.shutdown(wait=False)
        logger.info("[Feishu Stream] Client stopped")

    @property
    def is_running(self) -> bool:
        """是否正在运行"""
        return self._running


# 全局客户端实例
_stream_client: Optional[FeishuStreamClient] = None


def get_feishu_stream_client() -> Optional[FeishuStreamClient]:
    """获取全局 Stream 客户端实例"""
    global _stream_client

    if _stream_client is None and FEISHU_SDK_AVAILABLE:
        try:
            _stream_client = FeishuStreamClient()
        except (ImportError, ValueError) as e:
            logger.warning(f"[Feishu Stream] Failed to create client: {e}")
            return None

    return _stream_client


def start_feishu_stream_background() -> bool:
    """
    在后台启动飞书 Stream 客户端

    Returns:
        是否成功启动
    """
    client = get_feishu_stream_client()
    if client:
        client.start_background()
        return True
    return False
