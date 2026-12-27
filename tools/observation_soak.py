#!/usr/bin/env python3
"""Soak evidence of the observational collectors (ADR-0076 section 10, atom ``Q10``); read-only on the tier.

``sample`` appends one reading per interval (disk of the root and per family, CPU and memory of each
running collector, from /proc) to a JSONL file until the duration has passed::

    python tools/observation_soak.py sample --root /srv/marketdata/observational \\
        --out /var/tmp/obs-soak.jsonl --interval 60 --duration 90000

``report`` turns the readings of a window and the tier's own sessions, gaps and failed samples into one
evidence JSON::

    python tools/observation_soak.py report --root /srv/marketdata/observational \\
        --samples /var/tmp/obs-soak.jsonl --from 2026-12-20T00:00 --to 2026-12-21T00:00
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from quant_platform.application.observation_soak import report, sample  # noqa: E402


def _ms(text: str) -> int:
    return int(datetime.strptime(text, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc).timestamp() * 1000)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    take = commands.add_parser("sample", help="append readings to a JSONL file")
    take.add_argument("--root", required=True)
    take.add_argument("--out", required=True)
    take.add_argument("--interval", type=float, default=60.0, help="seconds between readings")
    take.add_argument("--duration", type=float, required=True, help="seconds to sample for")
    take.add_argument("--proc", default="/proc")
    summarize = commands.add_parser("report", help="the evidence JSON of a window")
    summarize.add_argument("--root", required=True)
    summarize.add_argument("--samples", required=True)
    summarize.add_argument("--from", dest="start", required=True, help="UTC YYYY-MM-DDTHH:MM (inclusive)")
    summarize.add_argument("--to", dest="end", required=True, help="UTC YYYY-MM-DDTHH:MM (exclusive)")
    args = parser.parse_args(argv)

    if args.command == "sample":
        deadline = time.monotonic() + args.duration
        with open(args.out, "a", encoding="utf-8") as out:
            while True:
                reading = sample(args.root, at_ms=time.time_ns() // 1_000_000, proc_root=args.proc)
                out.write(json.dumps(reading, sort_keys=True) + "\n")
                out.flush()
                if time.monotonic() + args.interval > deadline:
                    return 0
                time.sleep(args.interval)
    samples = [json.loads(line) for line in Path(args.samples).read_text(encoding="utf-8").splitlines() if line.strip()]
    try:
        evidence = report(args.root, samples, start=_ms(args.start), end=_ms(args.end))
    except ValueError as error:
        print(f"report refused: {error}", file=sys.stderr)
        return 2
    print(json.dumps(evidence, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
