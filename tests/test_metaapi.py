from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

from sqlalchemy import select

from tj.db import session_scope
from tj.ingest import watcher
from tj.models import Account, Deal, Trade
from tj.services.accounts import list_accounts
from tj.services.settings import update_settings


def test_metaapi_import_rebuilds_trades_and_is_idempotent(journal, monkeypatch):
    now = datetime.now(UTC)
    deal_time = (now - timedelta(minutes=30)).isoformat()
    payloads = {
        "/users/current/accounts/account-123": {
            "region": "new-york",
            "login": "12345",
            "server": "Broker-Demo",
            "broker": "Broker",
        },
        "/account-information": {
            "balance": 1000,
            "equity": 1000,
            "currency": "USD",
            "leverage": 100,
            "marginMode": "ACCOUNT_MARGIN_MODE_RETAIL_HEDGING",
            "tradeMode": "ACCOUNT_TRADE_MODE_DEMO",
        },
        "/history-deals/": [
            {
                "id": "101",
                "positionId": "500",
                "time": deal_time,
                "type": "DEAL_TYPE_BUY",
                "entryType": "DEAL_ENTRY_IN",
                "symbol": "EURUSD",
                "volume": 1,
                "price": 1.1,
                "commission": -1,
            },
            {
                "id": "102",
                "positionId": "500",
                "time": now.isoformat(),
                "type": "DEAL_TYPE_SELL",
                "entryType": "DEAL_ENTRY_OUT",
                "symbol": "EURUSD",
                "volume": 1,
                "price": 1.11,
                "profit": 100,
                "commission": -1,
                "reason": "DEAL_REASON_TP",
            },
        ],
        "/positions": [],
    }

    def fake_request(url, token):
        assert token == "secret-token"
        if url.endswith("/users/current/accounts/account-123"):
            return payloads["/users/current/accounts/account-123"]
        if url.endswith("/account-information"):
            return payloads["/account-information"]
        if "/history-deals/" in url:
            query = parse_qs(urlparse(url).query)
            offset = int(query.get("offset", ["0"])[0])
            limit = int(query.get("limit", ["1000"])[0])
            return payloads["/history-deals/"][offset : offset + limit]
        if url.endswith("/positions"):
            return payloads["/positions"]
        raise AssertionError(f"Unexpected MetaApi URL: {url}")

    monkeypatch.setattr("tj.ingest.metaapi._request", fake_request)
    monkeypatch.setattr("tj.ingest.metaapi.HISTORY_PAGE_SIZE", 1)
    with session_scope() as session:
        update_settings(
            session,
            {
                "metaapi_token": "secret-token",
                "metaapi_account_id": "account-123",
                "metaapi_history_start": now.date().isoformat(),
                "data_source": "metaapi",
            },
        )
    result = watcher.run_sync()
    assert result.status == "ok"
    assert result.accounts[0].new_deals == 2
    assert result.accounts[0].trades_rebuilt == 1

    with session_scope() as session:
        account = session.scalars(select(Account).where(Account.source == "metaapi")).one()
        trade = session.scalars(select(Trade).where(Trade.account_id == account.id)).one()
        assert (trade.source, trade.direction, trade.status) == ("metaapi", "long", "closed")
        assert account.margin_mode == "hedging"
        assert account.name == "Broker · 12345"
        assert trade.net_pnl == 98
        assert session.query(Deal).filter(Deal.account_id == account.id).count() == 2
        assert list_accounts(session)["accounts"][0]["source"] == "metaapi"
    result = watcher.run_sync()
    assert result.accounts[0].new_deals == 0
    with session_scope() as session:
        assert session.query(Deal).filter(Deal.account_id == account.id).count() == 2
