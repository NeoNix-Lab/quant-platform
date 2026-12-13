"""The ``liquidation`` family: source profiles, message classification and decoder v1 (ADR-0076 section 5.1).

Five public WebSocket sources. A profile names what a collector connects to, what
it sends, how it keeps the link alive, which instrument it keeps and the unit of
the size each venue states. Nothing here opens a connection.

What is kept (one raw line each): liquidation data for the profile's instrument,
control messages (subscription acknowledgements) and venue errors. What is not
kept, only counted: data for other instruments (the all-market streams) and
keepalive replies. Absence of messages is never "no liquidation": Binance pushes
at most one liquidation per symbol per second (``sampled``), and no source is
claimed complete.

Values are kept as the venue states them (decimal strings, the venue's side and
unit); the decoder converts nothing.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

FAMILY = "liquidation"
DECODER_VERSION = "liquidation-decoder-v1"

DATA = "data"
CONTROL = "control"
DISCARD = "discard"
KEEPALIVE = "keepalive"
VENUE_ERROR = "venue_error"


@dataclass(frozen=True, slots=True)
class StreamProfile:
    """How one liquidation source is observed. ``subscribe`` is the literal text sent after connecting."""

    source: str
    venue: str
    market: str
    url: str
    subscribe: str | None
    keepalive: str  # "bybit-op-ping" | "okx-text-ping" | "websocket-ping"
    instruments: frozenset[str]
    size_unit: str  # the unit of the size field as the venue states it
    sampled: bool
    profile_version: str


PROFILES: dict[str, StreamProfile] = {
    "bybit-linear": StreamProfile(
        source="bybit-linear", venue="bybit", market="linear",
        url="wss://stream.bybit.com/v5/public/linear",
        subscribe='{"op":"subscribe","args":["allLiquidation.BTCUSDT"]}',
        keepalive="bybit-op-ping", instruments=frozenset({"BTCUSDT"}),
        size_unit="base", sampled=False, profile_version="bybit-linear-liquidation-v1",
    ),
    "bybit-inverse": StreamProfile(
        source="bybit-inverse", venue="bybit", market="inverse",
        url="wss://stream.bybit.com/v5/public/inverse",
        subscribe='{"op":"subscribe","args":["allLiquidation.BTCUSD"]}',
        keepalive="bybit-op-ping", instruments=frozenset({"BTCUSD"}),
        size_unit="quote", sampled=False, profile_version="bybit-inverse-liquidation-v1",
    ),
    # The legacy path wss://fstream.binance.com/ws/... delivered no message in 11 sessions on the
    # maintainer's PC (2026-12-08 to 2026-12-13); the /market path delivers (probe 2026-12-13).
    # The all-market stream also proves the feed is alive when BTCUSDT has no liquidation.
    "binance-usdm": StreamProfile(
        source="binance-usdm", venue="binance", market="usdm",
        url="wss://fstream.binance.com/market/ws/!forceOrder@arr",
        subscribe=None, keepalive="websocket-ping", instruments=frozenset({"BTCUSDT"}),
        size_unit="base", sampled=True, profile_version="binance-usdm-liquidation-v1",
    ),
    "binance-coinm": StreamProfile(
        source="binance-coinm", venue="binance", market="coinm",
        url="wss://dstream.binance.com/ws/btcusd_perp@forceOrder",
        subscribe=None, keepalive="websocket-ping", instruments=frozenset({"BTCUSD_PERP"}),
        size_unit="contracts", sampled=True, profile_version="binance-coinm-liquidation-v1",
    ),
    "okx-swap": StreamProfile(
        source="okx-swap", venue="okx", market="swap",
        url="wss://ws.okx.com/ws/v5/public",
        subscribe='{"op":"subscribe","args":[{"channel":"liquidation-orders","instType":"SWAP"}]}',
        keepalive="okx-text-ping", instruments=frozenset({"BTC-USDT-SWAP", "BTC-USD-SWAP", "BTC-USDC-SWAP"}),
        size_unit="contracts", sampled=False, profile_version="okx-swap-liquidation-v1",
    ),
}


def classify(profile: StreamProfile, text: str) -> tuple[str, dict[str, Any] | None]:
    """Classify one received text frame; return ``(kind, payload to store or None)``.

    The payload is ``{"msg": <parsed JSON>}`` for JSON frames and ``{"text": <frame>}`` otherwise.
    """

    if text == "pong":
        return KEEPALIVE, None
    try:
        body = json.loads(text)
    except ValueError:
        return CONTROL, {"text": text}
    payload = {"msg": body}
    if not isinstance(body, dict):
        return CONTROL, payload
    if profile.venue == "bybit":
        if body.get("op") in {"ping", "pong"} or body.get("ret_msg") == "pong":
            return KEEPALIVE, None
        if body.get("success") is False:
            return VENUE_ERROR, payload
        if str(body.get("topic", "")).startswith("allLiquidation."):
            rows = body.get("data") or []
            return (DATA if any(r.get("s") in profile.instruments for r in rows) else DISCARD), payload
        return CONTROL, payload
    if profile.venue == "binance":
        if body.get("e") == "forceOrder":
            return (DATA if body.get("o", {}).get("s") in profile.instruments else DISCARD), payload
        if "code" in body and "msg" in body:
            return VENUE_ERROR, payload
        return CONTROL, payload
    if profile.venue == "okx":
        if body.get("event") == "error":
            return VENUE_ERROR, payload
        if "data" in body and body.get("arg", {}).get("channel") == "liquidation-orders":
            rows = body.get("data") or []
            return (DATA if any(r.get("instId") in profile.instruments for r in rows) else DISCARD), payload
        return CONTROL, payload
    raise ValueError(f"unknown venue: {profile.venue}")


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


def decode(profile: StreamProfile, line: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Decode one raw line into zero or more liquidation observations (decoder v1).

    Only rows for the profile's instruments are returned; a control or error line yields none.
    """

    body = line.get("msg")
    if not isinstance(body, dict):
        return []
    base = {
        "source": profile.source,
        "venue": profile.venue,
        "market": profile.market,
        "received_at": line["rx"],
        "session_id": line["session"],
        "seq": line["seq"],
        "sampled": profile.sampled,
        "size_unit": profile.size_unit,
        "decoder_version": DECODER_VERSION,
        "profile_version": profile.profile_version,
    }
    rows: list[dict[str, Any]] = []
    if profile.venue == "bybit" and str(body.get("topic", "")).startswith("allLiquidation."):
        for row in body.get("data") or []:
            if row.get("s") in profile.instruments:
                rows.append(base | {
                    "instrument": row["s"], "side_as_stated": row["S"], "price": row["p"], "size": row["v"],
                    "source_ts": _int_or_none(row.get("T")), "venue_detail": None,
                })
    elif profile.venue == "binance" and body.get("e") == "forceOrder":
        order = body.get("o", {})
        if order.get("s") in profile.instruments:
            detail = {key: order[key] for key in ("ap", "X", "l", "z", "o", "f", "ps") if key in order}
            rows.append(base | {
                "instrument": order["s"], "side_as_stated": order["S"], "price": order["p"], "size": order["q"],
                "source_ts": _int_or_none(order.get("T")), "venue_detail": detail,
            })
    elif profile.venue == "okx" and body.get("arg", {}).get("channel") == "liquidation-orders":
        for row in body.get("data") or []:
            if row.get("instId") not in profile.instruments:
                continue
            for item in row.get("details") or []:
                detail = {key: item[key] for key in ("posSide", "bkLoss", "ccy") if key in item}
                rows.append(base | {
                    "instrument": row["instId"], "side_as_stated": item["side"], "price": item["bkPx"],
                    "size": item["sz"], "source_ts": _int_or_none(item.get("ts")), "venue_detail": detail,
                })
    return rows
