"""Synchronize MetaApi account history into the journal's shared trade model."""

import json
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tj.ingest.instruments import server_ms_to_utc
from tj.ingest.mt5_files import AccountSync, SyncResult, _insert_deals, _upsert_account, rebuild_positions
from tj.ingest.position_builder import OpenPositionInfo
from tj.models import Account, Deal
from tj.services.settings import get_setting

PROVISIONING_URL = "https://mt-provisioning-api-v1.agiliumtrade.ai"
REQUEST_TIMEOUT = 20
HISTORY_CHUNK = timedelta(days=30)
HISTORY_PAGE_SIZE = 1000


def _request(url: str, token: str) -> object:
    request = Request(url, headers={"auth-token": token, "Accept": "application/json"})
    try:
        with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            return json.loads(response.read())
    except HTTPError as exc:
        raise RuntimeError(f"MetaApi request failed with HTTP {exc.code}") from exc
    except (URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"MetaApi request failed: {exc.reason if isinstance(exc, URLError) else exc}") from exc


def _as_list(payload: object, key: str) -> list[dict]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get(key), list):
        return payload[key]
    raise RuntimeError(f"MetaApi returned an invalid {key} response")


def _as_utc(value: object) -> datetime:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000 if value > 10_000_000_000 else value, UTC)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    raise RuntimeError("MetaApi returned a deal without a valid time")


def _deal(item: dict) -> dict:
    time = _as_utc(item.get("time"))
    return {
        "ticket": item.get("id", item.get("ticket")),
        "order": item.get("orderId", item.get("order")),
        "position_id": item.get("positionId", item.get("position_id")),
        "time_msc": int(time.timestamp() * 1000),
        "type": item.get("type"),
        "entry": item.get("entryType", item.get("entry")),
        "symbol": item.get("symbol"),
        "volume": item.get("volume"),
        "price": item.get("price"),
        "sl": item.get("stopLoss", item.get("sl")),
        "tp": item.get("takeProfit", item.get("tp")),
        "commission": item.get("commission"),
        "fee": item.get("fee"),
        "swap": item.get("swap"),
        "profit": item.get("profit"),
        "reason": item.get("reason"),
        "magic": item.get("magic"),
        "comment": item.get("comment"),
    }


def sync_metaapi(session: Session, force: bool = False) -> SyncResult:
    token = get_setting(session, "metaapi_token")
    account_id = get_setting(session, "metaapi_account_id")
    if not token or not account_id:
        raise RuntimeError("Configure a MetaApi token and account ID in Settings")

    account_url = f"{PROVISIONING_URL}/users/current/accounts/{quote(str(account_id), safe='')}"
    remote = _request(account_url, token)
    if not isinstance(remote, dict) or not remote.get("region"):
        raise RuntimeError("MetaApi account details did not include a region")

    region = quote(str(remote["region"]), safe="-")
    api_root = f"https://mt-client-api-v1.{region}.agiliumtrade.ai/users/current/accounts/{quote(str(account_id), safe='')}"
    info = _request(f"{api_root}/account-information", token)
    if not isinstance(info, dict):
        raise RuntimeError("MetaApi returned invalid account information")

    data = {
        "login": str(remote.get("login") or info.get("login") or account_id),
        "server": remote.get("server") or info.get("server") or str(account_id),
        "company": remote.get("broker") or remote.get("company") or info.get("broker"),
        "currency": info.get("currency") or remote.get("currency") or "USD",
        "leverage": info.get("leverage"),
        "margin_mode": info.get("marginMode"),
        "trade_mode": info.get("tradeMode"),
        "balance": info.get("balance"),
        "equity": info.get("equity"),
    }
    account = _upsert_account(session, data, source="metaapi")

    latest = None if force else session.scalar(select(func.max(Deal.time)).where(Deal.account_id == account.id))
    if latest:
        start = latest - timedelta(days=1)
    else:
        try:
            start = datetime.fromisoformat(get_setting(session, "metaapi_history_start")).replace(tzinfo=UTC)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Set a valid MetaApi history start date in Settings") from exc
    end = datetime.now(UTC)

    all_deals: list[dict] = []
    cursor = start
    while cursor < end:
        chunk_end = min(cursor + HISTORY_CHUNK, end)
        start_arg = quote(cursor.isoformat(timespec="milliseconds").replace("+00:00", "Z"), safe="")
        end_arg = quote(chunk_end.isoformat(timespec="milliseconds").replace("+00:00", "Z"), safe="")
        offset = 0
        while True:
            payload = _request(
                f"{api_root}/history-deals/time/{start_arg}/{end_arg}?limit={HISTORY_PAGE_SIZE}&offset={offset}",
                token,
            )
            page = _as_list(payload, "deals")
            all_deals.extend(_deal(deal) for deal in page)
            if len(page) < HISTORY_PAGE_SIZE:
                break
            offset += len(page)
        cursor = chunk_end

    _, added = _insert_deals(session, account, all_deals, 0, "fixed")
    positions = _as_list(_request(f"{api_root}/positions", token), "positions")
    open_infos: dict[int, OpenPositionInfo] = {}
    for position in positions:
        pid = position.get("id", position.get("positionId"))
        if pid is not None:
            open_infos[int(pid)] = OpenPositionInfo(
                sl=position.get("stopLoss"),
                tp=position.get("takeProfit"),
                floating_pnl=round(float(position.get("profit") or 0) + float(position.get("swap") or 0), 2),
            )
    touched = set(open_infos)
    touched.update(
        session.scalars(
            select(Deal.position_id).where(
                Deal.account_id == account.id, Deal.position_id.is_not(None), Deal.type.in_(("buy", "sell"))
            ).distinct()
        )
    )
    rebuilt = rebuild_positions(session, account, touched, open_infos, source="metaapi")
    account.last_sync_at = datetime.now(UTC)
    session.flush()
    return SyncResult(
        status="ok",
        folder=None,
        accounts=[AccountSync(login=data["login"], name=account.name, new_deals=added, trades_rebuilt=rebuilt)],
    )
