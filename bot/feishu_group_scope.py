"""The locally authorized Feishu group and portfolio account binding."""

import json
import re
from dataclasses import dataclass
from pathlib import Path

from bot.models import BotMessage, ChatType


SCOPE_PATH = Path(__file__).resolve().parents[1] / "data" / "feishu_group_scope.json"
_PORTFOLIO_QUESTION = re.compile(r"(?:我的?|本人)(?:当前|现在|最新|全部)?[\s]*持仓|持仓(?:分析|复盘|诊断)")


@dataclass(frozen=True)
class FeishuGroupScope:
    chat_id: str
    bot_id: str
    user_id: str
    account_ids: tuple[int, ...]


def load_scope(path: Path = SCOPE_PATH) -> FeishuGroupScope | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    ids = data["account_ids"]
    if (not re.fullmatch(r"oc_[A-Za-z0-9]+", data["chat_id"])
            or any(not re.fullmatch(r"ou_[A-Za-z0-9]+", data[key]) for key in ("bot_id", "user_id"))
            or not isinstance(ids, list) or any(type(account) is not int or account <= 0 for account in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("Invalid Feishu group scope")
    return FeishuGroupScope(data["chat_id"], data["bot_id"], data["user_id"], tuple(ids))


def feishu_group_scope(message: BotMessage) -> FeishuGroupScope | None:
    if message.platform != "feishu" or message.chat_type != ChatType.GROUP:
        return None
    scope = load_scope()
    return scope if scope and message.chat_id == scope.chat_id else None


def is_portfolio_question(text: str) -> bool:
    return bool(_PORTFOLIO_QUESTION.search(text))
