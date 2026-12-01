"""Date and population contracts for A-share closing breadth."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from data_provider.base import DataFetcherManager


def _page(stamp="2026-11-27 15:00:00", falling="21", flat="0", limit_down="0"):
    return f"""
      <div class="market-activity-meta"><span class="market-activity-time">{stamp}</span></div>
      <table>
        <tr><td>上涨</td><td>1,300</td><td>下跌</td><td>{falling}</td><td>平盘</td><td>{flat}</td></tr>
        <tr><td>涨停</td><td>103</td><td>跌停</td><td>{limit_down}</td><td>停牌</td><td>6</td></tr>
        <tr><td>真实涨停</td><td>94</td><td>真实跌停</td><td>0</td></tr>
        <tr><td>st st*涨停</td><td>9</td><td>st st*跌停</td><td>0</td></tr>
      </table>""".encode("utf-8")


def _manager():
    legacy = Mock(name="undated_market_snapshot")
    legacy.name, legacy.priority = "EfinanceFetcher", 0
    return DataFetcherManager(fetchers=[legacy]), legacy


def test_dated_market_review_reads_raw_closing_counts_and_source(monkeypatch):
    manager, legacy = _manager()
    request = Mock(return_value=SimpleNamespace(content=_page(), raise_for_status=lambda: None))
    monkeypatch.setattr("requests.get", request)
    result = manager.get_market_stats(purpose="market_review:cn", trade_date="2026-11-27", include_provider=True)
    assert [result[k] for k in ("up_count", "down_count", "flat_count", "limit_up_count", "limit_down_count")] == [1300, 21, 0, 103, 0]
    assert result["trade_date"] == "2026-11-27"
    assert result["provider_timestamp"] == "2026-11-27T15:00:00+08:00"
    assert all(result["field_sources"][k] == result["source"] for k in ("up_count", "limit_down_count"))
    assert "沪深" in result["scope"]
    assert result.get("total_amount") is None
    assert request.call_args.kwargs["timeout"]
    legacy.get_market_stats.assert_not_called()


@pytest.mark.parametrize("stamp", ["2026-11-26 15:00:00", "2026-11-27 14:59:59", ""])
def test_dated_request_does_not_take_other_sessions_or_unverified_snapshots(monkeypatch, stamp):
    manager, legacy = _manager()
    monkeypatch.setattr("requests.get", lambda *a, **k: SimpleNamespace(content=_page(stamp), raise_for_status=lambda: None))
    assert not manager.get_market_stats(purpose="market_review:cn", trade_date=date(2026, 11, 27))
    legacy.get_market_stats.assert_not_called()


def test_missing_counts_do_not_become_zero_or_use_other_columns(monkeypatch):
    manager, _ = _manager()
    monkeypatch.setattr("requests.get", lambda *a, **k: SimpleNamespace(
        content=_page(falling="-", flat="0", limit_down="—"), raise_for_status=lambda: None,
    ))
    result = manager.get_market_stats(trade_date="2026-11-27")
    assert result["up_count"] == 1300 and result["flat_count"] == 0
    assert result.get("down_count") is None and result.get("limit_down_count") is None
    assert "down_count" not in result["field_sources"]


def test_network_failure_preserves_missing_dated_result(monkeypatch):
    import requests
    manager, legacy = _manager()
    monkeypatch.setattr(requests, "get", Mock(side_effect=requests.Timeout()))
    assert manager.get_market_stats(trade_date="2026-11-27") == {}
    legacy.get_market_stats.assert_not_called()
