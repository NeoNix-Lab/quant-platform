#!/usr/bin/env python3
"""Import a frozen copy of a desktop research cache into the observational tier (ADR-0076 section 7).

Give it a **frozen copy** of the cache (closed files only; never the live cache a recorder writes),
the observational root and the deployed commit::

    python tools/observation_import.py --cache /srv/marketdata/incoming/desktop-cache-20261214 \\
        --root /srv/marketdata/observational --tool-commit <commit>

Only ``liquidations/``, ``options/`` and ``oi/`` of the copy are read; the journal and every other
directory are never opened. The import lands in ``<root>/_imports/<import_id>/`` with the original
bytes, their SHA-256 and a ledger of what was imported or refused and why. It prints the ledger's
summary as JSON. Running it again on a later copy imports only what is new.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from quant_platform.application.observation_import import DesktopImportError, import_desktop_cache  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cache", required=True, help="The frozen copy of the desktop cache root (read-only)")
    parser.add_argument("--root", required=True, help="The observational root")
    parser.add_argument("--tool-commit", required=True, help="The commit of this tool, recorded in the ledger")
    parser.add_argument("--host", required=True, help="The host the copy came from (recorded in the ledger)")
    parser.add_argument("--import-id", help="<YYYYMMDDTHHMMSSZ>-<8 hex>; generated when omitted")
    args = parser.parse_args(argv)
    try:
        summary = import_desktop_cache(Path(args.cache), Path(args.root), host=args.host,
                                       tool_commit=args.tool_commit, import_id=args.import_id)
    except DesktopImportError as error:
        print(f"import refused: {error}", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
