# -*- coding: utf-8 -*-
"""
Chat command for free-form conversation with the Agent.
"""

import logging
from typing import List, Optional

from bot.commands.base import BotCommand
from bot.feishu_group_scope import feishu_group_scope, is_portfolio_question
from bot.models import BotMessage, BotResponse, ChatType
from src.config import get_config

logger = logging.getLogger(__name__)


def _scoped_chat_session_id(message: BotMessage) -> str:
    """Return the chat session id for the current conversation scope."""
    base_session_id = f"{message.platform}_{message.user_id}"
    if message.chat_type == ChatType.GROUP and message.chat_id:
        return f"{base_session_id}:{message.chat_id}:chat"
    return f"{base_session_id}:chat"


def _resolve_chat_session_id(message: BotMessage) -> str:
    """Prefer the legacy private-chat session id when prior history already exists."""
    legacy_session_id = f"{message.platform}_{message.user_id}"
    session_id = _scoped_chat_session_id(message)

    # Group chats must stay room-scoped so parallel threads in different groups
    # do not share one persisted conversation history.
    if message.chat_type == ChatType.GROUP and message.chat_id:
        return session_id

    try:
        from src.storage import get_db

        db = get_db()
        legacy_exists = db.conversation_session_exists(legacy_session_id)
        current_exists = db.conversation_session_exists(session_id)
        if legacy_exists and not current_exists:
            return legacy_session_id
    except Exception as exc:
        logger.debug("Chat session compatibility check failed: %s", exc)

    return session_id

class ChatCommand(BotCommand):
    """
    Chat command handler.
    
    Usage: /chat <message>
    Example: /chat 帮我分析一下茅台最近的走势
    """
    
    @property
    def name(self) -> str:
        return "chat"
        
    @property
    def description(self) -> str:
        return "与 AI 助手进行自由对话 (需开启 Agent 模式)"
        
    @property
    def usage(self) -> str:
        return "/chat <问题>"
        
    @property
    def aliases(self) -> list[str]:
        return ["c", "问"]

    def validate_args(self, args: List[str]) -> Optional[str]:
        """Require at least one argument (the question)."""
        if not args:
            return "请提供要询问的问题。"
        return None

    def execute(self, message: BotMessage, args: list[str]) -> BotResponse:
        """Execute the chat command."""
        config = get_config()

        if not config.agent_mode:
            return BotResponse.text_response(
                "⚠️ Agent 模式未开启，无法使用对话功能。\n请在配置中设置 `AGENT_MODE=true`。"
            )
            
        if not args:
            return BotResponse.text_response(
                "⚠️ 请提供要询问的问题。\n用法: `/chat <问题>`\n示例: `/chat 帮我分析一下茅台最近的走势`"
            )
            
        user_message = " ".join(args)
        group_scope = feishu_group_scope(message)
        portfolio_request = group_scope is not None and is_portfolio_question(user_message)
        if portfolio_request and (message.user_id != group_scope.user_id or not group_scope.account_ids):
            return BotResponse.text_response("⚠️ 持仓分析暂停：本群尚未确认这位发送者可使用的账户。")
        session_id = _resolve_chat_session_id(message)
        if group_scope is not None:
            if portfolio_request:
                scope_key = ",".join(str(account) for account in group_scope.account_ids)
                session_id += f":portfolio:{scope_key}"
            else:
                session_id += ":public"
        
        try:
            from src.agent.factory import build_agent_executor
            from bot import skill_prefs

            # Skills are a build-time input of the executor in this codebase:
            # build_agent_executor(config, skills=[...]) resolves the prompt pack.
            selected_skills = skill_prefs.get_selection(message.user_id or "")
            if group_scope is None:
                executor = build_agent_executor(config, skills=selected_skills or None)
                result = executor.chat(message=user_message, session_id=session_id)
            else:
                from bot.feishu_group_analysis import GroupAnalysisBlocked, run_scoped_chat

                try:
                    result = run_scoped_chat(config, user_message, session_id, selected_skills or None,
                                             group_scope.account_ids if portfolio_request else ())
                except GroupAnalysisBlocked as exc:
                    return BotResponse.text_response(f"⚠️ 持仓分析暂停：{exc}")
            
            if result.success:
                return BotResponse.text_response(result.content)
            else:
                if group_scope is not None:
                    return BotResponse.text_response("⚠️ 对话失败，请查看本机日志。")
                return BotResponse.text_response(f"⚠️ 对话失败: {result.error}")
                
        except Exception as e:
            logger.error(f"Chat command failed: {e}")
            logger.exception("Chat error details:")
            if group_scope is not None:
                return BotResponse.text_response("⚠️ 对话执行出错，请查看本机日志。")
            return BotResponse.text_response(f"⚠️ 对话执行出错: {str(e)}")
