"""Import a frozen desktop research cache into the observational tier (ADR-0076 section 7; atom ``Q09``).

The application seam of ``tools/observation_import.py``: it runs
:func:`quant_platform.observations.desktop_import.run_import` and summarizes its
ledger (what was imported, what was refused and why). No path of the server is
in the summary beyond the import id.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from quant_platform.observations.desktop_import import DesktopImportError, run_import


def import_desktop_cache(cache: Path, root: Path, *, host: str, tool_commit: str,
                         import_id: str | None = None) -> dict[str, Any]:
    """Run one import; return its summary."""

    result = run_import(cache, root, host=host, tool_commit=tool_commit, import_id=import_id)
    ledger = result.ledger
    refused: dict[str, int] = {}
    for entry in ledger["files"]:
        if entry["status"] == "refused":
            reason = entry["reason"].split(":")[0]
            refused[reason] = refused.get(reason, 0) + 1
    return {"import_id": result.import_id, "counts": ledger["counts"], "refused": dict(sorted(refused.items())),
            "stats": ledger["stats"], "sealed_files": len(ledger["outputs"])}


__all__ = ["DesktopImportError", "import_desktop_cache"]
