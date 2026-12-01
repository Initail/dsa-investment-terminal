# -*- coding: utf-8 -*-
"""Tests for Tencent direct daily K-line fetcher."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
from requests import Response

from data_provider import tencent_fetcher
from data_provider.akshare_fetcher import AkshareFetcher
from data_provider.base import DataFetcherManager
from data_provider.realtime_types import RealtimeSource, UnifiedRealtimeQuote
from data_provider.tencent_fetcher import (
    TencentFetcher,
    _is_star_market,
    _lots_to_shares,
    _to_tencent_symbol,
)


def _realtime_payload(symbol="sh600000", stamp="20261127103000", overrides=None):
    fields = [""] * 50
    fields[2] = symbol[2:]
    fields[3] = "10"
    fields[30] = stamp
    for index, value in (overrides or {}).items():
        fields[index] = value
    return f'v_{symbol}="{"~".join(fields)}";'


class TestTencentRealtimeFreshness(unittest.TestCase):
    def setUp(self):
        for cache_name in ("_QUOTE_CACHE", "_RECENT_SYMBOLS"):
            cache_patch = patch.object(tencent_fetcher, cache_name, OrderedDict())
            cache_patch.start()
            self.addCleanup(cache_patch.stop)
        delay = patch.object(AkshareFetcher, "_enforce_rate_limit")
        delay.start()
        self.addCleanup(delay.stop)

    def test_expired_cache_is_not_served_after_timeout_or_missing_symbol(self):
        fetcher = TencentFetcher()
        for response in (TimeoutError(), _realtime_payload("sh600001")):
            with self.subTest(response=type(response).__name__):
                with patch.object(tencent_fetcher, "_fetch_quote_text", return_value=_realtime_payload()):
                    self.assertEqual(fetcher.get_realtime_quote("600000").price, 10)
                _, cached = tencent_fetcher._QUOTE_CACHE["sh600000"]
                tencent_fetcher._QUOTE_CACHE["sh600000"] = (0, cached)
                with patch.object(tencent_fetcher, "_fetch_quote_text", side_effect=[response]):
                    self.assertIsNone(fetcher.get_realtime_quote("600000"))

    def test_both_tencent_adapters_preserve_exchange_timezone(self):
        with patch.object(tencent_fetcher, "_fetch_quote_text", return_value=_realtime_payload()):
            direct = TencentFetcher().get_realtime_quote("600000")
        response = SimpleNamespace(status_code=200, text=_realtime_payload())
        with patch("data_provider.akshare_fetcher.requests.get", return_value=response):
            legacy = AkshareFetcher()._get_stock_realtime_quote_tencent("600000")
        for quote in (direct, legacy):
            with self.subTest(quote=quote):
                self.assertEqual(quote.provider_timestamp, "2026-11-27T10:30:00+08:00")

    def test_unusable_tencent_quote_yields_to_backup_in_either_position(self):
        direct = TencentFetcher()
        backup = SimpleNamespace(name="EfinanceFetcher", priority=1)
        for order in ("tencent,efinance", "efinance,tencent_direct", "akshare_qq,efinance"):
            for stamp in ("20261127093000", "", "20261127143000"):
                with self.subTest(order=order, stamp=stamp):
                    backup_quote = UnifiedRealtimeQuote(
                        code="600000", source=RealtimeSource.EFINANCE, price=12,
                        provider_timestamp="2026-11-27T05:29:58+00:00",
                    )
                    backup.get_realtime_quote = MagicMock(return_value=backup_quote)
                    legacy = AkshareFetcher()
                    manager = DataFetcherManager(fetchers=[direct, legacy, backup])
                    config = SimpleNamespace(
                        enable_realtime_quote=True, realtime_source_priority=order, realtime_cache_ttl=600,
                    )
                    response = SimpleNamespace(status_code=200, text=_realtime_payload(stamp=stamp))
                    tencent_fetcher._QUOTE_CACHE.clear()
                    with (
                        patch("src.config.get_config", return_value=config),
                        patch.object(manager, "_utc_now_iso", return_value="2026-11-27T05:30:00+00:00"),
                        patch.object(tencent_fetcher, "_fetch_quote_text", return_value=response.text),
                        patch("data_provider.akshare_fetcher.requests.get", return_value=response),
                    ):
                        quote = manager.get_realtime_quote("600000")
                    self.assertIs(quote, backup_quote)
                    backup.get_realtime_quote.assert_called_once()

    def test_direct_fresh_quote_does_not_query_backup(self):
        backup = SimpleNamespace(name="EfinanceFetcher", priority=1, get_realtime_quote=MagicMock())
        manager = DataFetcherManager(fetchers=[TencentFetcher(), backup])
        config = SimpleNamespace(
            enable_realtime_quote=True, realtime_source_priority="tencent,efinance", realtime_cache_ttl=600,
        )
        with (
            patch("src.config.get_config", return_value=config),
            patch.object(manager, "_utc_now_iso", return_value="2026-11-27T02:30:30+00:00"),
            patch.object(tencent_fetcher, "_fetch_quote_text", return_value=_realtime_payload()),
        ):
            quote = manager.get_realtime_quote("600000")
        self.assertEqual(quote.stale_seconds, 30)
        self.assertIs(quote.is_stale, False)
        backup.get_realtime_quote.assert_not_called()

    def test_both_realtime_routes_report_volume_in_shares_and_amount_in_yuan(self):
        star_fields = {
            3: "122.70", 6: "10931723", 35: "122.70/10931723/1327404280",
            37: "168369.8131", 38: "14.98", 44: "89.53",
        }
        cases = [
            ("688691 shares", "sh688691", star_fields, 10_931_723, 1_327_404_280),
            ("688691 turnover rate unavailable", "sh688691", {**star_fields, 38: "", 44: ""},
             10_931_723, 1_327_404_280),
            ("688691 duplicated share count", "sh688691", {**star_fields, 36: "10931723"},
             10_931_723, 1_327_404_280),
            ("ordinary lots and wan yuan", "sh601006", {6: "1234", 36: "1234", 37: "640.45"},
             123_400, 6_404_500),
            ("alternate volume field in lots", "sh601006", {36: "1234", 35: "-/-/--", 37: "640.45"},
             123_400, 6_404_500),
            ("alternate volume field in shares", "sh688691", {**star_fields, 6: "", 36: "10931723"},
             10_931_723, 1_327_404_280),
            ("reported zero", "sh601006", {6: "0", 35: "10/0/0", 37: "2"}, 0, 0),
            ("missing", "sh601006", {6: "--", 36: "", 35: "--", 37: "--"}, None, None),
        ]
        for case, symbol, fields, volume, amount in cases:
            payload = _realtime_payload(symbol=symbol, overrides=fields)
            config = SimpleNamespace(enable_realtime_quote=True, realtime_cache_ttl=600)
            manager = DataFetcherManager(fetchers=[TencentFetcher(), AkshareFetcher()])
            for source in ("tencent", "akshare_qq"):
                with self.subTest(case=case, source=source):
                    config.realtime_source_priority = source
                    tencent_fetcher._QUOTE_CACHE.clear()
                    with (
                        patch("src.config.get_config", return_value=config),
                        patch.object(manager, "_utc_now_iso", return_value="2026-11-27T02:30:30+00:00"),
                        patch.object(tencent_fetcher, "_fetch_quote_text", return_value=payload),
                        patch("data_provider.akshare_fetcher.requests.get", return_value=SimpleNamespace(status_code=200, text=payload)),
                    ):
                        quote = manager.get_realtime_quote(symbol[2:])
                    self.assertIsNotNone(quote)
                    self.assertEqual((quote.volume, quote.amount), (volume, amount))

    def test_fresh_tencent_supplement_preserves_primary_price_source_and_existing_fields(self):
        for source in ("tencent", "tencent_direct", "akshare_qq"):
            with self.subTest(source=source):
                primary = UnifiedRealtimeQuote(
                    code="600000", source=RealtimeSource.TUSHARE, price=20, turnover_rate=0,
                    volume=123, amount=2460, provider_timestamp="2026-11-27T02:30:05+00:00",
                )
                tushare = SimpleNamespace(name="TushareFetcher", priority=0, get_realtime_quote=lambda code: primary)
                manager = DataFetcherManager(fetchers=[tushare, TencentFetcher(), AkshareFetcher()])
                payload = _realtime_payload(overrides={6: "200", 37: "20", 38: "4.2", 49: "2.3"})
                config = SimpleNamespace(
                    enable_realtime_quote=True, realtime_source_priority=f"tushare,{source}", realtime_cache_ttl=600,
                )
                with (
                    patch("src.config.get_config", return_value=config),
                    patch.object(manager, "_utc_now_iso", return_value="2026-11-27T02:30:30+00:00"),
                    patch.object(tencent_fetcher, "_fetch_quote_text", return_value=payload),
                    patch("data_provider.akshare_fetcher.requests.get", return_value=SimpleNamespace(status_code=200, text=payload)),
                ):
                    quote = manager.get_realtime_quote("600000")
                self.assertIs(quote, primary)
                self.assertEqual((quote.source, quote.price), (RealtimeSource.TUSHARE, 20))
                self.assertEqual((quote.volume, quote.amount, quote.turnover_rate, quote.volume_ratio), (123, 2460, 0, 2.3))
                self.assertEqual(quote.provider_timestamp, "2026-11-27T02:30:05+00:00")


def _read_priority_from_fresh_process(value: str | None) -> int:
    env = os.environ.copy()
    if value is None:
        env.pop("TENCENT_PRIORITY", None)
    else:
        env["TENCENT_PRIORITY"] = value
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from data_provider.tencent_fetcher import TencentFetcher; "
                "print(TencentFetcher().priority)"
            ),
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return int(result.stdout.strip().splitlines()[-1])


def test_tencent_priority_defaults_to_last_resort_and_allows_override() -> None:
    assert _read_priority_from_fresh_process(None) == 5
    assert _read_priority_from_fresh_process("2") == 2


def test_tencent_priority_honors_env_set_after_package_import() -> None:
    env = os.environ.copy()
    env.pop("TENCENT_PRIORITY", None)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import data_provider; "
                "import os; "
                "os.environ['TENCENT_PRIORITY'] = '0'; "
                "from data_provider import DataFetcherManager; "
                "manager = DataFetcherManager(); "
                "print([(f.name, f.priority) for f in manager._get_fetchers_snapshot() if f.name == 'TencentFetcher'][0][1])"
            ),
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert int(result.stdout.strip().splitlines()[-1]) == 0


def test_tencent_priority_honors_dotenv_when_manager_loads_config_after_package_import(
    tmp_path: Path,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("TENCENT_PRIORITY=0\n", encoding="utf-8")

    env = os.environ.copy()
    env.pop("TENCENT_PRIORITY", None)
    env["ENV_FILE"] = str(env_file)

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import data_provider; "
                "from data_provider import DataFetcherManager; "
                "manager = DataFetcherManager(); "
                "print([(f.name, f.priority) for f in manager._get_fetchers_snapshot() if f.name == 'TencentFetcher'][0][1])"
            ),
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert int(result.stdout.strip().splitlines()[-1]) == 0


def test_tencent_symbol_conversion_supports_a_share_markets() -> None:
    assert _to_tencent_symbol("600519") == "sh600519"
    assert _to_tencent_symbol("000001") == "sz000001"
    assert _to_tencent_symbol("920748") == "bj920748"
    assert _to_tencent_symbol("sh000016") == "sh000016"
    assert _to_tencent_symbol("000016.SH") == "sh000016"
    assert _to_tencent_symbol("sz399001") == "sz399001"


def test_tencent_fetcher_preserves_explicit_index_market_for_daily_request() -> None:
    payload = {
        "data": {
            "sh000016": {
                "qfqday": [
                    ["2026-08-21", "100", "101", "102", "99", "1000", "101000"]
                ]
            }
        }
    }
    response = MagicMock()
    response.json.return_value = payload

    with patch("data_provider.tencent_fetcher.requests.get", return_value=response) as request:
        df = TencentFetcher().get_daily_data(
            "sh000016", start_date="2026-08-01", end_date="2026-08-21"
        )

    assert not df.empty
    assert request.call_args.kwargs["params"]["param"].startswith("sh000016,day,")


def test_tencent_fetcher_get_stock_name_uses_lightweight_quote_request() -> None:
    response = MagicMock()
    response.text = 'v_sh000016="1~上证50~000016~0";'

    with patch("data_provider.tencent_fetcher.requests.get", return_value=response) as request:
        name = TencentFetcher().get_stock_name("sh000016")

    assert name == "上证50"
    assert request.call_args.args[0] == "https://qt.gtimg.cn/q=sh000016"
    response.raise_for_status.assert_called_once_with()


def test_tencent_fetcher_get_stock_name_rejects_mismatched_response_code() -> None:
    response = MagicMock()
    response.text = 'v_sh000016="1~沪深300~000300~0";'

    with patch("data_provider.tencent_fetcher.requests.get", return_value=response):
        name = TencentFetcher().get_stock_name("sh000016")

    assert name is None


def test_tencent_fetcher_get_stock_name_decodes_real_gbk_response() -> None:
    response = Response()
    response.status_code = 200
    response.url = "https://qt.gtimg.cn/q=sh000016"
    response.encoding = "ISO-8859-1"
    response._content = 'v_sh000016="1~上证50~000016~0";'.encode("gbk")

    with patch("data_provider.tencent_fetcher.requests.get", return_value=response):
        name = TencentFetcher().get_stock_name("sh000016")

    assert name == "上证50"


def test_tencent_fetcher_parses_qfq_daily_response() -> None:
    payload = {
        "data": {
            "sz000001": {
                "qfqday": [
                    ["2026-05-06", "10.00", "10.50", "10.80", "9.90", "12345", "67890"],
                    ["2026-05-07", "10.50", "10.70", "10.90", "10.30", "22345", "77890"],
                ]
            }
        }
    }

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    captured = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return FakeResponse()

    fetcher = TencentFetcher()
    with patch("data_provider.tencent_fetcher.requests.get", fake_get):
        df = fetcher.get_daily_data("000001", start_date="2026-05-01", end_date="2026-05-10")

    assert captured["url"] == "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    assert captured["params"]["param"].startswith("sz000001,day,2026-05-01,2026-05-10,")
    assert captured["params"]["param"].endswith(",qfq")
    assert list(df.columns) == [
        "date",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "amount",
        "pct_chg",
        "ma5",
        "ma10",
        "ma20",
        "volume_ratio",
    ]
    assert len(df) == 2
    assert float(df.iloc[0]["close"]) == 10.5
    assert float(df.iloc[0]["volume"]) == 1234500.0
    assert float(df.iloc[1]["amount"]) == 77890.0


def test_tencent_fetcher_requests_explicit_historical_date_window() -> None:
    payload = {
        "data": {
            "sz000001": {
                "qfqday": [
                    ["2020-05-04", "8.00", "8.20", "8.40", "7.80", "5000", "20000"],
                ]
            }
        }
    }

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    captured = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return FakeResponse()

    fetcher = TencentFetcher()
    with patch("data_provider.tencent_fetcher.requests.get", fake_get):
        df = fetcher.get_daily_data("000001", start_date="2020-05-01", end_date="2020-05-31")

    assert captured["url"] == "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    assert ",day,2020-05-01,2020-05-31," in captured["params"]["param"]
    assert captured["params"]["param"].endswith(",qfq")
    assert len(df) == 1
    assert float(df.iloc[0]["close"]) == 8.2
    assert float(df.iloc[0]["volume"]) == 500000.0


def test_tencent_fetcher_preserves_amount_column_when_missing() -> None:
    payload = {
        "data": {
            "sh600519": {
                "qfqday": [
                    ["2026-05-06", "100.00", "101.00", "102.00", "99.00", "1000"],
                ]
            }
        }
    }

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    with patch("data_provider.tencent_fetcher.requests.get", return_value=FakeResponse()):
        df = TencentFetcher().get_daily_data("600519", start_date="2026-05-01", end_date="2026-05-10")

    assert "amount" in df.columns
    assert pd.isna(df.iloc[0]["amount"])
    assert float(df.iloc[0]["volume"]) == 100000.0


def test_tencent_fetcher_returns_empty_frame_for_empty_history() -> None:
    payload = {"data": {"sz000001": {"qfqday": []}}}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    with patch("data_provider.tencent_fetcher.requests.get", return_value=FakeResponse()):
        df = TencentFetcher().get_daily_data("000001", start_date="2026-05-01", end_date="2026-05-10")

    assert df.empty


def test_tencent_fetcher_keeps_short_history_when_cap_not_hit() -> None:
    payload = {
        "data": {
            "sz000001": {
                "qfqday": [
                    ["2023-01-03", "10.00", "10.50", "10.80", "9.90", "12345", "67890"],
                    ["2023-01-04", "10.50", "10.70", "10.90", "10.30", "22345", "77890"],
                ]
            }
        }
    }

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    captured = {}

    def fake_get(url, **kwargs):
        captured.update(kwargs)
        return FakeResponse()

    with patch("data_provider.tencent_fetcher.requests.get", fake_get):
        df = TencentFetcher().get_daily_data("000001", start_date="2020-01-01", end_date="2026-05-10")

    assert ",day,2020-01-01,2026-05-10,800,qfq" in captured["params"]["param"]
    assert len(df) == 2
    assert float(df.iloc[0]["close"]) == 10.5


def test_tencent_fetcher_keeps_near_cap_short_history_for_new_listing() -> None:
    rows = [
        [
            day.strftime("%Y-%m-%d"),
            "10.00",
            "10.50",
            "10.80",
            "9.90",
            str(10000 + index),
            str(20000 + index),
        ]
        for index, day in enumerate(pd.date_range("2024-01-03", periods=799, freq="D"))
    ]
    payload = {"data": {"sz000001": {"qfqday": rows}}}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    captured = {}

    def fake_get(url, **kwargs):
        captured.update(kwargs)
        return FakeResponse()

    with patch("data_provider.tencent_fetcher.requests.get", fake_get):
        df = TencentFetcher().get_daily_data("000001", start_date="2020-01-01", end_date="2026-05-10")

    assert ",day,2020-01-01,2026-05-10,800,qfq" in captured["params"]["param"]
    assert len(df) == 799
    assert float(df.iloc[0]["close"]) == 10.5


def test_tencent_fetcher_keeps_capped_history_when_start_is_weekend() -> None:
    rows = [
        [
            day.strftime("%Y-%m-%d"),
            "10.00",
            "10.50",
            "10.80",
            "9.90",
            str(10000 + index),
            str(20000 + index),
        ]
        for index, day in enumerate(pd.bdate_range("2024-03-04", periods=800))
    ]
    payload = {"data": {"sz000001": {"qfqday": rows}}}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    captured = {}

    def fake_get(url, **kwargs):
        captured.update(kwargs)
        return FakeResponse()

    with patch("data_provider.tencent_fetcher.requests.get", fake_get):
        df = TencentFetcher().get_daily_data("000001", start_date="2024-03-02", end_date="2027-05-10")

    assert ",day,2024-03-02,2027-05-10,800,qfq" in captured["params"]["param"]
    assert len(df) == 800
    assert pd.Timestamp(df.iloc[0]["date"]).strftime("%Y-%m-%d") == "2024-03-04"


def test_tencent_fetcher_rejects_capped_incomplete_history() -> None:
    rows = [
        [
            day.strftime("%Y-%m-%d"),
            "10.00",
            "10.50",
            "10.80",
            "9.90",
            str(10000 + index),
            str(20000 + index),
        ]
        for index, day in enumerate(pd.date_range("2023-01-03", periods=800, freq="D"))
    ]
    payload = {"data": {"sz000001": {"qfqday": rows}}}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    captured = {}

    def fake_get(url, **kwargs):
        captured.update(kwargs)
        return FakeResponse()

    with patch("data_provider.tencent_fetcher.requests.get", fake_get):
        df = TencentFetcher().get_daily_data("000001", start_date="2020-01-01", end_date="2026-05-10")

    assert ",day,2020-01-01,2026-05-10,800,qfq" in captured["params"]["param"]
    assert df.empty


def test_star_market_detection_accepts_prefixed_bare_and_suffixed_codes() -> None:
    for code in ("sh688111", "SH688111", "688111", "688111.SH", "sh689009", "689009.SH"):
        assert _is_star_market(code), code
    for code in ("sh600000", "600000", "sz000001", "sz300750", "bj920199", "000688", ""):
        assert not _is_star_market(code), code


def test_lots_to_shares_keeps_star_market_volume_in_shares() -> None:
    # Tencent reports STAR Market (688/689) volume in shares already.
    assert _lots_to_shares("4421640", "sh688111") == 4421640.0
    assert _lots_to_shares("1000", "689009.SH") == 1000.0
    # Other A-shares are reported in lots (100 shares).
    assert _lots_to_shares("107450", "sh603501") == 10745000.0
    assert _lots_to_shares("147895", "sz002230") == 14789500.0
    assert _lots_to_shares("15073", "bj920199") == 1507300.0
    # Legacy call without symbol keeps the lot conversion.
    assert _lots_to_shares("12345") == 1234500.0


def test_lots_to_shares_passes_through_invalid_volume() -> None:
    assert _lots_to_shares(None, "sh688111") is None
    assert _lots_to_shares("n/a", "sh600000") == "n/a"


def test_tencent_fetcher_does_not_multiply_star_market_volume() -> None:
    payload = {
        "data": {
            "sh688111": {
                "qfqday": [
                    ["2026-09-18", "220.00", "223.61", "225.00", "219.00", "5100511", "1139410078"],
                    ["2026-09-21", "223.00", "223.59", "226.00", "221.00", "4421640", "989524266"],
                ]
            }
        }
    }

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return payload

    fetcher = TencentFetcher()
    with patch("data_provider.tencent_fetcher.requests.get", lambda url, **kw: FakeResponse()):
        df = fetcher.get_daily_data("688111", start_date="2026-09-15", end_date="2026-09-22")

    assert float(df.iloc[0]["volume"]) == 5100511.0
    assert float(df.iloc[1]["volume"]) == 4421640.0
    # volume * close / amount should be ~1 when units are consistent.
    ratio = float(df.iloc[1]["volume"]) * float(df.iloc[1]["close"]) / float(df.iloc[1]["amount"])
    assert 0.99 < ratio < 1.01
