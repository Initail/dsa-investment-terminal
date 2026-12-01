"""Run group analysis with a frozen view of explicitly bound accounts."""

import re
from dataclasses import replace
from datetime import datetime
from unicodedata import normalize


class GroupAnalysisBlocked(ValueError):
    pass


def _check_reported_sales(question, symbols):
    if not re.search(r"抛了|卖光|卖完|清仓了", question):
        return
    from src.agent.chat_object_decision import object_mentions
    from src.services.agent_chat_session_service import _stock_lookup

    registry, lookup = _stock_lookup()
    mentioned = {m.identity.stock_code for m in object_mentions(normalize("NFKC", question), registry, lookup)
                 if m.identity is not None}
    if mentioned & symbols:
        raise GroupAnalysisBlocked("原消息称已卖出的标的在授权账户账本中仍显示持仓，需先核对当日成交。")


def load_evidence(question, account_ids):
    from data_provider.base import DataFetcherManager
    from src.services.portfolio_service import PortfolioService

    service = PortfolioService()
    accounts = []
    for account_id in account_ids:
        snapshot = service.get_portfolio_snapshot(account_id=account_id, read_only=True)
        account, = snapshot["accounts"]
        if account["account_id"] != account_id:
            raise GroupAnalysisBlocked("持仓账户与授权不一致。")
        positions = [{key: row[key] for key in ("symbol", "market", "quantity", "avg_cost", "currency")}
                     for row in account["positions"] if row["quantity"] > 0]
        accounts.append({"account_id": account_id, "positions": positions})
    symbols = {row["symbol"] for account in accounts for row in account["positions"]}
    _check_reported_sales(question, symbols)

    manager = DataFetcherManager()
    prices = {}
    for code in sorted(symbols):
        quote = manager.get_realtime_quote(code)
        if quote is None or quote.is_stale is not False or not quote.provider_timestamp or not quote.price:
            raise GroupAnalysisBlocked(f"{code} 缺少可核对的最新行情时间戳。")
        stamp = datetime.fromisoformat(quote.provider_timestamp)
        if stamp.tzinfo is None or stamp > datetime.now(stamp.tzinfo):
            raise GroupAnalysisBlocked(f"{code} 的行情时间无法核对。")
        prices[code] = {"price": quote.price, "time": stamp.isoformat(),
                        "source": getattr(quote.source, "value", str(quote.source))}
    return {"accounts": accounts, "quotes": prices}


def run_scoped_chat(config, question, session_id, skills, account_ids):
    from src.agent.factory import build_agent_executor, get_tool_registry
    from src.agent.tools.registry import ToolRegistry

    original = get_tool_registry(config)
    scoped = ToolRegistry(category_timeout_map=original.category_timeout_map)
    evidence = load_evidence(question, account_ids) if account_ids else None
    accessed = False

    def scoped_snapshot(**_arguments):
        nonlocal accessed
        accessed = True
        return {"status": "ok", "snapshot": evidence}

    for tool in original.list_tools():
        if tool.name == "get_portfolio_snapshot":
            if evidence is not None:
                scoped.register(replace(tool, handler=scoped_snapshot,
                                        description="Return the verified accounts and timestamped quotes for this group request."))
        elif evidence is None:
            scoped.register(tool)
    executor = build_agent_executor(config, skills=skills, tool_registry=scoped)
    result = executor.chat(message=question, session_id=session_id)
    if evidence is not None and result.success:
        if not accessed:
            raise GroupAnalysisBlocked("分析没有使用已核实的账户与行情证据。")
        proof = [f"{code} {row['time']}（{row['source']}）" for code, row in evidence["quotes"].items()]
        if proof:
            result.content += "\n\n行情来源与成交时间\n" + "\n".join(proof)
    return result
