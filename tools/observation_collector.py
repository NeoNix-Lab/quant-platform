#!/usr/bin/env python3
"""ADR-0076 observational collector CLI (``Q02`` ``liquidation``, ``Q03`` ``perp-oi``, ``Q05`` ``depth-sample``, ``Q06`` ``kline-1m``, ``Q04`` ``option-chain``).

A thin wrapper around ``application.observation_collector.run_family``: it parses
arguments and turns SIGTERM/SIGINT into a stop flag. The collector ends every
open session ``clean_stop``, seals the open hour and normalizes before exiting.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import signal
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from quant_platform.application.observation_collector import (  # noqa: E402
    FAMILY_KINDS,
    FAMILY_PROFILES,
    PressurePolicyDefinition,
    pressure_supplier,
    run_family,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, help="Absolute path of the observational root, e.g. /srv/marketdata/observational")
    parser.add_argument("--storage-root-id", default="observational")
    parser.add_argument("--family", required=True, choices=sorted(FAMILY_PROFILES))
    parser.add_argument("--sources", default=None, help="Comma-separated subset of the family's sources (default: all)")
    parser.add_argument("--collector-commit", required=True, help="The deployed commit, recorded in every session and manifest")
    parser.add_argument("--backfill-from", default=None,
                        help="Polling families: fetch the venue's history once from this UTC date (YYYY-MM-DD), "
                             "within what the venue serves; rows are marked acquisition=backfill")
    parser.add_argument("--pressure-available-bytes", type=int, default=50 * 1024**3)
    parser.add_argument("--pressure-critical-available-bytes", type=int, default=20 * 1024**3)
    parser.add_argument("--pressure-exhausted-available-bytes", type=int, default=5 * 1024**3)
    parser.add_argument("--pressure-max-capacity-age-seconds", type=float, default=300.0)
    args = parser.parse_args(argv)

    root = Path(args.root)
    if not root.is_absolute():
        parser.error("--root must be absolute")
    root.mkdir(parents=True, exist_ok=True)
    policy = PressurePolicyDefinition(
        max_capacity_observation_age=timedelta(seconds=args.pressure_max_capacity_age_seconds),
        pressure_available_bytes=args.pressure_available_bytes,
        critical_available_bytes=args.pressure_critical_available_bytes,
        exhausted_available_bytes=args.pressure_exhausted_available_bytes,
    )
    backfill_from_ms = None
    if args.backfill_from is not None:
        if FAMILY_KINDS[args.family] != "polling" or any(
                getattr(profile, "history_endpoint", None) is None for profile in FAMILY_PROFILES[args.family].values()):
            parser.error("--backfill-from applies to polling families with history only (perp-oi, kline-1m)")
        try:
            day = datetime.strptime(args.backfill_from, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            parser.error("--backfill-from must be YYYY-MM-DD")
        backfill_from_ms = int(day.timestamp() * 1000)
    sources = None if args.sources is None else tuple(s.strip() for s in args.sources.split(",") if s.strip())

    async def run() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, AttributeError, ValueError):
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
        await run_family(
            root, args.family, collector_commit=args.collector_commit, stop=stop,
            pressure=pressure_supplier(policy, root, args.storage_root_id), sources=sources,
            backfill_from_ms=backfill_from_ms,
        )

    asyncio.run(run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
