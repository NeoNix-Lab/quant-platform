"""Supervised WebSocket collector of an observational stream family (ADR-0076 section 8; atom ``Q02``).

One asyncio task per source. Each task loops: check the storage pressure, start
a session, connect, send the profile's subscription, then store every kept frame
through the ``Q01`` store until the connection ends; the session ends with its
reason and counts, and the task reconnects after a backoff (1 s doubling to 60 s,
reset by a kept frame). The interval between two sessions is a gap: nothing is
stored or invented for it.

Network access is injected (``connect``); the default opens a real WebSocket.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from quant_platform.application.observation_normalize import normalize_pending
from quant_platform.application.observation_pressure import observation_pressure_reading
from quant_platform.observations import liquidation
from quant_platform.observations.pressure_gate import PressureReading
from quant_platform.observations.store import SourceStore
from quant_platform.operations.capacity import StorageRoot
from quant_platform.operations.pressure import PressurePolicyDefinition

FAMILY_PROFILES: Mapping[str, Mapping[str, liquidation.StreamProfile]] = {"liquidation": liquidation.PROFILES}

Connect = Callable[[str], Any]  # returns an async context manager yielding send/recv/ping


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


async def run_family(
    root: Path,
    family: str,
    *,
    collector_commit: str,
    stop: asyncio.Event,
    pressure: Callable[[], PressureReading],
    sources: tuple[str, ...] | None = None,
    connect: Connect = default_connect,
    clock_state: Callable[[], Mapping[str, Any]] = host_clock_state,
    tuning: CollectorTuning | None = None,
    normalize_every_seconds: float = 300.0,
) -> None:
    """Run every source of ``family`` (or ``sources``) until ``stop``; normalize sealed hours periodically."""

    profiles = FAMILY_PROFILES.get(family)
    if profiles is None:
        raise ValueError(f"no collector for family {family!r}")
    chosen = tuple(profiles) if sources is None else sources
    unknown = sorted(set(chosen) - set(profiles))
    if unknown:
        raise ValueError(f"unknown sources for {family}: {unknown}")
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
                    normalize_pending(store.base, profiles[store.source])
                await _wait_or_stop(stop, normalize_every_seconds)

        await asyncio.gather(
            normalizer(),
            *(run_stream_source(store, profiles[store.source], stop=stop, pressure=pressure, connect=connect,
                                clock_state=clock_state, tuning=tuning) for store in opened),
        )
    finally:
        for store in opened:
            store.close("clean_stop")
        for store in opened:
            normalize_pending(store.base, profiles[store.source])


def pressure_supplier(policy: PressurePolicyDefinition, root: Path, storage_root_id: str) -> Callable[[], PressureReading]:
    """The ADR-0028 pressure reading of the observational root, evaluated at each call."""

    storage_root = StorageRoot(storage_root_id, root)
    return lambda: observation_pressure_reading(policy, storage_root)


__all__ = [
    "CollectorTuning",
    "FAMILY_PROFILES",
    "PressurePolicyDefinition",
    "SourceRefusedError",
    "default_connect",
    "host_clock_state",
    "pressure_supplier",
    "run_family",
    "run_stream_source",
]
