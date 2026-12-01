from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from src.repositories.portfolio_repo import PortfolioRepository
from src.services.portfolio_service import PortfolioService
from src.storage import DatabaseManager, PortfolioCashLedger, PortfolioTrade


DAY = date(2026, 12, 1)
OBSERVED = datetime(2026, 12, 1, 16, 0, tzinfo=timezone(timedelta(hours=8)))


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    from src.services.broker_holding_snapshot import BrokerHoldingSnapshotService

    monkeypatch.setattr(DatabaseManager, "_instance", None)
    db = DatabaseManager(f"sqlite:///{(tmp_path / 'private.sqlite').as_posix()}")
    repo = PortfolioRepository(db)
    accounts = PortfolioService(repo)
    ids = [accounts.create_account(name=name, broker=name, market="cn", base_currency="CNY")["id"]
           for name in ("中信证券", "财信证券")]
    try:
        yield BrokerHoldingSnapshotService(repo), accounts, ids, db
    finally:
        db._engine.dispose()


def screenshot(account_id, **changes):
    return {
        "account_id": account_id, "as_of": DAY, "observed_at": OBSERVED, "source_id": "private-source-a",
        "cash": Decimal("118.11"), "market_value": 106.80, "total_equity": "224.91",
        "holdings": [
            {"symbol": "588710", "name": "示例ETF", "quantity": 100, "unit_cost": "0.6421",
             "price": "0.8060", "market_value": "80.600", "unrealized_pnl": "16.36"},
            {"symbol": "000001", "quantity": 2, "unit_cost": -0.23, "price": 13.10, "market_value": 26.2},
        ],
        **changes,
    }


def test_real_snapshot_is_private_and_retries_do_not_write_ledger(ledger):
    svc, _, ids, db = ledger
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: svc.save(**screenshot(ids[0])), range(2)))
    assert sorted(row["reason"] for row in results) == ["duplicate", "saved"]
    assert sum(row["saved"] for row in results) == 1
    assert len(svc.latest()) == 1
    saved = svc.latest(account_id=ids[0])[0]
    assert saved["cash"] == 118.11 and saved["market_value"] == 106.8 and saved["total_equity"] == 224.91
    assert saved["account_name"] == "中信证券" and saved["currency"] == "CNY" and saved["as_of"] == DAY.isoformat()
    assert datetime.fromisoformat(saved["observed_at"]) == OBSERVED
    assert saved["holdings"][0]["unit_cost"] == 0.6421
    assert saved["holdings"][1]["unrealized_pnl"] is None and saved["holdings"][1]["unit_cost"] == -0.23
    assert "private-source" not in str(saved)
    assert svc.latest(account_id=ids[1]) == []
    with db.get_session() as session:
        assert session.scalar(select(func.count()).select_from(PortfolioTrade)) == 0
        assert session.scalar(select(func.count()).select_from(PortfolioCashLedger)) == 0
    for changed in ({"account_id": ids[1]}, {"cash": 138.11, "total_equity": 244.91}):
        with pytest.raises(ValueError):
            svc.save(**{**screenshot(ids[0]), **changed})


@pytest.mark.parametrize("problem", [
    "balance", "row_value", "missing_row", "duplicate_symbol", "zero_quantity", "negative_quantity",
    "negative_price", "missing_price", "nonfinite", "naive_date", "bad_symbol", "empty_cash_account_with_stocks",
])
def test_invalid_or_incomplete_image_never_creates_a_snapshot(ledger, problem):
    svc, _, ids, _ = ledger
    data = screenshot(ids[0])
    row = data["holdings"][0]
    if problem == "balance":
        data["total_equity"] = "224.89"
    elif problem == "row_value":
        row["price"] = 0.801
    elif problem == "missing_row":
        data["holdings"].pop()
    elif problem == "duplicate_symbol":
        data["holdings"][1]["symbol"] = row["symbol"]
    elif problem == "zero_quantity":
        row["quantity"] = 0
    elif problem == "negative_quantity":
        row["quantity"] = -100
    elif problem == "negative_price":
        row["price"] = -0.806
    elif problem == "missing_price":
        row.pop("price")
    elif problem == "nonfinite":
        row["unit_cost"] = "nan"
    elif problem == "naive_date":
        data["observed_at"] = OBSERVED.replace(tzinfo=None)
    elif problem == "bad_symbol":
        row["symbol"] = ""
    elif problem == "empty_cash_account_with_stocks":
        data["holdings"] = []
    with pytest.raises(ValueError):
        svc.save(**data)
    assert svc.latest() == []


def test_reordered_rows_on_a_retry_keep_the_original_observation(ledger):
    svc, _, ids, _ = ledger
    data = screenshot(ids[0])
    original = svc.save(**data)
    retry = svc.save(**{**data, "holdings": list(reversed(data["holdings"])),
                        "observed_at": OBSERVED + timedelta(minutes=2)})
    assert retry["reason"] == "duplicate"
    assert (retry["observed_at"], retry["holdings"]) == (original["observed_at"], original["holdings"])


def test_latest_is_per_account_per_date_and_immutable(ledger):
    svc, accounts, ids, _ = ledger
    original = svc.save(**screenshot(ids[0]))
    later = screenshot(ids[0], observed_at=OBSERVED + timedelta(hours=1), source_id="later",
                       cash=120, total_equity=226.8)
    svc.save(**later)
    old = svc.save(**screenshot(ids[0], source_id="older", observed_at=OBSERVED - timedelta(minutes=30)))
    assert old["saved"] is False and old["reason"] == "older" and old["cash"] == 120
    duplicate = svc.save(**screenshot(ids[0]))
    assert duplicate["reason"] == "duplicate" and duplicate["cash"] == original["cash"]
    with pytest.raises(ValueError):
        svc.save(**{**later, "source_id": "conflicting", "cash": 121, "total_equity": 227.8})
    previous_day = DAY - timedelta(days=1)
    svc.save(**screenshot(ids[0], source_id="past", as_of=previous_day, observed_at=OBSERVED - timedelta(days=1)))
    svc.save(**screenshot(ids[1], source_id="other", holdings=[], cash=50, market_value=0, total_equity=50))
    assert svc.latest(account_id=ids[0], as_of=previous_day)[0]["cash"] == 118.11
    assert {s["account_id"]: s["cash"] for s in svc.latest()} == {ids[0]: 120, ids[1]: 50}
    accounts.deactivate_account(ids[1])
    assert [s["account_id"] for s in svc.latest()] == [ids[0]]
    with pytest.raises(ValueError):
        svc.save(**screenshot(ids[1], source_id="inactive"))
    foreign = accounts.create_account(name="foreign", broker="Foreign", market="us", base_currency="USD")["id"]
    with pytest.raises(ValueError):
        svc.save(**screenshot(foreign, source_id="foreign"))
