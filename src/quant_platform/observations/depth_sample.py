"""The ``depth-sample`` family: source profiles and decoder v1 (ADR-0076 section 5.3; atom ``Q05``).

The REST order-book snapshot of two public sources, BTCUSDT perpetual, every 10 s:

- ``bybit-linear``: ``/v5/market/orderbook`` (``limit=500``);
- ``binance-usdm``: ``/fapi/v1/depth`` (``limit=500``).

A snapshot is a **sample** of the book at one instant as the venue states it. It
is not an ``l2-book-event-v1`` event, attests no continuity between two samples,
does not enter A14f and does not stand in for the Bybit depth-200 contract
(ADR-0070). Band summaries and the pairing of the two venues are derived views
(``Q08``).

The depth is stated in the profile: 500 levels per side cover +/-0.1% of mid on
both venues (measured 2026-12-13: Bybit about 0.16%, Binance about 0.12%), at
about 4.3 KB gzip per sample. When the book is denser the span is smaller; a
view must check the span of each sample, never assume it.

Every request is one raw line (URL, ``requested_at``, HTTP status, body
unchanged); a failed request is a failed sample. Levels stay as the venue states
them (decimal strings, price in quote, size in base). Nothing here opens a
connection.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

FAMILY = "depth-sample"
KIND = "polling"
DECODER_VERSION = "depth-sample-decoder-v1"
LIVE = "live"


@dataclass(frozen=True, slots=True)
class DepthProfile:
    """How one order-book source is sampled."""

    source: str
    venue: str
    market: str
    instrument: str
    live_url: str
    depth_levels: int  # levels per side requested
    live_seconds: float
    price_unit: str
    size_unit: str
    known_limits: tuple[str, ...]
    profile_version: str
    history_endpoint: None = None  # a snapshot has no history to fetch


PROFILES: dict[str, DepthProfile] = {
    "bybit-linear": DepthProfile(
        source="bybit-linear", venue="bybit", market="linear", instrument="BTCUSDT",
        live_url="https://api.bybit.com/v5/market/orderbook?category=linear&symbol=BTCUSDT&limit=500",
        depth_levels=500, live_seconds=10.0, price_unit="quote", size_unit="base",
        known_limits=(
            "a REST snapshot, not a book event stream: no continuity between samples (ADR-0070)",
            "source_ts is result.ts, the venue's data time; cts (matching engine) and the response time are kept",
            "500 levels per side spanned about +/-0.16% of mid on 2026-12-13; the span varies with the book",
        ),
        profile_version="bybit-linear-depth-sample-v1",
    ),
    "binance-usdm": DepthProfile(
        source="binance-usdm", venue="binance", market="usdm", instrument="BTCUSDT",
        live_url="https://fapi.binance.com/fapi/v1/depth?symbol=BTCUSDT&limit=500",
        depth_levels=500, live_seconds=10.0, price_unit="quote", size_unit="base",
        known_limits=(
            "a REST snapshot, not a book event stream: no continuity between samples (ADR-0070)",
            "source_ts is T, the venue's transaction time; E (message output time) is kept",
            "500 levels per side spanned about +/-0.12% of mid on 2026-12-13; the span varies with the book",
            "the response names no symbol: the instrument is the one requested",
        ),
        profile_version="binance-usdm-depth-sample-v1",
    ),
}


def _levels(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(level, list) and len(level) >= 2 for level in value)


def venue_ok(profile: DepthProfile, line: Mapping[str, Any]) -> bool:
    """Whether a raw line is a successful snapshot the decoder can read."""

    if line.get("status") != 200 or "body" not in line:
        return False
    body = line["body"]
    if profile.venue == "bybit":
        result = body.get("result") if isinstance(body, dict) else None
        return (isinstance(body, dict) and body.get("retCode") == 0 and isinstance(result, dict)
                and _levels(result.get("b")) and _levels(result.get("a")))
    if profile.venue == "binance":
        return isinstance(body, dict) and _levels(body.get("bids")) and _levels(body.get("asks"))
    raise ValueError(f"unknown venue: {profile.venue}")


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


def _str_or_none(value: Any) -> str | None:
    return None if value is None else str(value)


def _pairs(levels: list[list[Any]]) -> list[list[str]]:
    return [[str(level[0]), str(level[1])] for level in levels]


def decode(profile: DepthProfile, line: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Decode one raw line into zero or one depth sample (decoder v1)."""

    if not venue_ok(profile, line):
        return []
    body = line["body"]
    if profile.venue == "bybit":
        result = body["result"]
        if result.get("s") != profile.instrument:
            return []
        bids, asks = _pairs(result["b"]), _pairs(result["a"])
        source_ts, source_ts_kind = _int_or_none(result.get("ts")), "snapshot_time"
        update_id, venue_seq = _str_or_none(result.get("u")), _str_or_none(result.get("seq"))
        times = {"ts": result.get("ts"), "cts": result.get("cts"), "time": body.get("time")}
    else:
        bids, asks = _pairs(body["bids"]), _pairs(body["asks"])
        source_ts, source_ts_kind = _int_or_none(body.get("T")), "transaction_time"
        update_id, venue_seq = _str_or_none(body.get("lastUpdateId")), None
        times = {"T": body.get("T"), "E": body.get("E")}
    request = line["request"]
    return [{
        "source": profile.source,
        "venue": profile.venue,
        "market": profile.market,
        "instrument": profile.instrument,
        "request_kind": request["kind"],
        "acquisition": request["acquisition"],
        "observation": "sample",
        "depth_requested": profile.depth_levels,
        "bid_levels": len(bids),
        "ask_levels": len(asks),
        "best_bid": bids[0][0] if bids else None,
        "best_ask": asks[0][0] if asks else None,
        "bids": bids,
        "asks": asks,
        "price_unit": profile.price_unit,
        "size_unit": profile.size_unit,
        "venue_update_id": update_id,
        "venue_seq": venue_seq,
        "source_ts": source_ts,
        "source_ts_kind": source_ts_kind,
        "requested_at": request["requested_at"],
        "received_at": line["rx"],
        "session_id": line["session"],
        "seq": line["seq"],
        "decoder_version": DECODER_VERSION,
        "profile_version": profile.profile_version,
        "venue_detail": {"times": {k: v for k, v in times.items() if v is not None}},
    }]


def failure(profile: DepthProfile, line: Mapping[str, Any]) -> dict[str, Any] | None:
    """The failed sample a raw line records, or ``None`` for a successful snapshot."""

    if venue_ok(profile, line):
        return None
    request = line.get("request", {})
    body = line.get("body")
    venue_code = venue_message = None
    if isinstance(body, dict):
        if profile.venue == "bybit":
            venue_code, venue_message = body.get("retCode"), body.get("retMsg")
        else:
            venue_code, venue_message = body.get("code"), body.get("msg")
    return {
        "source": profile.source,
        "request_kind": request.get("kind"),
        "acquisition": request.get("acquisition"),
        "window": request.get("window"),
        "requested_at": request.get("requested_at"),
        "received_at": line["rx"],
        "status": line.get("status"),
        "error": line.get("error"),
        "venue_code": None if venue_code is None else str(venue_code),
        "venue_message": None if venue_message is None else str(venue_message)[:300],
        "session_id": line["session"],
        "seq": line["seq"],
        "decoder_version": DECODER_VERSION,
        "profile_version": profile.profile_version,
    }


__all__ = [
    "DECODER_VERSION",
    "DepthProfile",
    "FAMILY",
    "KIND",
    "LIVE",
    "PROFILES",
    "decode",
    "failure",
    "venue_ok",
]
