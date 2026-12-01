from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from src.repositories.portfolio_repo import PortfolioRepository
from src.services.portfolio_service import PortfolioService
from src.storage import DatabaseManager, PortfolioCashLedger, PortfolioTrade, utc_naive_now


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    from src.services.feishu_trade_service import TradingBatchService

    monkeypatch.setattr(DatabaseManager, "_instance", None)
    db = DatabaseManager(f"sqlite:///{(tmp_path / 'test.sqlite').as_posix()}")
    repo = PortfolioRepository(db)
    ps = PortfolioService(repo)
    ids = tuple(ps.create_account(name=name, broker=name, market="cn", base_currency="CNY")["id"]
                for name in ("中信证券", "财信证券"))
    try:
        yield db, ids, TradingBatchService(repo)
    finally:
        db._engine.dispose()


def args(ids):
    return {"owner_id": "owner", "chat_id": "chat", "account_ids": ids}


def fill(account="中信", **overrides):
    return {"account": account, "trade_date": date(2026, 11, 27), "symbol": "600410", "side": "buy",
            "quantity": 100, "price": 20.9, "fee": None, "tax": None, "execution_time": None, **overrides}


def trade_count(db):
    with db.get_session() as session:
        return session.scalar(select(func.count()).select_from(PortfolioTrade))


def test_preview_replays_without_writes_and_confirmation_survives_restart(ledger):
    from src.services.feishu_trade_service import TradingBatchService
    db, ids, svc = ledger
    data = [fill(side="sell", quantity=40, execution_time="14:33"), fill(execution_time="10:03"),
            fill("财信", execution_time="10:04")]
    draft = svc.stage(message_id="event", trades=data, **args(ids))
    assert draft["status"] == "pending" and draft["trade_count"] == 3 and trade_count(db) == 0
    assert [(r["side"], r["after_quantity"]) for r in draft["rows"] if r["account_id"] == ids[0]] == [("buy",100),("sell",60)]
    assert all(r["fee"] is None and r["tax"] is None for r in draft["rows"])
    assert svc.stage(message_id="event", trades=data, **args(ids))["token"] == draft["token"]
    assert svc.stage(message_id="new-event", trades=data, **args(ids))["token"] == draft["token"]
    fresh = TradingBatchService(PortfolioRepository(db))
    with ThreadPoolExecutor(2) as pool:
        receipts = list(pool.map(lambda _: fresh.confirm(token=draft["token"], **args(ids)), range(2)))
    assert all(result["status"] == "confirmed" and result["inserted_count"] == 3 for result in receipts)
    assert trade_count(db) == 3
    with db.get_session() as session:
        assert session.scalar(select(func.count()).select_from(PortfolioCashLedger)) == 0
        assert all("逐笔费用待交割单" in note for note in session.scalars(select(PortfolioTrade.note)))
    again = fresh.stage(message_id="another-event", trades=data, **args(ids))
    assert again["status"] == "confirmed" and trade_count(db) == 3


def test_auth_expiry_cancellation_and_ambiguous_broker(ledger):
    from src.storage import FeishuTradeBatch
    db, ids, svc = ledger
    d = svc.stage(message_id="one", trades=[fill()], **args(ids))
    for access in ({"owner_id":"other"},{"chat_id":"other"},{"account_ids":ids[1:]}):
        with pytest.raises(ValueError):
            svc.confirm(token=d["token"],**{**args(ids),**access})
        with pytest.raises(ValueError):
            svc.cancel(token=d["token"],**{**args(ids),**access})
    assert svc.cancel(token=d["token"],**args(ids))["status"] == "cancelled"
    assert svc.cancel(token=d["token"],**args(ids))["status"] == "cancelled"
    with pytest.raises(ValueError):
        svc.confirm(token=d["token"], **args(ids))
    d2 = svc.stage(message_id="later", trades=[fill()], **args(ids))
    assert d2["token"] != d["token"]
    with db.session_scope() as session:
        session.get(FeishuTradeBatch,d2["token"]).expires_at = utc_naive_now()-timedelta(seconds=1)
    with pytest.raises(ValueError, match="过期"):
        svc.confirm(token=d2["token"], **args(ids))
    fresh = svc.stage(message_id="after_expiry", trades=[fill()], **args(ids))
    assert fresh["token"] not in {d["token"], d2["token"]}
    with pytest.raises(ValueError, match="过期"):
        svc.confirm(token=d2["token"], **args(ids))
    extra = PortfolioService(PortfolioRepository(db)).create_account(name="other", broker="中信证券", market="cn", base_currency="CNY")["id"]
    with pytest.raises(ValueError):
        svc.stage(message_id="ambiguous",trades=[fill()],**args((*ids,extra)))
    assert trade_count(db)==0


def test_revalidation_rolls_back_earlier_trade_if_other_account_oversells(ledger):
    db, ids, svc = ledger
    ps = PortfolioService(PortfolioRepository(db))
    ps.record_trade(account_id=ids[1], side="buy", trade_date=date(2026,11,26), symbol="600410",quantity=100,price=11)
    draft = svc.stage(message_id="pending", trades=[fill(execution_time="09:35"),fill("财信",side="sell",execution_time="12:30")], **args(ids))
    ps.record_trade(account_id=ids[1], side="sell", trade_date=date(2026,11,26), symbol="600410",quantity=100,price=11)
    with pytest.raises(ValueError):
        svc.confirm(token=draft["token"], **args(ids))
    assert trade_count(db)==2


def test_changed_nonduplicate_holding_requires_a_new_preview(ledger):
    db, ids, svc = ledger
    draft=svc.stage(message_id="original",trades=[fill()],**args(ids))
    PortfolioService(PortfolioRepository(db)).record_trade(
        account_id=ids[0],symbol="600410",trade_date=date(2026,11,26),side="buy",quantity=10,price=20)
    with pytest.raises(ValueError,match="重新"):
        svc.confirm(token=draft["token"],**args(ids))
    assert trade_count(db)==1
    fresh=svc.stage(message_id="resubmit",trades=[fill()],**args(ids))
    assert fresh["token"]!=draft["token"] and fresh["rows"][0]["after_quantity"]==110


def test_existing_execution_reconciliation_and_ambiguous_identical_fills(ledger):
    db, ids, svc = ledger
    ps = PortfolioService(PortfolioRepository(db))
    ps.record_trade(account_id=ids[0],side="buy",trade_date=date(2026,11,27),symbol="600410",quantity=100,price=20.9,
                    note="券商历史成交截图；成交时刻 09:35:01；成交额 2090.00 元；逐笔费用待交割单。")
    same=fill(execution_time="09:35:01")
    draft=svc.stage(message_id="known",trades=[same],**args(ids))
    receipt=svc.confirm(token=draft["token"],**args(ids))
    assert receipt["duplicate_count"]==1 and receipt["inserted_count"]==0 and trade_count(db)==1
    with pytest.raises(ValueError,match="费用"):
        svc.stage(message_id="fees",trades=[{**same,"fee":1.2}],**args(ids))
    with pytest.raises(ValueError):
        svc.stage(message_id="ambiguous",trades=[fill(),fill()],**args(ids))
    fresh=svc.stage(message_id="distinct",trades=[same,fill(execution_time="09:36:01")],**args(ids))
    rec=svc.confirm(token=fresh["token"],**args(ids))
    assert (rec["inserted_count"],rec["duplicate_count"],trade_count(db))==(1,1,2)


def test_mixed_clock_availability_preserves_input_order(ledger):
    _, ids, svc = ledger
    trades = [fill(execution_time="09:40"), fill(side="sell", quantity=70)]
    draft = svc.stage(message_id="mixed", trades=trades, **args(ids))
    assert [row["after_quantity"] for row in draft["rows"]] == [100, 30]
    assert svc.confirm(token=draft["token"], **args(ids))["inserted_count"] == 2


def test_duplicate_delivery_of_a_resend_cannot_reopen_cancelled_preview(ledger):
    _, ids, svc = ledger
    first = svc.stage(message_id="first", trades=[fill()], **args(ids))
    resend = svc.stage(message_id="resend", trades=[fill()], **args(ids))
    assert resend["token"] == first["token"]
    svc.cancel(token=first["token"], **args(ids))
    delivered_again = svc.stage(message_id="resend", trades=[fill()], **args(ids))
    assert delivered_again["status"] == "cancelled" and delivered_again["token"] == first["token"]
    assert svc.stage(message_id="new", trades=[fill()], **args(ids))["token"] != first["token"]


def test_ledger_gaining_same_fill_requires_review_of_changed_duplicate_status(ledger):
    db, ids, svc = ledger
    row = fill(execution_time="10:33:47")
    draft = svc.stage(message_id="original", trades=[row], **args(ids))
    PortfolioService(PortfolioRepository(db)).record_trade(
        account_id=ids[0], symbol=row["symbol"], trade_date=row["trade_date"],
        side=row["side"], quantity=row["quantity"], price=row["price"],
        note="券商历史成交截图；成交时刻 10:33:47；逐笔费用待交割单。",
    )
    with pytest.raises(ValueError, match="重新"):
        svc.confirm(token=draft["token"], **args(ids))
    assert trade_count(db) == 1
    refreshed = svc.stage(message_id="resubmitted", trades=[row], **args(ids))
    assert refreshed["rows"][0]["duplicate"] is True
    assert svc.confirm(token=refreshed["token"], **args(ids))["inserted_count"] == 0


def test_backdated_sell_cannot_invalidate_a_later_recorded_sale(ledger):
    db, ids, svc = ledger
    ps = PortfolioService(PortfolioRepository(db))
    for day, side in ((25, "buy"), (29, "sell")):
        ps.record_trade(account_id=ids[0], symbol="600410", trade_date=date(2026, 11, day),
                        side=side, quantity=100, price=11)
    with pytest.raises(ValueError, match="持仓"):
        svc.stage(message_id="backdate", trades=[fill(side="sell", quantity=90)], **args(ids))
    assert trade_count(db) == 2


def test_subsequent_official_csv_requires_reconciliation_for_pending_feishu_fill(ledger):
    from src.services.portfolio_import_service import PortfolioImportService

    db, ids, svc = ledger
    draft = svc.stage(message_id="pending_fee", trades=[fill(execution_time="09:35:01")], **args(ids))
    svc.confirm(token=draft["token"], **args(ids))
    repo = PortfolioRepository(db)
    importer = PortfolioImportService(portfolio_service=PortfolioService(repo), repo=repo)
    csv = ("成交日期,成交时间,证券代码,买卖标志,成交数量,成交编号,成交价格,成交金额,清算金额,印花税,委托编号\n"
           "20261127,09:35:01,600410,买入,100,001,20.9,2090,-2091.23,0,ord")
    rows = importer.parse_trade_csv(broker="citic", content=csv.encode())["records"]
    for dry in (True, False):
        result = importer.commit_trade_records(account_id=ids[0], broker="citic", records=rows, dry_run=dry)
        assert result["inserted_count"] == 0 and result["failed_count"] == 1
        assert "费用" in result["errors"][0] and "飞书" in result["errors"][0]
    assert trade_count(db) == 1
