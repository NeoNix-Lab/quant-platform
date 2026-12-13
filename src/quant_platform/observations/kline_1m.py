"""The ``kline-1m`` family: source profile and decoder v1 (ADR-0076 section 5.5; atom ``Q06``).

One public REST source: ``bybit-linear`` BTCUSDT 1-minute candles from
``/v5/market/kline`` (``interval=1``, up to 1000 candles per request).

A REST kline is an **observation of the venue's candle**, labelled
``venue_candle``: it is not a bar derived from canonical trades, never replaces
or is merged with trade-derived bars, and a 1-minute candle is never synthesized
from coarser candles.

The collector polls the history endpoint every minute from the latest candle it
received. That candle can be the one still open, so it is asked for again: a
candle can be observed open and then closed, each its own observation.
Whether a candle was closed is judged against the **venue's** response time
(``closed_at_response``), never the local clock. An explicit backfill fetches
older candles page by page (``acquisition: backfill``).

Every request is one raw line (URL, window, ``requested_at``, HTTP status, body
unchanged); a failed request is a failed sample. Values stay as stated (decimal
strings: price in quote, volume in base, turnover in quote). Nothing here opens
a connection.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

FAMILY = "kline-1m"
KIND = "polling"
DECODER_VERSION = "kline-1m-decoder-v1"
HISTORY = "history"
INTERVAL_MS = 60_000


@dataclass(frozen=True, slots=True)
class KlineProfile:
    """How one venue's 1-minute candles are observed."""

    source: str
    venue: str
    market: str
    instrument: str
    history_endpoint: str
    history_params: tuple[tuple[str, str], ...]
    history_page_buckets: int
    history_served_ms: int | None
    history_seconds: float
    price_unit: str
    volume_unit: str
    turnover_unit: str
    known_limits: tuple[str, ...]
    profile_version: str
    live_url: None = None  # the candles are read from the history endpoint only
    live_seconds: None = None

    def history_url(self, start_ms: int, end_ms: int) -> str:
        """The request for candles opening in ``[start_ms, end_ms]`` (at most one page)."""

        params = dict(self.history_params)
        params.update(start=str(start_ms), end=str(end_ms), limit=str(self.history_page_buckets))
        return f"{self.history_endpoint}?{urlencode(params)}"


PROFILES: dict[str, KlineProfile] = {
    "bybit-linear": KlineProfile(
        source="bybit-linear", venue="bybit", market="linear", instrument="BTCUSDT",
        history_endpoint="https://api.bybit.com/v5/market/kline",
        history_params=(("category", "linear"), ("symbol", "BTCUSDT"), ("interval", "1")),
        history_page_buckets=1000, history_served_ms=None, history_seconds=60.0,
        price_unit="quote", volume_unit="base", turnover_unit="quote",
        known_limits=(
            "a venue REST candle, not a bar derived from canonical trades; never merged with trade-derived bars",
            "the newest candle of a response can be still open: closed_at_response uses the venue's response time",
            "the venue returns candles newest first; the decoder orders them by open time",
        ),
        profile_version="bybit-linear-kline-1m-v1",
    ),
}


def window_start(profile: KlineProfile, ms: int) -> int:
    """The open time of the candle containing ``ms``."""

    return ms - ms % INTERVAL_MS


def history_floor(profile: KlineProfile, now_ms: int) -> int | None:
    """The earliest candle this collector asks the venue for, or ``None`` when unbounded."""

    if profile.history_served_ms is None:
        return None
    return window_start(profile, now_ms - profile.history_served_ms) + INTERVAL_MS


def history_pages(profile: KlineProfile, start_ms: int, end_ms: int) -> list[tuple[int, int]]:
    """Split ``[start_ms, end_ms)`` into closed request windows of at most one page of candles each."""

    pages, t = [], window_start(profile, start_ms)
    span = (profile.history_page_buckets - 1) * INTERVAL_MS
    while t < end_ms:
        last = min(t + span, end_ms - 1)
        pages.append((t, last))
        t = window_start(profile, last) + INTERVAL_MS
    return pages


def venue_ok(profile: KlineProfile, line: Mapping[str, Any]) -> bool:
    """Whether a raw line is a successful response the decoder can read."""

    if line.get("status") != 200 or "body" not in line:
        return False
    body = line["body"]
    result = body.get("result") if isinstance(body, dict) else None
    return (isinstance(body, dict) and body.get("retCode") == 0 and isinstance(result, dict)
            and isinstance(result.get("list"), list)
            and all(isinstance(row, list) and len(row) >= 7 for row in result["list"]))


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


def decode(profile: KlineProfile, line: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Decode one raw line into the venue candles it states (decoder v1), oldest first."""

    if not venue_ok(profile, line):
        return []
    body = line["body"]
    result = body["result"]
    if result.get("symbol") != profile.instrument:
        return []
    request = line["request"]
    response_time = _int_or_none(body.get("time"))
    rows = []
    for item in result["list"]:
        open_time = int(item[0])
        rows.append({
            "source": profile.source,
            "venue": profile.venue,
            "market": profile.market,
            "instrument": result["symbol"],
            "request_kind": request["kind"],
            "acquisition": request["acquisition"],
            "observation": "venue_candle",
            "interval": "1m",
            "interval_ms": INTERVAL_MS,
            "open": item[1],
            "high": item[2],
            "low": item[3],
            "close": item[4],
            "volume": item[5],
            "turnover": item[6],
            "price_unit": profile.price_unit,
            "volume_unit": profile.volume_unit,
            "turnover_unit": profile.turnover_unit,
            "closed_at_response": None if response_time is None else open_time + INTERVAL_MS <= response_time,
            "response_time": response_time,
            "source_ts": open_time,
            "source_ts_kind": "candle_open_time",
            "requested_at": request["requested_at"],
            "received_at": line["rx"],
            "session_id": line["session"],
            "seq": line["seq"],
            "decoder_version": DECODER_VERSION,
            "profile_version": profile.profile_version,
        })
    return sorted(rows, key=lambda row: row["source_ts"])


def bucket_starts(profile: KlineProfile, line: Mapping[str, Any]) -> list[int]:
    """The candle open times of a successful response (for the collector's next window)."""

    return [row["source_ts"] for row in decode(profile, line)]


def failure(profile: KlineProfile, line: Mapping[str, Any]) -> dict[str, Any] | None:
    """The failed sample a raw line records, or ``None`` for a successful response."""

    if venue_ok(profile, line):
        return None
    request = line.get("request", {})
    body = line.get("body")
    venue_code = venue_message = None
    if isinstance(body, dict):
        venue_code, venue_message = body.get("retCode"), body.get("retMsg")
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
    "FAMILY",
    "HISTORY",
    "INTERVAL_MS",
    "KIND",
    "KlineProfile",
    "PROFILES",
    "bucket_starts",
    "decode",
    "failure",
    "history_floor",
    "history_pages",
    "venue_ok",
    "window_start",
]
