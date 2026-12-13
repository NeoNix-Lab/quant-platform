"""The ``option-chain`` family: source profiles, snapshots, decoder v1 and the OI delay (ADR-0076 section 5.4; ``Q04``).

Four public sources, BTC options, every 5 minutes, through the venues' bulk
endpoints (as the desktop research recorder, F3):

- ``deribit``: book summary of the options and of the futures, the index;
- ``bybit-option``: the option tickers;
- ``binance-option``: mark, ticker, index, and the open interest of every
  expiration listed by the mark response;
- ``okx-option``: tickers, option summary, open interest and mark price.

A **snapshot** is all the responses of one venue in one run. It is stored
atomically as **one raw line** with one ``snapshot_id``: the responses with their
URL, request and receive instants, HTTP status and body unchanged, and the
snapshot status: ``complete``, ``incomplete`` (a part failed) or ``failed`` (the
primary response failed, so there is no instrument to state). A failed or
incomplete snapshot is recorded as such, never as zeros.

The normalized form has **one row per instrument** the venue states in any
response of the snapshot (``listed_in`` names the responses): expiry, strike,
call/put, OI with its unit, mark IV with its unit, mark price with its unit, the
underlying or forward as stated, and the last trade price and volume (the trade
markers the OI delay measurement uses). Values stay as stated (venue numbers are
rendered as their shortest decimal text).

**OI delay.** Each profile states whether the venue's public OI is current or
delayed, as measured (section 5.4). The method ``oi-trade-lag-scan-v1``
(:func:`oi_lag_scan`) measures, over consecutive snapshots, the probability that
an instrument's OI changes ``lag`` after a trade on that instrument: a current
OI peaks at lag 0, a delayed one at its delay.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
import re
from typing import Any

FAMILY = "option-chain"
KIND = "snapshot"
DECODER_VERSION = "option-chain-decoder-v1"
SNAPSHOT_STATUSES = ("complete", "incomplete", "failed")
DELAY_METHOD = "oi-trade-lag-scan-v1"


@dataclass(frozen=True, slots=True)
class OiDelay:
    """The measured delay of a venue's public option OI (ADR-0076 section 5.4)."""

    status: str  # "current" | "delayed" | "unmeasured"
    delay_ms: int | None
    evidence: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ChainProfile:
    """How one venue's option chain is snapshotted."""

    source: str
    venue: str
    requests: tuple[tuple[str, str], ...]  # (kind, url), fetched in order
    primary: str  # the response kind that lists the instruments
    snapshot_seconds: float
    settle_currency: str
    oi_delay: OiDelay
    known_limits: tuple[str, ...]
    profile_version: str


# Measured on the desktop research cache (5-minute snapshots of these same endpoints, 2026-12-09T00:00Z to
# 2026-12-13T21:00Z, about 1390 snapshots per venue) with oi_lag_scan; reproduce with
# tools/observation_oi_delay.py --desktop-cache <options dir> --source <s> --from 2026-12-09T00:00 --to 2026-12-13T21:00.
# The desktop clock was about 5.7 s ahead of the venues: immaterial at a 5-minute resolution.
_EVIDENCE_WINDOW = {"method": DELAY_METHOD, "data": "desktop research cache, 5-minute snapshots",
                    "from": "2026-12-09T00:00Z", "to": "2026-12-13T21:00Z", "measured_on": "2026-12-13"}

_DERIBIT = "https://www.deribit.com/api/v2/public/"
_BINANCE = "https://eapi.binance.com/eapi/v1/"
_OKX = "https://www.okx.com/api/v5/"

PROFILES: dict[str, ChainProfile] = {
    "deribit": ChainProfile(
        source="deribit", venue="deribit",
        requests=(("option_summary", _DERIBIT + "get_book_summary_by_currency?currency=BTC&kind=option"),
                  ("future_summary", _DERIBIT + "get_book_summary_by_currency?currency=BTC&kind=future"),
                  ("index", _DERIBIT + "get_index_price?index_name=btc_usd")),
        primary="option_summary", snapshot_seconds=300.0, settle_currency="BTC",
        oi_delay=OiDelay("delayed", 28_800_000, _EVIDENCE_WINDOW | {
            "snapshots": 1390, "peak_lag_minutes": 480, "peak_probability": 0.577, "median_probability": 0.059,
            "lag0_probability": 0.055}),
        known_limits=(
            "the public option OI lags by 8 hours (measured): it is not the current OI",
            "OI in contracts of 1 BTC; mark price in BTC; mark IV in percent",
            "source_ts is the summary's creation_timestamp; the OI has no timestamp of its own",
        ),
        profile_version="deribit-option-chain-v1",
    ),
    "bybit-option": ChainProfile(
        source="bybit-option", venue="bybit",
        requests=(("tickers", "https://api.bybit.com/v5/market/tickers?category=option&baseCoin=BTC"),),
        primary="tickers", snapshot_seconds=300.0, settle_currency="USDT",
        oi_delay=OiDelay("current", 0, _EVIDENCE_WINDOW | {
            "snapshots": 1390, "peak_lag_minutes": 0, "peak_probability": 0.707, "median_probability": 0.345}),
        known_limits=(
            "OI in BTC; mark price in USDT; mark IV as a fraction",
            "source_ts is the response time; the OI has no timestamp of its own",
        ),
        profile_version="bybit-option-chain-v1",
    ),
    "binance-option": ChainProfile(
        source="binance-option", venue="binance",
        requests=(("mark", _BINANCE + "mark"), ("ticker", _BINANCE + "ticker"),
                  ("index", _BINANCE + "index?underlying=BTCUSDT")),
        primary="mark", snapshot_seconds=300.0, settle_currency="USDT",
        oi_delay=OiDelay("current", 0, _EVIDENCE_WINDOW | {
            "snapshots": 1389, "peak_lag_minutes": 0, "peak_probability": 0.638, "median_probability": 0.188,
            "stated_oi_lag_median_ms": 31047, "stated_oi_lag_p95_ms": 33637}),
        known_limits=(
            "the open interest is requested per expiration listed by the mark response of the same snapshot",
            "OI in contracts, with its USD value; mark price in USDT; mark IV as a fraction",
            "the mark response states no time: source_ts is null; the OI carries its own timestamp",
        ),
        profile_version="binance-option-chain-v1",
    ),
    "okx-option": ChainProfile(
        source="okx-option", venue="okx",
        requests=(("tickers", _OKX + "market/tickers?instType=OPTION&instFamily=BTC-USD"),
                  ("opt_summary", _OKX + "public/opt-summary?instFamily=BTC-USD"),
                  ("open_interest", _OKX + "public/open-interest?instType=OPTION&instFamily=BTC-USD"),
                  ("mark_price", _OKX + "public/mark-price?instType=OPTION&instFamily=BTC-USD")),
        primary="mark_price", snapshot_seconds=300.0, settle_currency="BTC",
        oi_delay=OiDelay("current", 0, _EVIDENCE_WINDOW | {
            "snapshots": 1390, "peak_lag_minutes": 0, "peak_probability": 0.688, "median_probability": 0.103,
            "stated_oi_lag_median_ms": 14742, "stated_oi_lag_p95_ms": 21322}),
        known_limits=(
            "OI in contracts, with oiCcy in BTC; mark price in BTC; mark IV (markVol) as a fraction",
            "the open-interest response also lists expired instruments: they are kept, listed_in names it",
        ),
        profile_version="okx-option-chain-v1",
    ),
}


def expand(profile: ChainProfile, kind: str, body: Any) -> list[tuple[str, str]]:
    """Requests that depend on an earlier response of the same snapshot (Binance OI per expiration)."""

    if profile.venue != "binance" or kind != "mark" or not isinstance(body, list):
        return []
    expirations = sorted({item["symbol"].split("-")[1] for item in body
                          if isinstance(item, dict) and str(item.get("symbol", "")).startswith("BTC-")
                          and len(item["symbol"].split("-")) == 4})
    return [("open_interest", f"{_BINANCE}openInterest?underlyingAsset=BTC&expiration={e}") for e in expirations]


def response_ok(profile: ChainProfile, response: Mapping[str, Any]) -> bool:
    """Whether one response of a snapshot is usable."""

    if response.get("status") != 200 or "body" not in response:
        return False
    body = response["body"]
    if profile.venue == "deribit":
        return isinstance(body, dict) and "result" in body and "error" not in body
    if profile.venue == "bybit":
        return (isinstance(body, dict) and body.get("retCode") == 0
                and isinstance(body.get("result"), dict) and isinstance(body["result"].get("list"), list))
    if profile.venue == "binance":
        return isinstance(body, dict) if response.get("kind") == "index" else isinstance(body, list)
    if profile.venue == "okx":
        return isinstance(body, dict) and body.get("code") == "0" and isinstance(body.get("data"), list)
    raise ValueError(f"unknown venue: {profile.venue}")


def snapshot_status(profile: ChainProfile, responses: Sequence[Mapping[str, Any]]) -> str:
    """``failed`` without a usable primary response, ``incomplete`` if any part failed, else ``complete``."""

    primary = [r for r in responses if r.get("kind") == profile.primary]
    if not primary or not all(response_ok(profile, r) for r in primary):
        return "failed"
    return "complete" if all(response_ok(profile, r) for r in responses) else "incomplete"


# ---------------------------------------------------------------------------------------------- decoding

_DERIBIT_RE = re.compile(r"^BTC-(?P<date>\d{1,2}[A-Z]{3}\d{2})-(?P<strike>\d+(?:\.\d+)?)-(?P<cp>[CP])(?:-(?P<settle>[A-Z]+))?$")
_NUMERIC_RE = re.compile(r"^BTC(?:-USD)?-(?P<date>\d{6})-(?P<strike>\d+(?:\.\d+)?)-(?P<cp>[CP])$")


def parse_instrument(venue: str, name: str) -> dict[str, str] | None:
    """Expiry date, strike and call/put as the instrument name states them; ``None`` if not a BTC option."""

    if venue in {"deribit", "bybit"}:
        match = _DERIBIT_RE.match(name)
        if match is None:
            return None
        expiry = datetime.strptime(match["date"].title(), "%d%b%y").date()
    else:
        match = _NUMERIC_RE.match(name)
        if match is None or (venue == "okx") != name.startswith("BTC-USD-"):
            return None
        expiry = datetime.strptime(match["date"], "%y%m%d").date()
    return {"expiry": expiry.isoformat(), "strike": match["strike"],
            "option_type": "call" if match["cp"] == "C" else "put"}


def _text(value: Any) -> str | None:
    """A stated value as text: strings unchanged, numbers as their shortest decimal text, empty as null."""

    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return repr(value)
    return str(value)


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


_EMPTY = {
    "open_interest": None, "open_interest_field": None, "open_interest_unit": None,
    "open_interest_value": None, "open_interest_value_field": None, "open_interest_value_unit": None,
    "oi_source_ts": None,
    "mark_iv": None, "mark_iv_field": None, "mark_iv_unit": None,
    "mark_price": None, "mark_price_field": None, "mark_price_unit": None,
    "underlying_price": None, "underlying_field": None, "underlying_kind": None,
    "last_price": None, "volume": None, "volume_field": None,
    "source_ts": None, "source_ts_kind": None,
}


def _items(profile: ChainProfile, response: Mapping[str, Any]) -> list[dict[str, Any]]:
    body = response["body"]
    if profile.venue == "deribit":
        return body["result"] if isinstance(body["result"], list) else []
    if profile.venue == "bybit":
        return body["result"]["list"]
    if profile.venue == "binance":
        return body if isinstance(body, list) else []
    return body["data"]


def _key(profile: ChainProfile, item: Mapping[str, Any]) -> str | None:
    return item.get({"deribit": "instrument_name", "bybit": "symbol", "binance": "symbol", "okx": "instId"}[profile.venue])


def _fields(profile: ChainProfile, kind: str, item: Mapping[str, Any], response: Mapping[str, Any]) -> dict[str, Any]:
    """The columns one response states for one instrument."""

    body = response["body"]
    if profile.venue == "deribit" and kind == "option_summary":
        return {
            "open_interest": _text(item.get("open_interest")), "open_interest_field": "open_interest",
            "open_interest_unit": "contracts",
            "mark_iv": _text(item.get("mark_iv")), "mark_iv_field": "mark_iv", "mark_iv_unit": "percent",
            "mark_price": _text(item.get("mark_price")), "mark_price_field": "mark_price", "mark_price_unit": "base",
            "underlying_price": _text(item.get("underlying_price")), "underlying_field": "underlying_price",
            "underlying_kind": "underlying",
            "last_price": _text(item.get("last")), "volume": _text(item.get("volume")), "volume_field": "volume",
            "source_ts": _int_or_none(item.get("creation_timestamp")), "source_ts_kind": "summary_time",
        }
    if profile.venue == "bybit" and kind == "tickers":
        return {
            "open_interest": _text(item.get("openInterest")), "open_interest_field": "openInterest",
            "open_interest_unit": "base",
            "mark_iv": _text(item.get("markIv")), "mark_iv_field": "markIv", "mark_iv_unit": "fraction",
            "mark_price": _text(item.get("markPrice")), "mark_price_field": "markPrice", "mark_price_unit": "quote",
            "underlying_price": _text(item.get("underlyingPrice")), "underlying_field": "underlyingPrice",
            "underlying_kind": "underlying",
            "last_price": _text(item.get("lastPrice")), "volume": _text(item.get("volume24h")),
            "volume_field": "volume24h",
            "source_ts": _int_or_none(body.get("time")), "source_ts_kind": "response_time",
        }
    if profile.venue == "binance":
        if kind == "mark":
            return {"mark_iv": _text(item.get("markIV")), "mark_iv_field": "markIV", "mark_iv_unit": "fraction",
                    "mark_price": _text(item.get("markPrice")), "mark_price_field": "markPrice",
                    "mark_price_unit": "quote"}
        if kind == "ticker":
            return {"last_price": _text(item.get("lastPrice")), "volume": _text(item.get("volume")),
                    "volume_field": "volume"}
        if kind == "open_interest":
            return {"open_interest": _text(item.get("sumOpenInterest")), "open_interest_field": "sumOpenInterest",
                    "open_interest_unit": "contracts",
                    "open_interest_value": _text(item.get("sumOpenInterestUsd")),
                    "open_interest_value_field": "sumOpenInterestUsd", "open_interest_value_unit": "quote",
                    "oi_source_ts": _int_or_none(item.get("timestamp"))}
    if profile.venue == "okx":
        if kind == "mark_price":
            return {"mark_price": _text(item.get("markPx")), "mark_price_field": "markPx", "mark_price_unit": "base",
                    "source_ts": _int_or_none(item.get("ts")), "source_ts_kind": "mark_time"}
        if kind == "opt_summary":
            return {"mark_iv": _text(item.get("markVol")), "mark_iv_field": "markVol", "mark_iv_unit": "fraction",
                    "underlying_price": _text(item.get("fwdPx")), "underlying_field": "fwdPx",
                    "underlying_kind": "forward"}
        if kind == "open_interest":
            return {"open_interest": _text(item.get("oi")), "open_interest_field": "oi",
                    "open_interest_unit": "contracts",
                    "open_interest_value": _text(item.get("oiCcy")), "open_interest_value_field": "oiCcy",
                    "open_interest_value_unit": "base", "oi_source_ts": _int_or_none(item.get("ts"))}
        if kind == "tickers":
            return {"last_price": _text(item.get("last")), "volume": _text(item.get("vol24h")),
                    "volume_field": "vol24h"}
    return {}


def _index(profile: ChainProfile, responses: Sequence[Mapping[str, Any]]) -> str | None:
    for response in responses:
        if response.get("kind") == "index" and response_ok(profile, response) and profile.venue == "binance":
            return _text(response["body"].get("indexPrice"))
    return None


def decode(profile: ChainProfile, line: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Decode one snapshot line into one row per instrument (decoder v1); a failed snapshot gives none."""

    snapshot = line.get("snapshot")
    if not isinstance(snapshot, dict) or snapshot.get("status") == "failed":
        return []
    responses = snapshot.get("responses") or []
    instruments: dict[str, dict[str, Any]] = {}
    listed: dict[str, list[str]] = {}
    for response in responses:
        if not response_ok(profile, response):
            continue
        kind = response["kind"]
        for item in _items(profile, response):
            if not isinstance(item, dict):
                continue
            name = _key(profile, item)
            if not isinstance(name, str) or parse_instrument(profile.venue, name) is None:
                continue
            row = instruments.setdefault(name, dict(_EMPTY))
            row.update({k: v for k, v in _fields(profile, kind, item, response).items()})
            if kind not in listed.setdefault(name, []):
                listed[name].append(kind)
    index = _index(profile, responses)
    rows = []
    for name in sorted(instruments):
        row = instruments[name]
        if profile.venue == "binance" and index is not None:
            row.update(underlying_price=index, underlying_field="indexPrice", underlying_kind="index")
        settle = profile.settle_currency
        if profile.venue == "bybit" and name.count("-") == 4:
            settle = name.rsplit("-", 1)[1]
        rows.append({
            "source": profile.source,
            "venue": profile.venue,
            "snapshot_id": line["snapshot_id"],
            "snapshot_status": snapshot["status"],
            "instrument": name,
            "underlying_asset": "BTC",
            **parse_instrument(profile.venue, name),
            "settle_currency": settle,
            **row,
            "oi_delay_status": profile.oi_delay.status,
            "oi_delay_ms": profile.oi_delay.delay_ms,
            "listed_in": listed[name],
            "requested_at": snapshot["started_at"],
            "received_at": line["rx"],
            "session_id": line["session"],
            "seq": line["seq"],
            "decoder_version": DECODER_VERSION,
            "profile_version": profile.profile_version,
        })
    return rows


def failure(profile: ChainProfile, line: Mapping[str, Any]) -> dict[str, Any] | None:
    """The failed sample of an incomplete or failed snapshot, or ``None`` for a complete one."""

    snapshot = line.get("snapshot") or {}
    status = snapshot.get("status")
    if status == "complete":
        return None
    parts = []
    for response in snapshot.get("responses") or []:
        if response_ok(profile, response):
            continue
        body = response.get("body")
        code = message = None
        if isinstance(body, dict):
            code = body.get("retCode", body.get("code", (body.get("error") or {}).get("code")
                                                    if isinstance(body.get("error"), dict) else None))
            message = body.get("retMsg", body.get("msg", (body.get("error") or {}).get("message")
                                                      if isinstance(body.get("error"), dict) else None))
        parts.append({"kind": response.get("kind"), "url": response.get("url"), "status": response.get("status"),
                      "error": response.get("error"),
                      "venue_code": None if code is None else str(code),
                      "venue_message": None if message is None else str(message)[:300]})
    return {
        "source": profile.source,
        "snapshot_id": line.get("snapshot_id"),
        "snapshot_status": status,
        "failed_parts": parts,
        "error": snapshot.get("error"),
        "requested_at": snapshot.get("started_at"),
        "received_at": line["rx"],
        "session_id": line["session"],
        "seq": line["seq"],
        "decoder_version": DECODER_VERSION,
        "profile_version": profile.profile_version,
    }


# ---------------------------------------------------------------------------------------------- OI delay

def oi_lag_scan(snapshots: Sequence[tuple[int, Mapping[str, tuple[Any, Any, Any]]]], *,
                lag_steps: Sequence[int], max_gap_ms: int = 600_000) -> dict[str, Any]:
    """Method ``oi-trade-lag-scan-v1``: where does an instrument's OI change after a trade on it?

    ``snapshots``: ``(received_at, {instrument: (open_interest, last_price, volume)})`` in time order,
    one per snapshot of one venue. A *trade* on an instrument in the interval between two consecutive
    snapshots is a change of its last price or an increase of its volume; an *OI change* is a change of
    its open interest. For each lag (in snapshot intervals) the result is the probability that the OI
    changes in the interval ``lag`` after an interval with a trade. Intervals longer than ``max_gap_ms``
    (a gap) count as neither. A current OI peaks at lag 0; an OI delayed by ``d`` peaks at ``d``.
    """

    def number(value: Any) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    ordered = sorted(snapshots, key=lambda item: item[0])
    oi_events: list[set[str] | None] = []
    trade_events: list[set[str] | None] = []
    steps: list[int] = []
    for (t0, a), (t1, b) in zip(ordered, ordered[1:]):
        if t1 - t0 > max_gap_ms:
            oi_events.append(None)
            trade_events.append(None)
            continue
        steps.append(t1 - t0)
        common = set(a) & set(b)
        oi_events.append({k for k in common if a[k][0] != b[k][0]})
        trade_events.append({k for k in common if a[k][1] != b[k][1] or number(b[k][2]) > number(a[k][2])})
    step_ms = sorted(steps)[len(steps) // 2] if steps else None
    lags = []
    for lag in lag_steps:
        hits = total = 0
        for i in range(lag, len(oi_events)):
            traded, changed = trade_events[i - lag], oi_events[i]
            if traded is None or changed is None:
                continue
            total += len(traded)
            hits += len(traded & changed)
        lags.append({"lag_steps": lag, "lag_ms": None if step_ms is None else lag * step_ms,
                     "probability": round(hits / total, 3) if total else None, "trades": total})
    measured = [entry for entry in lags if entry["probability"] is not None]
    peak = max(measured, key=lambda entry: entry["probability"]) if measured else None
    values = sorted(entry["probability"] for entry in measured)
    return {
        "method": DELAY_METHOD,
        "snapshots": len(ordered),
        "intervals": sum(1 for events in oi_events if events is not None),
        "step_ms": step_ms,
        "lags": lags,
        "peak": peak,
        "median_probability": values[len(values) // 2] if values else None,
    }


def stated_oi_lag(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """``received_at`` minus the OI time the venue states, over rows that state one (``None`` if none does)."""

    lags = sorted(row["received_at"] - row["oi_source_ts"] for row in rows
                  if row.get("oi_source_ts") is not None and row.get("open_interest") is not None)
    if not lags:
        return None

    def pick(q: float) -> int:
        return lags[min(len(lags) - 1, int(q * len(lags)))]

    return {"rows": len(lags), "median_ms": pick(0.5), "p95_ms": pick(0.95), "max_ms": lags[-1]}


def delay_series(rows: Sequence[Mapping[str, Any]]) -> list[tuple[int, dict[str, tuple[Any, Any, Any]]]]:
    """The :func:`oi_lag_scan` input from decoded rows of one source (one entry per snapshot)."""

    by_snapshot: dict[str, tuple[int, dict[str, tuple[Any, Any, Any]]]] = {}
    for row in rows:
        entry = by_snapshot.setdefault(row["snapshot_id"], (row["received_at"], {}))
        if row["open_interest"] is not None:
            entry[1][row["instrument"]] = (row["open_interest"], row["last_price"], row["volume"])
    return sorted(by_snapshot.values(), key=lambda item: item[0])


__all__ = [
    "ChainProfile",
    "DECODER_VERSION",
    "DELAY_METHOD",
    "FAMILY",
    "KIND",
    "OiDelay",
    "PROFILES",
    "SNAPSHOT_STATUSES",
    "decode",
    "delay_series",
    "expand",
    "failure",
    "oi_lag_scan",
    "parse_instrument",
    "response_ok",
    "snapshot_status",
    "stated_oi_lag",
]
