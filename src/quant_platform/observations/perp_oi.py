"""The ``perp-oi`` family: source profiles, requests and decoder v1 (ADR-0076 section 5.2; atom ``Q03``).

Two public REST sources, BTCUSDT perpetual open interest, kept as **separate
observations** (an aggregate is a derived view, ``Q08``):

- ``bybit-linear``: the live value from ``/v5/market/tickers`` and the 5-minute
  history from ``/v5/market/open-interest``;
- ``binance-usdm``: the live value from ``/fapi/v1/openInterest`` and the
  5-minute history from ``/futures/data/openInterestHist`` (the venue serves
  about the last 30 days only).

A polling family records **every request** as one raw line: the URL, the request
kind (``live`` or ``history``), the acquisition (``live``, ``history`` or
``backfill``), ``requested_at``, the HTTP status and the body unchanged; a
transport failure is recorded with its error. Nothing is skipped and nothing is
filled: a failed request is a failed sample, and the interval between two
samples is not observed.

Values stay as the venue states them (decimal strings, named fields, named
units). Bybit states two quantities: ``openInterest`` (since late 2026 about twice
``singleOpenInterest``, i.e. both sides) and ``singleOpenInterest``; both are kept,
neither is derived from the other. Nothing here opens a connection.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

FAMILY = "perp-oi"
KIND = "polling"
DECODER_VERSION = "perp-oi-decoder-v1"

LIVE = "live"
HISTORY = "history"
ACQUISITIONS = ("live", "history", "backfill")
BUCKET_MS = 300_000


@dataclass(frozen=True, slots=True)
class PollingProfile:
    """How one perpetual-OI source is observed."""

    source: str
    venue: str
    market: str
    instrument: str
    live_url: str
    history_endpoint: str
    history_params: tuple[tuple[str, str], ...]
    history_page_buckets: int  # the venue's maximum rows per history request
    history_served_ms: int | None  # how far back the venue serves history; None = not bounded here
    open_interest_unit: str
    value_unit: str
    live_seconds: float
    history_seconds: float
    known_limits: tuple[str, ...]
    profile_version: str

    def history_url(self, start_ms: int, end_ms: int) -> str:
        """The history request for buckets in ``[start_ms, end_ms]`` (at most one page)."""

        params = dict(self.history_params)
        params.update(startTime=str(start_ms), endTime=str(end_ms), limit=str(self.history_page_buckets))
        return f"{self.history_endpoint}?{urlencode(params)}"


PROFILES: dict[str, PollingProfile] = {
    "bybit-linear": PollingProfile(
        source="bybit-linear", venue="bybit", market="linear", instrument="BTCUSDT",
        live_url="https://api.bybit.com/v5/market/tickers?category=linear&symbol=BTCUSDT",
        history_endpoint="https://api.bybit.com/v5/market/open-interest",
        history_params=(("category", "linear"), ("symbol", "BTCUSDT"), ("intervalTime", "5min")),
        history_page_buckets=200, history_served_ms=None,
        open_interest_unit="base", value_unit="quote",
        live_seconds=60.0, history_seconds=300.0,
        known_limits=(
            "openInterest counts both sides (about 2x singleOpenInterest); singleOpenInterest is one side",
            "the live value's source_ts is the response time the venue states, not a computation time",
            "the latest history bucket can be the bucket still open; it is fetched again on the next round",
        ),
        profile_version="bybit-linear-perp-oi-v1",
    ),
    "binance-usdm": PollingProfile(
        source="binance-usdm", venue="binance", market="usdm", instrument="BTCUSDT",
        live_url="https://fapi.binance.com/fapi/v1/openInterest?symbol=BTCUSDT",
        history_endpoint="https://fapi.binance.com/futures/data/openInterestHist",
        history_params=(("symbol", "BTCUSDT"), ("period", "5m")),
        history_page_buckets=500, history_served_ms=30 * 86_400_000,
        open_interest_unit="base", value_unit="quote",
        live_seconds=60.0, history_seconds=300.0,
        known_limits=(
            "the 5-minute history is served for about the last 30 days only",
            "the latest history bucket can be the bucket still open; it is fetched again on the next round",
        ),
        profile_version="binance-usdm-perp-oi-v1",
    ),
}

# Requests stay a bucket inside the venue's history window, so a page never asks for what is not served.
HISTORY_MARGIN_MS = BUCKET_MS


def history_floor(profile: PollingProfile, now_ms: int) -> int | None:
    """The earliest bucket start this collector asks the venue for, or ``None`` when unbounded."""

    if profile.history_served_ms is None:
        return None
    return align(now_ms - profile.history_served_ms) + HISTORY_MARGIN_MS


def align(ms: int) -> int:
    """The start of the 5-minute bucket containing ``ms``."""

    return ms - ms % BUCKET_MS


def window_start(profile: PollingProfile, ms: int) -> int:
    """The start of the history bucket containing ``ms`` (the collector's per-family hook)."""

    return align(ms)


def history_pages(profile: PollingProfile, start_ms: int, end_ms: int) -> list[tuple[int, int]]:
    """Split ``[start_ms, end_ms)`` into closed request windows of at most one page of buckets each."""

    pages, t = [], align(start_ms)
    span = (profile.history_page_buckets - 1) * BUCKET_MS
    while t < end_ms:
        last = min(t + span, end_ms - 1)
        pages.append((t, last))
        t = align(last) + BUCKET_MS
    return pages


def _body(line: Mapping[str, Any]) -> Any:
    return line.get("body")


def venue_ok(profile: PollingProfile, line: Mapping[str, Any]) -> bool:
    """Whether a raw line is a successful response the decoder can read."""

    if line.get("status") != 200 or "body" not in line:
        return False
    body, kind = line["body"], line.get("request", {}).get("kind")
    if profile.venue == "bybit":
        return (isinstance(body, dict) and body.get("retCode") == 0
                and isinstance(body.get("result"), dict) and isinstance(body["result"].get("list"), list))
    if profile.venue == "binance":
        if kind == LIVE:
            return isinstance(body, dict) and "openInterest" in body
        return isinstance(body, list)
    raise ValueError(f"unknown venue: {profile.venue}")


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


def bucket_starts(profile: PollingProfile, line: Mapping[str, Any]) -> list[int]:
    """The bucket timestamps of a successful history response (for the collector's next window)."""

    if not venue_ok(profile, line) or line.get("request", {}).get("kind") != HISTORY:
        return []
    return [row["source_ts"] for row in decode(profile, line) if row["source_ts"] is not None]


def decode(profile: PollingProfile, line: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Decode one raw line into zero or more open-interest observations (decoder v1).

    A failed request decodes to nothing (see :func:`failure`); rows of another instrument are not returned.
    """

    if not venue_ok(profile, line):
        return []
    request = line["request"]
    body = line["body"]
    base = {
        "source": profile.source,
        "venue": profile.venue,
        "market": profile.market,
        "request_kind": request["kind"],
        "acquisition": request["acquisition"],
        "open_interest_unit": profile.open_interest_unit,
        "requested_at": request["requested_at"],
        "received_at": line["rx"],
        "session_id": line["session"],
        "seq": line["seq"],
        "decoder_version": DECODER_VERSION,
        "profile_version": profile.profile_version,
    }
    empty = {"single_open_interest": None, "open_interest_value": None, "open_interest_value_field": None,
             "single_open_interest_value": None, "value_unit": None, "bucket_ms": None}
    rows: list[dict[str, Any]] = []
    if profile.venue == "bybit":
        items = body["result"]["list"]
        if request["kind"] == LIVE:
            for item in items:
                if item.get("symbol") != profile.instrument:
                    continue
                rows.append(base | empty | {
                    "instrument": item["symbol"], "observation": "current",
                    "open_interest": item["openInterest"], "open_interest_field": "openInterest",
                    "single_open_interest": item.get("singleOpenInterest"),
                    "open_interest_value": item.get("openInterestValue"),
                    "open_interest_value_field": "openInterestValue" if "openInterestValue" in item else None,
                    "single_open_interest_value": item.get("singleOpenInterestValue"),
                    "value_unit": profile.value_unit if "openInterestValue" in item else None,
                    "source_ts": _int_or_none(body.get("time")), "source_ts_kind": "response_time",
                })
        else:
            symbol = body["result"].get("symbol")
            if symbol != profile.instrument:
                return []
            for item in items:
                rows.append(base | empty | {
                    "instrument": symbol, "observation": "bucket",
                    "open_interest": item["openInterest"], "open_interest_field": "openInterest",
                    "single_open_interest": item.get("singleOpenInterest"),
                    "source_ts": _int_or_none(item.get("timestamp")), "source_ts_kind": "bucket",
                    "bucket_ms": BUCKET_MS,
                })
    elif profile.venue == "binance":
        if request["kind"] == LIVE:
            if body.get("symbol") == profile.instrument:
                rows.append(base | empty | {
                    "instrument": body["symbol"], "observation": "current",
                    "open_interest": body["openInterest"], "open_interest_field": "openInterest",
                    "source_ts": _int_or_none(body.get("time")), "source_ts_kind": "stated_time",
                })
        else:
            for item in body:
                if not isinstance(item, dict) or item.get("symbol") != profile.instrument:
                    continue
                rows.append(base | empty | {
                    "instrument": item["symbol"], "observation": "bucket",
                    "open_interest": item["sumOpenInterest"], "open_interest_field": "sumOpenInterest",
                    "open_interest_value": item.get("sumOpenInterestValue"),
                    "open_interest_value_field": "sumOpenInterestValue" if "sumOpenInterestValue" in item else None,
                    "value_unit": profile.value_unit if "sumOpenInterestValue" in item else None,
                    "source_ts": _int_or_none(item.get("timestamp")), "source_ts_kind": "bucket",
                    "bucket_ms": BUCKET_MS,
                })
    return sorted(rows, key=lambda row: (row["source_ts"] is None, row["source_ts"] or 0))


def failure(profile: PollingProfile, line: Mapping[str, Any]) -> dict[str, Any] | None:
    """The failed sample a raw line records, or ``None`` for a successful response."""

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
    "ACQUISITIONS",
    "BUCKET_MS",
    "DECODER_VERSION",
    "FAMILY",
    "HISTORY",
    "KIND",
    "LIVE",
    "PROFILES",
    "PollingProfile",
    "align",
    "bucket_starts",
    "decode",
    "failure",
    "history_floor",
    "history_pages",
    "venue_ok",
    "window_start",
]
