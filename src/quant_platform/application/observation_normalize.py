"""Normalized hourly Parquet of the observational tier (ADR-0076 sections 2 and 3).

For every sealed raw hour of a source that has no normalized file for the
decoder version yet: verify the seal against its manifest, decode every line,
and write ``norm/<decoder_version>/dt=<day>/<stem>.parquet`` atomically, with the
manifest digest in the file metadata. A normalized file is a function of the
sealed bytes and the decoder version, so it can always be rebuilt from raw; an
existing one is never rewritten. An hour with no observation still gets a file
(zero rows), which records that it was decoded.
"""

from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from quant_platform.canonical import canonical_bytes
from quant_platform.observations import liquidation
from quant_platform.observations.store import verify_sealed

LIQUIDATION_SCHEMA = pa.schema([
    ("source", pa.string()),
    ("venue", pa.string()),
    ("market", pa.string()),
    ("instrument", pa.string()),
    ("side_as_stated", pa.string()),
    ("price", pa.string()),
    ("size", pa.string()),
    ("size_unit", pa.string()),
    ("sampled", pa.bool_()),
    ("source_ts", pa.int64()),
    ("received_at", pa.int64()),
    ("available_at", pa.int64()),
    ("session_id", pa.string()),
    ("seq", pa.int64()),
    ("raw_file", pa.string()),
    ("raw_line", pa.int64()),
    ("decoder_version", pa.string()),
    ("profile_version", pa.string()),
    ("venue_detail", pa.string()),
])


def _detail_text(value: Any) -> str | None:
    if value is None:
        return None
    return canonical_bytes(value, profile="sorted-compact-ascii-v1", allow_nan=False).decode("ascii")


def decode_sealed_hour(manifest_path: Path, profile: liquidation.StreamProfile) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Verify one sealed hour and decode its lines; return the manifest and the rows."""

    manifest = verify_sealed(manifest_path)
    content = gzip.decompress(manifest_path.with_name(manifest["raw_file"]).read_bytes())
    rows: list[dict[str, Any]] = []
    for number, raw in enumerate(content.splitlines(), start=1):
        for row in liquidation.decode(profile, json.loads(raw)):
            rows.append(row | {
                "available_at": manifest["sealed_at"],
                "raw_file": manifest["raw_file"],
                "raw_line": number,
                "venue_detail": _detail_text(row.get("venue_detail")),
            })
    return manifest, rows


def normalize_pending(base: Path, profile: liquidation.StreamProfile) -> list[Path]:
    """Normalize every sealed hour of the source at ``base`` that is not normalized yet; return the files written."""

    raw_dir = Path(base) / "raw"
    written: list[Path] = []
    if not raw_dir.exists():
        return written
    for manifest_path in sorted(raw_dir.glob("dt=*/*.manifest.json")):
        stem = manifest_path.name[: -len(".manifest.json")]
        target = Path(base) / "norm" / liquidation.DECODER_VERSION / manifest_path.parent.name / f"{stem}.parquet"
        if target.exists():
            continue
        manifest, rows = decode_sealed_hour(manifest_path, profile)
        table = pa.Table.from_pylist(rows, schema=LIQUIDATION_SCHEMA).replace_schema_metadata({
            "observation.schema": "observation-liquidation-norm-v1",
            "observation.family": liquidation.FAMILY,
            "observation.source": profile.source,
            "observation.decoder_version": liquidation.DECODER_VERSION,
            "observation.raw_file": manifest["raw_file"],
            "observation.sealed_sha256": manifest["sealed_sha256"],
        })
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        pq.write_table(table, tmp)
        with open(tmp, "r+b") as handle:  # Windows refuses fsync on a read-only handle
            os.fsync(handle.fileno())
        os.replace(tmp, target)
        written.append(target)
    return written
