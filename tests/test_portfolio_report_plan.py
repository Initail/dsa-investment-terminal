from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.analyzer import AnalysisResult, GeminiAnalyzer
from src.services.history_service import HistoryService
from src.services.portfolio_report import (
    build_portfolio_plan, format_portfolio_prompt, select_portfolio_snapshot,
)
from src.storage import DatabaseManager
from src.enums import ReportType
from src.services.stock_code_utils import portfolio_analysis_symbol, resolve_index_stock_code_for_analysis
from tests.test_pipeline_market_phase_context import _make_pipeline
import pytest


def ledger(**overrides):
    return {
        "symbol": "000530", "market": "cn", "account_id": 8, "account_name": "模拟账户",
        "currency": "CNY", "valuation_currency": "CNY", "quantity": 400, "avg_cost": 13.4,
        "total_cost": 5360, "last_price": 13.199, "market_value_base": 5279.6,
        "unrealized_pnl_base": -80.4, "unrealized_pnl_pct": -1.5, "price_available": True,
        "price_stale": True, "price_source": "history_close", "price_provider": "local",
        "price_date": "2026-11-27", "as_of": "2026-11-28", "captured_at": "2026-11-28T03:40:00+00:00",
        "cost_method": "fifo", **overrides,
    }


def result():
    return AnalysisResult(
        code="000530", name="合成标的", sentiment_score=50, trend_prediction="震荡", operation_advice="观察",
        dashboard={"core_conclusion": {"position_advice": {"no_position": "从空仓开始建仓", "has_position": "结合持仓成本观察支撑。"}},
                   "battle_plan": {"position_strategy": {"entry_plan": "从空仓开始建仓", "risk_control": "跌破支撑时复核持仓。"}}},
    )


def test_explicit_validated_private_snapshot_and_every_model_prompt():
    facts = select_portfolio_snapshot("portfolio", "000530", ledger(token="hidden"))
    assert facts and "token" not in facts
    for source, code, context in [("api", "000530", ledger()), ("portfolio", "000001", ledger()),
            ("portfolio", "000530", ledger(quantity=0)), ("portfolio", "000530", ledger(market="hk"))]:
        assert select_portfolio_snapshot(source, code, context) is None
    prompt = format_portfolio_prompt(facts)
    for value in ("400", "13.4", "-80.4", "CNY", "2026-11-27", "has_position", "risk_control"):
        assert value in prompt
    assert "模拟账户" not in prompt


def test_immutable_report_history_and_markdown_use_the_same_snapshot():
    facts = ledger()
    report = result()
    report.portfolio_plan = build_portfolio_plan(facts, report.dashboard)
    raw = DatabaseManager._build_raw_result(report)
    facts["quantity"] = 999
    assert raw["portfolio_plan"]["snapshot"]["quantity"] == 400
    repo = HistoryService(MagicMock())
    record = SimpleNamespace(code=report.code, name=report.name, sentiment_score=50, trend_prediction="", operation_advice="",
        analysis_summary="", news_content=None, context_snapshot=None, created_at=datetime(2026, 11, 28), report_type="detailed")
    restored = repo._rebuild_analysis_result(raw, record)
    md = repo._generate_single_stock_markdown(restored, record)
    battle = md.split("作战计划", 1)[1]
    for value in ("400", "13.4", "-80.40", "-1.50%", "CNY", "模拟账户", "2026-11-27", "跌破支撑时复核持仓", "结合持仓成本", "滞后"):
        assert value in battle
    assert "从空仓开始建仓" not in md
    assert "portfolio_plan" not in result().to_dict()
    assert "持仓快照" not in repo._generate_single_stock_markdown(result(), record)


def test_sqlite_history_reads_archived_plan_and_never_resolves_a_current_position(tmp_path, monkeypatch):
    monkeypatch.setattr(DatabaseManager, "_instance", None)
    db = DatabaseManager(f"sqlite:///{(tmp_path / 'archive.db').as_posix()}")
    try:
        private = result()
        private.code = "SZ000530"
        private.portfolio_plan = build_portfolio_plan(select_portfolio_snapshot("portfolio", private.code, ledger()), private.dashboard)
        held_id = db.save_analysis_history(private, "held", "full", None, save_snapshot=False)
        ordinary_id = db.save_analysis_history(result(), "ordinary", "full", None, save_snapshot=False)
        assert held_id > 0 and ordinary_id != held_id
        private.portfolio_plan["snapshot"]["quantity"] = 999
        service = HistoryService(db)
        with patch("src.services.portfolio_service.PortfolioService.get_portfolio_snapshot", side_effect=AssertionError("historical replay attempted")):
            detail = service.get_history_detail_by_id(held_id)
            assert detail["raw_result"]["portfolio_plan"]["snapshot"]["quantity"] == 400
            assert "生成时持仓快照" in service.get_markdown_report(str(held_id))
            assert "portfolio_plan" not in service.get_history_detail_by_id(ordinary_id)["raw_result"]
            assert "生成时持仓快照" not in service.get_markdown_report(str(ordinary_id))
    finally:
        DatabaseManager.reset_instance()


def test_missing_quote_drops_zero_placeholders_in_both_archived_data_and_prompt():
    facts = select_portfolio_snapshot("portfolio", "000530", ledger(price_available=False, last_price=0, market_value_base=0, unrealized_pnl_base=0))
    assert facts["unrealized_pnl_base"] is None and facts["unrealized_pnl_pct"] is None and facts["last_price"] is None
    assert '"price_available": false' in format_portfolio_prompt(facts)


def test_classic_pipeline_selects_exchange_and_archives_without_diagnostic_snapshot():
    pipeline = _make_pipeline(save_context_snapshot=False)
    pipeline.portfolio_context = ledger(trading_preferences={"account_id":8, "focus":"复核趋势标志"})
    pipeline.query_source = "portfolio"
    symbol = portfolio_analysis_symbol("000530", "cn")
    assert resolve_index_stock_code_for_analysis(symbol) == symbol == "SZ000530"
    pipeline.analyzer.analyze.return_value = result()
    pipeline.analyze_stock(symbol, ReportType.FULL, "mock-task")
    context = pipeline.analyzer.analyze.call_args.args[0]
    assert context["code"] == symbol
    analyzer = GeminiAnalyzer.__new__(GeminiAnalyzer)
    prompt = analyzer._format_prompt(context, "合成标的")
    assert '"quantity": 400.0' in prompt and '"unrealized_pnl_base": -80.4' in prompt
    assert "复核趋势标志" in prompt
    saved = pipeline.db.save_analysis_history.call_args.kwargs
    assert saved["result"].code == symbol and saved["result"].portfolio_plan["snapshot"]["symbol"] == symbol
    assert "portfolio_report_prompt" not in str(saved["context_snapshot"])
    assert "模拟账户" not in str(saved["context_snapshot"])
    assert "复核趋势标志" not in str(saved["context_snapshot"])
    assert saved["save_snapshot"] is False


def test_agent_executors_deliver_scoped_snapshot_and_archive_holder_branch():
    from src.agent.tools.registry import ToolDefinition, ToolRegistry
    from src.agent.executor import AgentExecutor, AgentResult
    from src.agent.orchestrator import AgentOrchestrator
    from src.agent.agents.decision_agent import DecisionAgent

    pipeline = _make_pipeline(agent_mode=True)
    pipeline.query_source = "portfolio"
    pipeline._ensure_agent_history = MagicMock()
    executor = MagicMock()
    registry = ToolRegistry()
    registry.register(ToolDefinition("get_portfolio_snapshot", "snapshot", [], handler=lambda account_id=None: account_id))
    executor.tool_registry = registry
    executor.run.return_value = AgentResult(success=True, content="{}", dashboard=result().to_dict(), provider="offline")
    with patch("src.agent.factory.build_agent_executor", return_value=executor):
        analysis = pipeline._analyze_with_agent(code="SZ000530", report_type=ReportType.FULL, query_id="mock-agent",
            stock_name="合成标的", realtime_quote=None, chip_data=None, fundamental_context={}, trend_result=None,
            portfolio_context=ledger(trading_preferences={"account_id":8, "focus":"观察趋势标志"}))
    context = executor.run.call_args.kwargs["context"]
    assert executor.tool_registry.execute("get_portfolio_snapshot", account_id=99) == 8
    assert executor.tool_registry.execute("get_portfolio_snapshot") == 8
    assert registry.execute("get_portfolio_snapshot", account_id=99) == 99
    single = AgentExecutor.__new__(AgentExecutor)._build_user_message("分析", context)
    decision = DecisionAgent.__new__(DecisionAgent)
    agent_ctx = AgentOrchestrator.__new__(AgentOrchestrator)._build_context("分析", context)
    multi = decision.build_user_message(agent_ctx)
    for prompt in (single, multi):
        assert '"avg_cost": 13.4' in prompt and '"unrealized_pnl_pct": -1.5' in prompt
        assert "观察趋势标志" in prompt
    assert analysis.portfolio_plan["snapshot"]["quantity"] == 400
    assert pipeline.db.save_analysis_history.call_args.kwargs["result"] is analysis


def test_history_does_not_attach_another_symbols_archive():
    from src.services.portfolio_report import archived_portfolio_plan
    plan = build_portfolio_plan(ledger(), result().dashboard)
    assert archived_portfolio_plan(plan, "SZ000001") is None
    assert archived_portfolio_plan(plan, "SH000530") is None


def test_same_stock_freezes_only_matching_account_preferences_for_prompt_and_archived_plan():
    from src.services.portfolio_report import archived_portfolio_plan, portfolio_markdown
    preferences = dict(account_id=8, account_name="模拟账户", focus="趋势样本", approach="等待收盘确认",
                       single_position_limit_pct=12.5, stop_loss_pct=None)
    holding = ledger(trading_preferences=preferences)
    frozen = select_portfolio_snapshot("portfolio", "SZ000530", holding)
    other = select_portfolio_snapshot("portfolio", "SZ000530", {**holding, "account_id": 9})
    preferences["focus"] = "之后修改"
    prompt = format_portfolio_prompt(frozen)
    assert "趋势样本" in prompt and "等待收盘确认" in prompt and "12.5%" in prompt
    assert "趋势样本" not in format_portfolio_prompt(other)
    assert "之后修改" not in prompt
    archived = archived_portfolio_plan(build_portfolio_plan(frozen, result().dashboard), "SZ000530")
    markdown = "\n".join(portfolio_markdown(archived, "zh"))
    assert "趋势样本" in markdown and "12.5%" in markdown and "等待收盘确认" in markdown
    assert "之后修改" not in markdown


def test_raw_frozen_preferences_stay_out_of_notification_payload_and_diagnostics():
    from src.analysis_context_pack_overview import sanitize_context_snapshot_for_api
    from src.core.pipeline import _share_image_payload
    position = ledger(trading_preferences={"account_id":8,"focus":"只存账户原档"})
    report = result()
    report.portfolio_plan = build_portfolio_plan(position, report.dashboard)
    assert "只存账户原档" in str(report.portfolio_plan)
    assert "只存账户原档" not in str(_share_image_payload(report))
    assert "只存账户原档" in str(report.portfolio_plan)
    context = {"portfolio_report_prompt":"只存账户原档", "enhanced_context":{"portfolio_report_prompt":"只存账户原档"}}
    assert "只存账户原档" not in str(sanitize_context_snapshot_for_api(context))


def test_holder_plan_does_not_present_mislabeled_flat_advice_or_invent_a_strategy():
    dashboard = {"core_conclusion": {"position_advice": {"has_position": "空仓者等待入场", "no_position": "买入"}}}
    plan = build_portfolio_plan(ledger(), dashboard)
    assert plan["holder_advice"] is None and plan["risk_control"] is None


@pytest.mark.parametrize(("phase", "price_date", "available", "trusted", "calls"), [
    ("non_trading", "2026-11-27", True, True, 1),
    ("postmarket", "2026-11-27", True, True, 1),
    ("intraday", "2026-11-27", True, True, 2),
    ("non_trading", "2026-11-26", True, True, 2),
    ("non_trading", "2026-11-27", False, True, 2),
    ("unknown", "2026-11-27", True, False, 2),
])
def test_position_endpoint_uses_verified_local_close_only_while_closed(phase, price_date, available, trusted, calls):
    from api.v1.endpoints.portfolio import _resolve_position_analysis_context
    from src.core.trading_calendar import MarketPhase
    service = MagicMock()
    pos = ledger(price_available=available, price_date=price_date)
    service.get_portfolio_snapshot.return_value = {"cost_method": "avg", "accounts": [
        {"account_id": 8, "account_name": "Example", "as_of": "2026-11-28", "base_currency": "CNY", "positions": [pos]},
    ]}
    phase_info = SimpleNamespace(phase=MarketPhase(phase), session_date=date(2026, 11, 28),
                                 market_local_time=datetime(2026, 11, 28, 10))
    with patch("api.v1.endpoints.portfolio.build_market_phase_context", return_value=phase_info), \
         patch("api.v1.endpoints.portfolio.resolve_historical_daily_bar_date", return_value=date(2026, 11, 27) if trusted else None):
        context = _resolve_position_analysis_context(service, symbol="000530", account_id=8, cost_method="avg", market="cn")
    assert context["symbol"] == "SZ000530" and context["cost_method"] == "avg"
    assert service.get_portfolio_snapshot.call_count == calls
    assert service.get_portfolio_snapshot.call_args_list[0].kwargs["read_only"] is True
