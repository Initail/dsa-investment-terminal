from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from src.enums import ReportType
from src.services import daily_portfolio_preferences as daily


RUN = datetime(2026, 11, 27, 10, 30, tzinfo=timezone.utc)
DAY = date(2026, 11, 27)


def profile(account, name, **kwargs):
    return {"account_id": account, "account_name": name, **kwargs}


def position(symbol, value=500, pnl=-8, **kwargs):
    return dict({"symbol": symbol, "market": "cn", "currency": "CNY", "quantity": 10,
                 "avg_cost": 55, "price_available": True, "last_price": 50,
                 "price_source": "history_close", "price_date": DAY.isoformat(),
                 "market_value_base": value, "unrealized_pnl_pct": pnl}, **kwargs)


def account(account_id, positions, **kwargs):
    return dict({"account_id": account_id, "market": "cn", "base_currency": "CNY",
                 "as_of": DAY.isoformat(), "total_equity": 1000, "fx_stale": False,
                 "positions": positions}, **kwargs)


def render(profiles, accounts, language="zh", when=RUN):
    def replay(*, account_id, as_of, include_realtime, read_only, cost_method):
        assert include_realtime is False and read_only is True and cost_method == "fifo"
        assert as_of == date.fromisoformat(accounts[account_id]["as_of"])
        return {"accounts": [accounts[account_id]]}

    with patch.object(daily, "get_trading_preferences", return_value=profiles), \
         patch.object(daily, "PortfolioService") as factory:
        service = factory.return_value
        service.repo.get_account.return_value = SimpleNamespace(market="cn")
        service.get_portfolio_snapshot.side_effect = replay
        return daily.append_daily_portfolio_review("公共日报", when, language)


def test_thresholds_and_focus_are_only_applied_to_the_owning_account():
    result = render(
        [profile(1, "甲", focus="波动", single_position_limit_pct=40, stop_loss_pct=6),
         profile(2, "乙", approach="现金流", single_position_limit_pct=80, stop_loss_pct=12)],
        {1: account(1, [position("000530")]), 2: account(2, [position("000530")])},
    )
    first, second = result.split("### 甲")[1].split("### 乙")
    assert "波动" in first and "现金流" not in first
    assert "现金流" in second and "波动" not in second
    assert "50.00%" in first and "-8.00%" in first and "2026-11-27" in first
    assert "超过仓位上限" in first and "触及止损阈值" in first
    assert "超过仓位上限" not in second and "触及止损阈值" not in second
    assert "2 个账户" in result and "2/2" in result
    assert "| 甲 · #1 | 波动 | 1/1 | 1/1 | 1/1 |" in result
    assert "| 乙 · #2 | — | 1/1 | 0/1 | 0/1 |" in result


def test_unknowns_and_other_accounts_are_never_treated_as_zero_or_as_matching():
    result = render(
        [profile(1, "旧价", stop_loss_pct=5, single_position_limit_pct=10),
         profile(2, "失败", focus="有待核对"), profile(3, "空仓", focus="现金")],
        {1: account(1, [position("持仓甲", price_date="2026-11-26"),
                        position("持仓乙", pnl=-4)]),
         2: account(55, [position("其他人的标的")]), 3: account(3, [])},
    )
    assert "2026-11-26" in result and "持仓乙" in result and "-4.00%" in result
    assert "50.00%" not in result and "触及止损阈值 5%" not in result
    assert "其他人的标的" not in result and "账本暂不可用" in result and "无持仓" in result
    assert "1/2" in result


def test_weekend_uses_latest_completed_session_and_suppresses_stale_fx():
    saturday = datetime(2026, 11, 28, 11, tzinfo=timezone.utc)
    result = render([profile(1, "a", single_position_limit_pct=40, stop_loss_pct=3)],
                    {1: account(1, [position("XYZ", price_stale=True)],
                                as_of="2026-11-28", fx_stale=True)}, "en", saturday)
    assert "2026-11-27" in result and "2026-11-28" in result and "50 CNY" in result
    assert "50.00%" not in result and "-8.00%" not in result


def test_average_cost_is_native_and_stale_prices_never_generate_ledger_pnl():
    result = render([profile(1, "跨币种", focus="成本")], {1: account(1, [
        position("A", currency="HKD", avg_cost=13.4, unrealized_pnl_base=-80.4, valuation_currency="CNY"),
        position("B", currency="HKD", avg_cost=7.0425, price_available=False, price_source="missing",
                 price_date=None, unrealized_pnl_base=0, valuation_currency="CNY"),
    ])})
    assert "持仓均价 13.4 HKD" in result and "浮动盈亏金额 -80.40 CNY" in result
    assert "持仓均价 7.0425 HKD" in result and "+0.00 CNY" not in result


def test_no_profiles_skips_the_ledger_and_preserves_public_text():
    with patch.object(daily, "get_trading_preferences", return_value=[]), \
         patch.object(daily, "PortfolioService") as factory:
        assert daily.append_daily_portfolio_review("plain\n", RUN) == "plain\n"
        factory.assert_not_called()


def test_unknown_market_date_is_not_verified_and_preferences_are_plain_markdown_text():
    result = render([profile(1, "one | two", focus="\n## heading ![logo](https://example.com/img)",
                             single_position_limit_pct=10, stop_loss_pct=5)],
                    {1: account(1, [position("000530", market="unknown")])})
    assert "\n## heading" not in result and "![logo](" not in result
    assert "one \\| two" in result and "0/1" in result
    assert "-8.00%" not in result and "50.00%" not in result


@pytest.mark.parametrize("mode", list(ReportType))
def test_actual_local_batch_save_is_personalized_but_outgoing_generator_is_public(mode):
    from src.core.pipeline import StockAnalysisPipeline

    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.daily_portfolio_review_time = RUN
    pipeline.notifier = Mock()
    pipeline.notifier.generate_aggregate_report.return_value = "public"
    pipeline.notifier.save_report_to_file.return_value = "fake.md"
    results = [SimpleNamespace(report_language="zh")]
    with patch.object(daily, "append_daily_portfolio_review", return_value="private") as enrich:
        assert pipeline._save_local_report(results, mode) == "fake.md"
        enrich.assert_called_once_with("public", RUN, "zh")
        pipeline.notifier.save_report_to_file.assert_called_once_with("private")
        assert pipeline._generate_aggregate_report(results, mode) == "public"
        pipeline.notifier.send.assert_not_called()


def test_feishu_attachment_cannot_overwrite_or_read_the_private_daily_archive(tmp_path):
    from src.notification import NotificationChannel, NotificationService

    archive = tmp_path / "report_20261127.md"
    archive.write_text("private archive", encoding="utf-8")
    sender = Mock(_feishu_send_as_file=True)
    sender._should_use_image_for_channel.return_value = False

    def save(content, *, filename):
        path = tmp_path / filename
        path.write_text(content, encoding="utf-8")
        return path

    sender.save_report_to_file.side_effect = save
    with patch("src.notification.datetime") as clock:
        clock.now.return_value = RUN
        NotificationService._send_to_static_channel(
            sender, NotificationChannel.FEISHU, "public attachment", route_type="report",
            image_bytes=None, email_stock_codes=None, email_send_to_all=False,
        )
    attached_path = sender.send_feishu_file.call_args.args[0]
    assert attached_path.name == "dashboard_20261127.md"
    assert attached_path.read_text(encoding="utf-8") == "public attachment"
    assert archive.read_text(encoding="utf-8") == "private archive"


def test_failure_to_add_the_private_section_preserves_the_base_archive():
    from src.core.pipeline import StockAnalysisPipeline

    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.daily_portfolio_review_time = RUN
    pipeline.notifier = Mock()
    pipeline.notifier.generate_aggregate_report.return_value = "public"
    pipeline.notifier.save_report_to_file.return_value = "saved.md"
    with patch.object(daily, "append_daily_portfolio_review", side_effect=ValueError):
        assert pipeline._save_local_report([SimpleNamespace()], ReportType.SIMPLE) == "saved.md"
    pipeline.notifier.save_report_to_file.assert_called_once_with("public")


def test_daily_convenience_function_writes_enriched_text_and_only_dispatches_general_text_to_mock():
    from src.notification import send_daily_report

    sender = Mock()
    sender.generate_daily_report.return_value = "public daily"
    sender._get_report_language.return_value = "en"
    with patch("src.notification.get_notification_service", return_value=sender), \
         patch.object(daily, "append_daily_portfolio_review", return_value="personalized daily") as enrich:
        send_daily_report([])
    assert enrich.call_args.args[0] == "public daily" and enrich.call_args.args[2] == "en"
    sender.save_report_to_file.assert_called_once_with("personalized daily")
    sender.send.assert_called_once_with("public daily")


def test_scheduled_report_replays_real_sqlite_ledger_without_valuation_writes_or_notifications(tmp_path, monkeypatch):
    import main
    from src.config import Config
    from src.core.pipeline import StockAnalysisPipeline
    from src.services.trading_preferences import TradingPreferenceValues, save_account_trading_preferences
    from src.storage import DatabaseManager, PortfolioDailySnapshot, StockDaily

    envfile = tmp_path / ".env"
    envfile.touch()
    monkeypatch.setenv("ENV_FILE", str(envfile))
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "daily.db"))
    Config.reset_instance()
    DatabaseManager.reset_instance()
    try:
        ledger = daily.PortfolioService()
        db = ledger.repo.db
        account_id = ledger.create_account(name="模拟账本", broker=None, market="cn", base_currency="CNY")["id"]
        ledger.record_cash_ledger(account_id=account_id, event_date=DAY, direction="in", amount=1000)
        ledger.record_trade(account_id=account_id, symbol="000530", trade_date=DAY, side="buy", price=55, quantity=10)
        save_account_trading_preferences(account_id, TradingPreferenceValues(
            focus="控制集中度", single_position_limit_pct=40, stop_loss_pct=6,
        ))
        with db.get_session() as session:
            session.add(StockDaily(code="SZ000530", date=DAY, close=50))
            session.commit()

        result = SimpleNamespace(code="000530", name="模拟标的", report_language="zh", success=True,
                                 sentiment_score=50, operation_advice="持有", trend_prediction="平", get_emoji=lambda: "")
        pipe = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
        pipe.notifier = Mock()
        pipe.notifier.generate_aggregate_report.return_value = "公共日报"
        saved = tmp_path / "report_20261127.md"

        def archive(content):
            saved.write_text(content, encoding="utf-8")
            return str(saved)

        def run(**kwargs):
            assert kwargs["send_notification"] is False
            assert pipe.daily_portfolio_review_time == RUN
            pipe._save_local_report([result], ReportType.BRIEF)
            return [result]

        pipe.run = run
        pipe.notifier.save_report_to_file.side_effect = archive
        args = SimpleNamespace(schedule=True, portfolio=None, single_notify=False, no_context_snapshot=True,
                               no_market_review=True, workers=1, dry_run=False, no_notify=True)
        config = SimpleNamespace(stock_list=["000530"], single_stock_notify=False, merge_email_notification=False,
                                 market_review_enabled=False, market_review_region="cn", analysis_delay=0)
        with patch("src.core.pipeline.StockAnalysisPipeline", return_value=pipe), \
             patch.object(main, "_refresh_stock_index_cache_for_analysis"), \
             patch.object(main, "_compute_trading_day_filter", return_value=(["000530"], "cn", False)), \
             patch.object(main, "_run_auto_backtest"), patch.object(main, "record_analysis_run_marker"), \
             patch("src.feishu_doc.FeishuDocManager") as doc, patch.object(main, "datetime") as clock:
            doc.return_value.is_configured.return_value = False
            clock.now.return_value = RUN
            assert main.run_scheduled_analysis(config, args, ["000530"]) is True
            doc.return_value.create_daily_doc.assert_not_called()
        markdown = saved.read_text(encoding="utf-8")
        assert all(v in markdown for v in ("公共日报", "控制集中度", "000530", "52.63%", "-9.09%", "55 CNY", "-50.00 CNY",
                                             "触及止损阈值 6%", "超过仓位上限 40%", DAY.isoformat()))
        with db.get_session() as session:
            assert session.query(PortfolioDailySnapshot).count() == 0
        pipe.notifier.send.assert_not_called()
    finally:
        DatabaseManager.reset_instance()
        Config.reset_instance()
