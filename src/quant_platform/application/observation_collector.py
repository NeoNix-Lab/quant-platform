"""Supervised collectors of the observational families (ADR-0076 section 8; atoms ``Q02``, ``Q03``).

One asyncio task per source, through the ``Q01`` store. The interval between two
sessions is a gap: nothing is stored or invented for it.

- **Stream families** (``liquidation``): each task loops: check the storage
  pressure, start a session, connect, send the profile's subscription, then store
  every kept frame until the connection ends; the session ends with its reason
  and counts, and the task reconnects after a backoff (1 s doubling to 60 s,
  reset by a kept frame).
- **Polling families** (``perp-oi``, ``depth-sample``, ``kline-1m``): a session
  is one run of the polling loop. Every request is stored as one raw line,
  failed or not (a failed request is a failed sample, not a reason to end the
  session). A family with history (``perp-oi``, ``kline-1m``) fetches the recent
  history at start from ``startup_history_seconds`` ago, then from the latest
  bucket received, and an explicit backfill (``backfill_from_ms``) once, page by
  page, marked ``backfill``. A family with a live request (``perp-oi``,
  ``depth-sample``) polls it at its cadence.
- **Snapshot families** (``option-chain``): every ``snapshot_seconds`` the
  requests of one venue are made in order (a response may add requests, e.g.
  Binance OI per expiration) and stored **together as one raw line** with one
  ``snapshot_id`` and its status (``complete``, ``incomplete``, ``failed``).

Network access is injected (``connect``, ``fetch``); the defaults open a real
WebSocket and a real HTTPS request.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from quant_platform.application.observation_normalize import normalize_pending
from quant_platform.application.observation_pressure import observation_pressure_reading
from quant_platform.observations import depth_sample, kline_1m, liquidation, option_chain, perp_oi
from quant_platform.observations.pressure_gate import PressureReading
from quant_platform.observations.store import SourceStore
from quant_platform.operations.capacity import StorageRoot
from quant_platform.operations.pressure import PressurePolicyDefinition

FAMILY_PROFILES: Mapping[str, Mapping[str, Any]] = {
    "liquidation": liquidation.PROFILES, "perp-oi": perp_oi.PROFILES, "depth-sample": depth_sample.PROFILES,
    "kline-1m": kline_1m.PROFILES, "option-chain": option_chain.PROFILES,
}
FAMILY_KINDS: Mapping[str, str] = {
    "liquidation": "stream", "perp-oi": "polling", "depth-sample": "polling", "kline-1m": "polling",
    "option-chain": "snapshot",
}
# The decoder module of each polling family: venue_ok and decode; with history also
# window_start, history_floor, history_pages and bucket_starts.
POLLING_MODULES: Mapping[str, Any] = {"perp-oi": perp_oi, "depth-sample": depth_sample, "kline-1m": kline_1m}

Connect = Callable[[str], Any]  # returns an async context manager yielding send/recv/ping
# Returns (HTTP status or None, body bytes or None, transport error or None); never raises for HTTP errors.
Fetch = Callable[[str], Awaitable[tuple[int | None, bytes | None, str | None]]]

USER_AGENT = "quant-platform-observations/1"
MAX_BODY_BYTES = 8 * 1024 * 1024
TEXT_KEPT_CHARS = 4000


class SourceRefusedError(RuntimeError):
    """The venue answered with an error frame (bad subscription, refused request)."""


@dataclass(slots=True)
class CollectorTuning:
    keepalive_seconds: float = 20.0
    poll_seconds: float = 5.0
    pressure_check_seconds: float = 60.0
    backoff_initial_seconds: float = 1.0
    backoff_max_seconds: float = 60.0
    pressure_retry_seconds: float = 60.0
    # Polling families: None = the profile's cadence.
    live_seconds: float | None = None
    history_seconds: float | None = None
    startup_history_seconds: float = 7200.0
    backfill_pause_seconds: float = 0.25
    # Snapshot families: None = the profile's cadence.
    snapshot_seconds: float | None = None
    request_pause_seconds: float = 0.2


@dataclass(slots=True)
class SessionCounts:
    received: int = 0
    kept: int = 0
    discarded: int = 0
    keepalive: int = 0
    by_kind: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, int]:
        return {"received": self.received, "kept": self.kept, "discarded": self.discarded, "keepalive": self.keepalive}


def default_connect(url: str) -> Any:
    import websockets  # optional at import time, like the live trades adapter

    return websockets.connect(url, ping_interval=None, open_timeout=20, close_timeout=5, max_size=2**22)


def _http_get(url: str, timeout: float) -> tuple[int | None, bytes | None, str | None]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read(MAX_BODY_BYTES), None
    except urllib.error.HTTPError as error:
        try:
            body = error.read(MAX_BODY_BYTES)
        except OSError:
            body = None
        return error.code, body, None
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as error:
        return None, None, f"{type(error).__name__}: {error}"[:300]


async def default_fetch(url: str) -> tuple[int | None, bytes | None, str | None]:
    return await asyncio.to_thread(_http_get, url, 20.0)


def _utc_ms() -> int:
    return time.time_ns() // 1_000_000


def host_clock_state() -> dict[str, Any]:
    """The host clock synchronization state as the OS reports it (``None`` when unknown)."""

    if not sys.platform.startswith("linux"):
        return {"synchronized": None, "method": "unavailable"}
    try:
        result = subprocess.run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {"synchronized": None, "method": "timedatectl-unavailable"}
    value = result.stdout.strip()
    return {"synchronized": {"yes": True, "no": False}.get(value), "method": "timedatectl"}


def _is_disconnect(exc: BaseException) -> bool:
    return isinstance(exc, (OSError, TimeoutError, asyncio.TimeoutError, EOFError)) or any(
        cls.__name__ in {"ConnectionClosed", "ConnectionClosedError", "ConnectionClosedOK", "InvalidHandshake",
                         "InvalidStatus", "InvalidURI"}
        for cls in type(exc).__mro__
    )


async def _wait_or_stop(stop: asyncio.Event, seconds: float) -> None:
    if seconds <= 0:
        await asyncio.sleep(0)
        return
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


async def _keepalive(ws: Any, profile: liquidation.StreamProfile) -> None:
    if profile.keepalive == "bybit-op-ping":
        await ws.send('{"op":"ping"}')
    elif profile.keepalive == "okx-text-ping":
        await ws.send("ping")
    else:
        await ws.ping()


async def run_stream_source(
    store: SourceStore,
    profile: liquidation.StreamProfile,
    *,
    stop: asyncio.Event,
    pressure: Callable[[], PressureReading],
    connect: Connect = default_connect,
    clock_state: Callable[[], Mapping[str, Any]] = host_clock_state,
    tuning: CollectorTuning | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    on_session_end: Callable[[str, Mapping[str, Any]], Awaitable[None] | None] | None = None,
) -> None:
    """Collect one source until ``stop`` is set. ``store`` must be open."""

    tuning = tuning or CollectorTuning()
    backoff = tuning.backoff_initial_seconds
    while not stop.is_set():
        store.seal_due()
        if not store.apply_pressure(pressure()):
            await _wait_or_stop(stop, tuning.pressure_retry_seconds)
            continue
        store.start_session(clock_state(), detail={"url": profile.url, "profile_version": profile.profile_version})
        counts = SessionCounts()
        reason, detail = "clean_stop", {}
        try:
            async with connect(profile.url) as ws:
                if profile.subscribe is not None:
                    await ws.send(profile.subscribe)
                last_keepalive = last_pressure = monotonic()
                while not stop.is_set():
                    now = monotonic()
                    if now - last_pressure >= tuning.pressure_check_seconds:
                        last_pressure = now
                        if not store.apply_pressure(pressure()):
                            reason = None  # the store ended the session as "pressure"
                            break
                    if now - last_keepalive >= tuning.keepalive_seconds:
                        await _keepalive(ws, profile)
                        last_keepalive = now
                    store.seal_due()
                    try:
                        frame = await asyncio.wait_for(ws.recv(), timeout=tuning.poll_seconds)
                    except asyncio.TimeoutError:
                        continue  # a quiet feed is not an interruption; the keepalive tests the link
                    if isinstance(frame, bytes):
                        frame = frame.decode("utf-8", "replace")
                    counts.received += 1
                    kind, payload = liquidation.classify(profile, frame)
                    counts.by_kind[kind] = counts.by_kind.get(kind, 0) + 1
                    if kind == liquidation.KEEPALIVE:
                        counts.keepalive += 1
                        continue
                    if kind == liquidation.DISCARD:
                        counts.discarded += 1
                        continue
                    store.append(payload)
                    counts.kept += 1
                    if kind == liquidation.VENUE_ERROR:
                        raise SourceRefusedError("the venue answered with an error frame")
                    if kind == liquidation.DATA:
                        backoff = tuning.backoff_initial_seconds
        except asyncio.CancelledError:
            if store.session_id is not None:
                store.end_session("clean_stop", detail=counts.as_dict() | {"cancelled": True})
            raise
        except SourceRefusedError as exc:
            reason, detail = "source_refused", {"error": str(exc)}
        except Exception as exc:  # any other failure ends the session; the loop reconnects
            reason = "disconnect" if _is_disconnect(exc) else "error"
            detail = {"error": f"{type(exc).__name__}: {exc}"[:300]}
        if reason is not None and store.session_id is not None:
            store.end_session(reason, detail=counts.as_dict() | detail)
        if on_session_end is not None:
            result = on_session_end(reason or "pressure", counts.as_dict())
            if asyncio.iscoroutine(result):
                await result
        if stop.is_set():
            break
        if reason != "clean_stop":
            await _wait_or_stop(stop, backoff)
            backoff = min(backoff * 2, tuning.backoff_max_seconds)


@dataclass(slots=True)
class PollingCounts:
    requests: int = 0
    ok: int = 0
    failed: int = 0
    rows: int = 0

    def as_dict(self) -> dict[str, int]:
        return {"requests": self.requests, "ok": self.ok, "failed": self.failed, "rows": self.rows}


async def _poll_once(store: SourceStore, profile: Any, fetch: Fetch, counts: PollingCounts, *,
                     kind: str, acquisition: str, url: str, window: list[int] | None,
                     clock_ms: Callable[[], int], module: Any = perp_oi) -> dict[str, Any]:
    """One request, stored as one raw line whatever its outcome; return the stored payload."""

    requested_at = clock_ms()
    status, body, error = await fetch(url)
    received_at = clock_ms()
    payload: dict[str, Any] = {
        "request": {"kind": kind, "acquisition": acquisition, "url": url, "requested_at": requested_at,
                    "window": window},
        "status": status,
    }
    if body is not None:
        text = body.decode("utf-8", "replace")
        try:
            payload["body"] = json.loads(text)
        except ValueError:
            payload["text"] = text[:TEXT_KEPT_CHARS]
    if error is not None:
        payload["error"] = error
    ref = store.append(payload, rx_ms=received_at)
    line = payload | {"rx": ref.rx, "session": ref.session_id, "seq": ref.seq}
    counts.requests += 1
    if module.venue_ok(profile, line):
        counts.ok += 1
        counts.rows += len(module.decode(profile, line))
    else:
        counts.failed += 1
    return line


async def _poll_history(store: SourceStore, profile: Any, fetch: Fetch, counts: PollingCounts, *,
                        start_ms: int, end_ms: int, acquisition: str, stop: asyncio.Event, pause: float,
                        clock_ms: Callable[[], int], module: Any = perp_oi) -> int | None:
    """Fetch ``[start_ms, end_ms)`` page by page; return the latest bucket received, stop at the first failure."""

    latest = None
    for first, last in module.history_pages(profile, start_ms, end_ms):
        if stop.is_set():
            break
        store.seal_due()
        line = await _poll_once(store, profile, fetch, counts, kind="history", acquisition=acquisition,
                                url=profile.history_url(first, last), window=[first, last], clock_ms=clock_ms,
                                module=module)
        if not module.venue_ok(profile, line):
            break  # recorded as a failed sample; the next round asks again from the same bucket
        buckets = module.bucket_starts(profile, line)
        if buckets:
            latest = max(buckets) if latest is None else max(latest, max(buckets))
        if pause > 0:
            await _wait_or_stop(stop, pause)
    return latest


async def run_polling_source(
    store: SourceStore,
    profile: Any,
    *,
    stop: asyncio.Event,
    pressure: Callable[[], PressureReading],
    fetch: Fetch = default_fetch,
    clock_state: Callable[[], Mapping[str, Any]] = host_clock_state,
    tuning: CollectorTuning | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    clock_ms: Callable[[], int] = _utc_ms,
    backfill_from_ms: int | None = None,
) -> None:
    """Poll one source until ``stop`` is set. ``store`` must be open.

    The decoder is the polling module of ``store.family``. For a family with history, the latest history bucket is asked for again on the next round (it may be the bucket
    still open), so a bucket can be observed more than once; each is its own observation.
    """

    tuning = tuning or CollectorTuning()
    module = POLLING_MODULES[store.family]
    has_history = getattr(profile, "history_endpoint", None) is not None
    if backfill_from_ms is not None and not has_history:
        raise ValueError(f"{store.family}/{profile.source} has no history to backfill")
    has_live = getattr(profile, "live_url", None) is not None
    live_every = (tuning.live_seconds if tuning.live_seconds is not None else profile.live_seconds) \
        if has_live else None
    history_every = (tuning.history_seconds if tuning.history_seconds is not None else profile.history_seconds) \
        if has_history else None
    backoff = tuning.backoff_initial_seconds
    pending_backfill = backfill_from_ms
    while not stop.is_set():
        store.seal_due()
        if not store.apply_pressure(pressure()):
            await _wait_or_stop(stop, tuning.pressure_retry_seconds)
            continue
        store.start_session(clock_state(), detail={
            "live_url": profile.live_url, "history_endpoint": getattr(profile, "history_endpoint", None),
            "profile_version": profile.profile_version,
        })
        counts = PollingCounts()
        reason, detail = "clean_stop", {}
        try:
            now = clock_ms()
            history_from = None
            if has_history:
                floor = module.history_floor(profile, now)
                history_from = module.window_start(profile, now - int(tuning.startup_history_seconds * 1000))
                if floor is not None:
                    history_from = max(history_from, floor)
            if pending_backfill is not None:
                start = pending_backfill if floor is None else max(pending_backfill, floor)
                if start < history_from:
                    await _poll_history(store, profile, fetch, counts, start_ms=start, end_ms=history_from,
                                        acquisition="backfill", stop=stop, pause=tuning.backfill_pause_seconds,
                                        clock_ms=clock_ms, module=module)
                pending_backfill = None  # once per process; a failed page is recorded, not retried here
            next_live = next_history = last_pressure = monotonic()
            if not has_history:
                next_history = float("inf")
            if not has_live:
                next_live = float("inf")
            while not stop.is_set():
                tick = monotonic()
                if tick - last_pressure >= tuning.pressure_check_seconds:
                    last_pressure = tick
                    if not store.apply_pressure(pressure()):
                        reason = None  # the store ended the session as "pressure"
                        break
                store.seal_due()
                if tick >= next_live:
                    next_live = tick + live_every
                    await _poll_once(store, profile, fetch, counts, kind="live", acquisition="live",
                                     url=profile.live_url, window=None, clock_ms=clock_ms, module=module)
                if tick >= next_history:
                    next_history = tick + history_every
                    latest = await _poll_history(store, profile, fetch, counts, start_ms=history_from,
                                                 end_ms=clock_ms() + 1, acquisition="history", stop=stop,
                                                 pause=0, clock_ms=clock_ms, module=module)
                    if latest is not None:
                        history_from = max(history_from, latest)
                if counts.ok:
                    backoff = tuning.backoff_initial_seconds
                await _wait_or_stop(stop, max(0.0, min(next_live, next_history) - monotonic()))
        except asyncio.CancelledError:
            if store.session_id is not None:
                store.end_session("clean_stop", detail=counts.as_dict() | {"cancelled": True})
            raise
        except Exception as exc:  # an unexpected failure ends the session; the loop starts a new one
            reason, detail = "error", {"error": f"{type(exc).__name__}: {exc}"[:300]}
        if reason is not None and store.session_id is not None:
            store.end_session(reason, detail=counts.as_dict() | detail)
        if stop.is_set():
            break
        if reason != "clean_stop":
            await _wait_or_stop(stop, backoff)
            backoff = min(backoff * 2, tuning.backoff_max_seconds)


@dataclass(slots=True)
class SnapshotCounts:
    snapshots: int = 0
    complete: int = 0
    incomplete: int = 0
    failed: int = 0
    requests: int = 0
    rows: int = 0

    def as_dict(self) -> dict[str, int]:
        return {"snapshots": self.snapshots, "complete": self.complete, "incomplete": self.incomplete,
                "failed": self.failed, "requests": self.requests, "rows": self.rows}


async def _fetch_response(fetch: Fetch, kind: str, url: str, clock_ms: Callable[[], int]) -> dict[str, Any]:
    requested_at = clock_ms()
    status, body, error = await fetch(url)
    response: dict[str, Any] = {"kind": kind, "url": url, "requested_at": requested_at,
                                "received_at": clock_ms(), "status": status}
    if body is not None:
        text = body.decode("utf-8", "replace")
        try:
            response["body"] = json.loads(text)
        except ValueError:
            response["text"] = text[:TEXT_KEPT_CHARS]
    if error is not None:
        response["error"] = error
    return response


async def take_snapshot(store: SourceStore, profile: option_chain.ChainProfile, fetch: Fetch, counts: SnapshotCounts,
                        *, stop: asyncio.Event, pause: float, clock_ms: Callable[[], int]) -> dict[str, Any]:
    """Make every request of one venue's snapshot and store them as one raw line; return the stored line.

    A stop request lets the snapshot finish (a few seconds): it stays atomic. A cancellation loses it.
    """

    started_at = clock_ms()
    pending = list(profile.requests)
    responses: list[dict[str, Any]] = []
    error = None
    try:
        while pending:
            kind, url = pending.pop(0)
            response = await _fetch_response(fetch, kind, url, clock_ms)
            responses.append(response)
            counts.requests += 1
            if option_chain.response_ok(profile, response):
                pending.extend(option_chain.expand(profile, kind, response["body"]))
            if pending and pause > 0 and not stop.is_set():
                await asyncio.sleep(pause)
    except Exception as exc:  # a bug in one venue's snapshot is recorded in it, not raised past it
        error = f"{type(exc).__name__}: {exc}"[:300]
    status = "failed" if error is not None else option_chain.snapshot_status(profile, responses)
    store.seal_due()
    counts.snapshots += 1
    snapshot_id = f"{store.session_id}-{counts.snapshots:06d}"
    payload = {"snapshot_id": snapshot_id,
               "snapshot": {"started_at": started_at, "finished_at": clock_ms(), "status": status,
                            "requests": len(responses), "error": error, "responses": responses}}
    ref = store.append(payload, rx_ms=payload["snapshot"]["finished_at"])
    setattr(counts, status, getattr(counts, status) + 1)
    line = payload | {"rx": ref.rx, "session": ref.session_id, "seq": ref.seq}
    counts.rows += len(option_chain.decode(profile, line))
    return line


async def run_snapshot_source(
    store: SourceStore,
    profile: option_chain.ChainProfile,
    *,
    stop: asyncio.Event,
    pressure: Callable[[], PressureReading],
    fetch: Fetch = default_fetch,
    clock_state: Callable[[], Mapping[str, Any]] = host_clock_state,
    tuning: CollectorTuning | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    clock_ms: Callable[[], int] = _utc_ms,
) -> None:
    """Snapshot one venue every ``snapshot_seconds`` until ``stop`` is set. ``store`` must be open.

    The disk pressure is checked before every snapshot (``option-chain`` is a large family).
    """

    tuning = tuning or CollectorTuning()
    every = tuning.snapshot_seconds if tuning.snapshot_seconds is not None else profile.snapshot_seconds
    backoff = tuning.backoff_initial_seconds
    while not stop.is_set():
        store.seal_due()
        if not store.apply_pressure(pressure()):
            await _wait_or_stop(stop, tuning.pressure_retry_seconds)
            continue
        store.start_session(clock_state(), detail={
            "requests": [url for _, url in profile.requests], "profile_version": profile.profile_version,
            "oi_delay_status": profile.oi_delay.status,
        })
        counts = SnapshotCounts()
        reason, detail = "clean_stop", {}
        try:
            next_snapshot = monotonic()
            while not stop.is_set():
                if not store.apply_pressure(pressure()):
                    reason = None  # the store ended the session as "pressure"
                    break
                store.seal_due()
                if monotonic() >= next_snapshot:
                    next_snapshot = monotonic() + every
                    await take_snapshot(store, profile, fetch, counts, stop=stop,
                                        pause=tuning.request_pause_seconds, clock_ms=clock_ms)
                    if counts.complete:
                        backoff = tuning.backoff_initial_seconds
                await _wait_or_stop(stop, max(0.0, next_snapshot - monotonic()))
        except asyncio.CancelledError:
            if store.session_id is not None:
                store.end_session("clean_stop", detail=counts.as_dict() | {"cancelled": True})
            raise
        except Exception as exc:  # an unexpected failure ends the session; the loop starts a new one
            reason, detail = "error", {"error": f"{type(exc).__name__}: {exc}"[:300]}
        if reason is not None and store.session_id is not None:
            store.end_session(reason, detail=counts.as_dict() | detail)
        if stop.is_set():
            break
        if reason != "clean_stop":
            await _wait_or_stop(stop, backoff)
            backoff = min(backoff * 2, tuning.backoff_max_seconds)


async def run_family(
    root: Path,
    family: str,
    *,
    collector_commit: str,
    stop: asyncio.Event,
    pressure: Callable[[], PressureReading],
    sources: tuple[str, ...] | None = None,
    connect: Connect = default_connect,
    fetch: Fetch = default_fetch,
    clock_state: Callable[[], Mapping[str, Any]] = host_clock_state,
    tuning: CollectorTuning | None = None,
    normalize_every_seconds: float = 300.0,
    backfill_from_ms: int | None = None,
) -> None:
    """Run every source of ``family`` (or ``sources``) until ``stop``; normalize sealed hours periodically.

    ``backfill_from_ms`` (polling families only) asks each source once for its history from that instant.
    """

    profiles = FAMILY_PROFILES.get(family)
    if profiles is None:
        raise ValueError(f"no collector for family {family!r}")
    chosen = tuple(profiles) if sources is None else sources
    unknown = sorted(set(chosen) - set(profiles))
    if unknown:
        raise ValueError(f"unknown sources for {family}: {unknown}")
    kind = FAMILY_KINDS[family]
    if backfill_from_ms is not None and (kind != "polling" or any(
            getattr(profiles[s], "history_endpoint", None) is None for s in chosen)):
        raise ValueError(f"family {family} has no history to backfill")
    stores = [
        SourceStore(root, family, source, collector_commit=collector_commit,
                    profile_version=profiles[source].profile_version)
        for source in chosen
    ]
    opened: list[SourceStore] = []
    try:
        for store in stores:
            store.open()
            opened.append(store)

        async def normalizer() -> None:
            while not stop.is_set():
                for store in opened:
                    normalize_pending(store.base, profiles[store.source], family)
                await _wait_or_stop(stop, normalize_every_seconds)

        if kind == "stream":
            tasks = [run_stream_source(store, profiles[store.source], stop=stop, pressure=pressure, connect=connect,
                                       clock_state=clock_state, tuning=tuning) for store in opened]
        elif kind == "snapshot":
            tasks = [run_snapshot_source(store, profiles[store.source], stop=stop, pressure=pressure, fetch=fetch,
                                         clock_state=clock_state, tuning=tuning) for store in opened]
        else:
            tasks = [run_polling_source(store, profiles[store.source], stop=stop, pressure=pressure, fetch=fetch,
                                        clock_state=clock_state, tuning=tuning, backfill_from_ms=backfill_from_ms)
                     for store in opened]
        await asyncio.gather(normalizer(), *tasks)
    finally:
        for store in opened:
            store.close("clean_stop")
        for store in opened:
            normalize_pending(store.base, profiles[store.source], family)


def pressure_supplier(policy: PressurePolicyDefinition, root: Path, storage_root_id: str) -> Callable[[], PressureReading]:
    """The ADR-0028 pressure reading of the observational root, evaluated at each call."""

    storage_root = StorageRoot(storage_root_id, root)
    return lambda: observation_pressure_reading(policy, storage_root)


__all__ = [
    "CollectorTuning",
    "FAMILY_KINDS",
    "FAMILY_PROFILES",
    "Fetch",
    "POLLING_MODULES",
    "PressurePolicyDefinition",
    "SourceRefusedError",
    "default_connect",
    "default_fetch",
    "host_clock_state",
    "pressure_supplier",
    "run_family",
    "run_polling_source",
    "run_snapshot_source",
    "take_snapshot",
    "run_stream_source",
]
