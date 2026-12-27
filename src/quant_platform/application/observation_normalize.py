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
from quant_platform.observations import depth_sample, kline_1m, liquidation, option_chain, perp_oi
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


PERP_OI_SCHEMA = pa.schema([
    ("source", pa.string()),
    ("venue", pa.string()),
    ("market", pa.string()),
    ("instrument", pa.string()),
    ("request_kind", pa.string()),
    ("acquisition", pa.string()),
    ("observation", pa.string()),
    ("open_interest", pa.string()),
    ("open_interest_field", pa.string()),
    ("open_interest_unit", pa.string()),
    ("single_open_interest", pa.string()),
    ("open_interest_value", pa.string()),
    ("open_interest_value_field", pa.string()),
    ("single_open_interest_value", pa.string()),
    ("value_unit", pa.string()),
    ("source_ts", pa.int64()),
    ("source_ts_kind", pa.string()),
    ("bucket_ms", pa.int64()),
    ("requested_at", pa.int64()),
    ("received_at", pa.int64()),
    ("available_at", pa.int64()),
    ("session_id", pa.string()),
    ("seq", pa.int64()),
    ("raw_file", pa.string()),
    ("raw_line", pa.int64()),
    ("decoder_version", pa.string()),
    ("profile_version", pa.string()),
])

_LEVELS = pa.list_(pa.list_(pa.string()))

DEPTH_SAMPLE_SCHEMA = pa.schema([
    ("source", pa.string()),
    ("venue", pa.string()),
    ("market", pa.string()),
    ("instrument", pa.string()),
    ("request_kind", pa.string()),
    ("acquisition", pa.string()),
    ("observation", pa.string()),
    ("depth_requested", pa.int64()),
    ("bid_levels", pa.int64()),
    ("ask_levels", pa.int64()),
    ("best_bid", pa.string()),
    ("best_ask", pa.string()),
    ("bids", _LEVELS),  # [[price, size], ...] as stated, best first
    ("asks", _LEVELS),
    ("price_unit", pa.string()),
    ("size_unit", pa.string()),
    ("venue_update_id", pa.string()),
    ("venue_seq", pa.string()),
    ("source_ts", pa.int64()),
    ("source_ts_kind", pa.string()),
    ("requested_at", pa.int64()),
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

KLINE_1M_SCHEMA = pa.schema([
    ("source", pa.string()),
    ("venue", pa.string()),
    ("market", pa.string()),
    ("instrument", pa.string()),
    ("request_kind", pa.string()),
    ("acquisition", pa.string()),
    ("observation", pa.string()),
    ("interval", pa.string()),
    ("interval_ms", pa.int64()),
    ("open", pa.string()),
    ("high", pa.string()),
    ("low", pa.string()),
    ("close", pa.string()),
    ("volume", pa.string()),
    ("turnover", pa.string()),
    ("price_unit", pa.string()),
    ("volume_unit", pa.string()),
    ("turnover_unit", pa.string()),
    ("closed_at_response", pa.bool_()),
    ("response_time", pa.int64()),
    ("source_ts", pa.int64()),
    ("source_ts_kind", pa.string()),
    ("requested_at", pa.int64()),
    ("received_at", pa.int64()),
    ("available_at", pa.int64()),
    ("session_id", pa.string()),
    ("seq", pa.int64()),
    ("raw_file", pa.string()),
    ("raw_line", pa.int64()),
    ("decoder_version", pa.string()),
    ("profile_version", pa.string()),
])

OPTION_CHAIN_SCHEMA = pa.schema([
    ("source", pa.string()),
    ("venue", pa.string()),
    ("snapshot_id", pa.string()),
    ("snapshot_status", pa.string()),
    ("instrument", pa.string()),
    ("underlying_asset", pa.string()),
    ("expiry", pa.string()),
    ("strike", pa.string()),
    ("option_type", pa.string()),
    ("settle_currency", pa.string()),
    ("open_interest", pa.string()),
    ("open_interest_field", pa.string()),
    ("open_interest_unit", pa.string()),
    ("open_interest_value", pa.string()),
    ("open_interest_value_field", pa.string()),
    ("open_interest_value_unit", pa.string()),
    ("oi_source_ts", pa.int64()),
    ("oi_delay_status", pa.string()),
    ("oi_delay_ms", pa.int64()),
    ("mark_iv", pa.string()),
    ("mark_iv_field", pa.string()),
    ("mark_iv_unit", pa.string()),
    ("mark_price", pa.string()),
    ("mark_price_field", pa.string()),
    ("mark_price_unit", pa.string()),
    ("underlying_price", pa.string()),
    ("underlying_field", pa.string()),
    ("underlying_kind", pa.string()),
    ("last_price", pa.string()),
    ("volume", pa.string()),
    ("volume_field", pa.string()),
    ("listed_in", pa.list_(pa.string())),
    ("source_ts", pa.int64()),
    ("source_ts_kind", pa.string()),
    ("requested_at", pa.int64()),
    ("received_at", pa.int64()),
    ("available_at", pa.int64()),
    ("session_id", pa.string()),
    ("seq", pa.int64()),
    ("raw_file", pa.string()),
    ("raw_line", pa.int64()),
    ("decoder_version", pa.string()),
    ("profile_version", pa.string()),
])

# family -> (decoder module, Parquet schema, schema name)
FAMILY_NORMALIZERS: dict[str, tuple[Any, pa.Schema, str]] = {
    "liquidation": (liquidation, LIQUIDATION_SCHEMA, "observation-liquidation-norm-v1"),
    "perp-oi": (perp_oi, PERP_OI_SCHEMA, "observation-perp-oi-norm-v1"),
    "depth-sample": (depth_sample, DEPTH_SAMPLE_SCHEMA, "observation-depth-sample-norm-v1"),
    "kline-1m": (kline_1m, KLINE_1M_SCHEMA, "observation-kline-1m-norm-v1"),
    "option-chain": (option_chain, OPTION_CHAIN_SCHEMA, "observation-option-chain-norm-v1"),
}


def _detail_text(value: Any) -> str | None:
    if value is None:
        return None
    return canonical_bytes(value, profile="sorted-compact-ascii-v1", allow_nan=False).decode("ascii")


def decode_sealed_hour(manifest_path: Path, profile: Any, family: str = "liquidation") -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Verify one sealed hour and decode its lines; return the manifest and the rows."""

    decoder, schema, _ = FAMILY_NORMALIZERS[family]
    manifest = verify_sealed(manifest_path)
    content = gzip.decompress(manifest_path.with_name(manifest["raw_file"]).read_bytes())
    rows: list[dict[str, Any]] = []
    for number, raw in enumerate(content.splitlines(), start=1):
        for row in decoder.decode(profile, json.loads(raw)):
            row = row | {"available_at": manifest["sealed_at"], "raw_file": manifest["raw_file"], "raw_line": number}
            if "venue_detail" in schema.names:
                row["venue_detail"] = _detail_text(row.get("venue_detail"))
            rows.append(row)
    return manifest, rows


def normalize_pending(base: Path, profile: Any, family: str | None = None) -> list[Path]:
    """Normalize every sealed hour of the source at ``base`` that is not normalized yet; return the files written.

    ``family`` defaults to the family directory of ``base`` (``<root>/<family>/<source>``).
    """

    family = Path(base).parent.name if family is None else family
    if family not in FAMILY_NORMALIZERS:
        raise ValueError(f"no normalizer for family {family!r}")
    decoder, schema, schema_name = FAMILY_NORMALIZERS[family]
    raw_dir = Path(base) / "raw"
    written: list[Path] = []
    if not raw_dir.exists():
        return written
    for manifest_path in sorted(raw_dir.glob("dt=*/*.manifest.json")):
        stem = manifest_path.name[: -len(".manifest.json")]
        target = Path(base) / "norm" / decoder.DECODER_VERSION / manifest_path.parent.name / f"{stem}.parquet"
        if target.exists():
            continue
        manifest, rows = decode_sealed_hour(manifest_path, profile, family)
        table = pa.Table.from_pylist(rows, schema=schema).replace_schema_metadata({
            "observation.schema": schema_name,
            "observation.family": decoder.FAMILY,
            "observation.source": profile.source,
            "observation.decoder_version": decoder.DECODER_VERSION,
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
