#!/usr/bin/env python3
"""Measure the delay of a venue's public option OI (ADR-0076 section 5.4, method ``oi-trade-lag-scan-v1``).

Reads either the observational tier (``--root``) or a desktop research cache of the same endpoints
(``--desktop-cache``, the ``options`` directory), read-only, and prints the scan as JSON.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from quant_platform.application.observation_oi_delay import desktop_rows, measure, tier_rows  # noqa: E402


def _ms(text: str) -> int:
    return int(datetime.strptime(text, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc).timestamp() * 1000)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--root", help="The observational root (read-only)")
    where.add_argument("--desktop-cache", help="A desktop cache 'options' directory (read-only)")
    parser.add_argument("--source", required=True, choices=["deribit", "bybit-option", "binance-option", "okx-option"])
    parser.add_argument("--from", dest="start", required=True, help="UTC YYYY-MM-DDTHH:MM (inclusive)")
    parser.add_argument("--to", dest="end", required=True, help="UTC YYYY-MM-DDTHH:MM (exclusive)")
    args = parser.parse_args(argv)
    start, end = _ms(args.start), _ms(args.end)
    if args.root:
        rows = tier_rows(Path(args.root), args.source, start_ms=start, end_ms=end)
    else:
        rows = desktop_rows(Path(args.desktop_cache), args.source, start_ms=start, end_ms=end)
    result = measure(rows) | {"source": args.source, "from": args.start, "to": args.end}
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
