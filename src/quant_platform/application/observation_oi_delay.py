"""Measure the delay of a venue's public option OI (ADR-0076 section 5.4; atom ``Q04``).

Method ``oi-trade-lag-scan-v1`` (:func:`quant_platform.observations.option_chain.oi_lag_scan`) over
consecutive snapshots of one venue, read either from the observational tier (through the read-only
reader) or, read-only, from a desktop research cache of the same endpoints (gzip JSON files, one per
venue and run, each holding the responses with URL, request and receive times, status and body).
Nothing is written: the result is evidence for the venue's profile.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
from typing import Any

from quant_platform.observations import option_chain
from quant_platform.observations.reader import MAX_LIMIT, ObservationReader

# lags in snapshot intervals: every interval up to 1 h, then every 30 min up to 12 h
DEFAULT_LAG_STEPS: tuple[int, ...] = tuple(range(0, 13)) + tuple(range(18, 145, 6))
DESKTOP_VENUES = {"deribit": "deribit", "bybit-option": "bybit", "binance-option": "binance", "okx-option": "okx"}


def _kind_of(profile: option_chain.ChainProfile, url: str) -> str | None:
    for kind, known in profile.requests:
        if url == known:
            return kind
    if profile.venue == "binance" and "/openInterest?" in url:
        return "open_interest"
    return None


def desktop_snapshot_line(profile: option_chain.ChainProfile, document: dict[str, Any], *, name: str,
                          number: int) -> dict[str, Any] | None:
    """One desktop-cache run document as a snapshot line the decoder reads (``None`` if it has no response)."""

    responses = []
    for entry in document.get("responses") or []:
        kind = _kind_of(profile, str(entry.get("url", "")))
        if kind is None:
            continue
        response = {"kind": kind, "url": entry["url"], "requested_at": entry.get("requested_ms"),
                    "received_at": entry.get("received_ms"), "status": entry.get("status")}
        if "body" in entry:
            response["body"] = entry["body"]
        if "error" in entry:
            response["error"] = entry["error"]
        responses.append(response)
    received = [r["received_at"] for r in responses if isinstance(r.get("received_at"), int)]
    if not received:
        return None
    started = [r["requested_at"] for r in responses if isinstance(r.get("requested_at"), int)]
    status = option_chain.snapshot_status(profile, responses)
    return {"rx": max(received), "session": "desktop-cache", "seq": number, "snapshot_id": name,
            "snapshot": {"started_at": min(started) if started else max(received), "status": status,
                         "responses": responses}}


def desktop_rows(cache_dir: Path, source: str, *, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    """Decoded rows from a desktop cache directory ``<cache>/options/<venue>/BTC/dt=*/<HHMMSSZ>.json.gz``."""

    profile = option_chain.PROFILES[source]
    venue_dir = Path(cache_dir) / DESKTOP_VENUES[source] / "BTC"
    rows = []
    for number, path in enumerate(sorted(venue_dir.glob("dt=*/*.json.gz")), start=1):
        day = path.parent.name[3:]
        stamp = datetime.strptime(f"{day} {path.name[:6]}", "%Y-%m-%d %H%M%S").replace(tzinfo=timezone.utc)
        at = int(stamp.timestamp() * 1000)
        if not start_ms <= at < end_ms:
            continue
        document = json.loads(gzip.decompress(path.read_bytes()))
        line = desktop_snapshot_line(profile, document, name=f"{day}/{path.name}", number=number)
        if line is not None:
            rows.extend(option_chain.decode(profile, line))
    return rows


def tier_rows(root: Path, source: str, *, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    """Decoded rows from the observational tier (sealed hours, read-only)."""

    reader = ObservationReader(root)
    rows: list[dict[str, Any]] = []
    after = None
    while True:
        page = reader.query(family="option-chain", sources=[source], axis="received_at", start=start_ms,
                            end=end_ms, limit=MAX_LIMIT, after=after)
        rows.extend(page["rows"])
        if page["complete"]:
            break
        after = page["cursor"]
    return rows


def measure(rows: Sequence[dict[str, Any]], *, lag_steps: Sequence[int] = DEFAULT_LAG_STEPS) -> dict[str, Any]:
    """The lag scan over the rows' snapshots, and the stated OI time lag where the venue states one."""

    scan = option_chain.oi_lag_scan(option_chain.delay_series(rows), lag_steps=lag_steps)
    return scan | {"stated_oi_lag": option_chain.stated_oi_lag(rows)}


__all__ = ["DEFAULT_LAG_STEPS", "desktop_rows", "desktop_snapshot_line", "measure", "tier_rows"]
