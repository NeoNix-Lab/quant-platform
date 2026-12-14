"""Import of a frozen desktop research cache (ADR-0076 section 7; atom ``Q09``).

The tool reads a **frozen copy** of the desktop cache and only these subtrees::

    liquidations/raw/<feed>/dt=<day>/<HH>.jsonl.gz    sealed hours of the WebSocket recorder
    liquidations/raw/<feed>/_sessions.jsonl           one record per closed connection
    options/_runs.jsonl                               one record per finished chain run
    options/<venue>/BTC/dt=<day>/<HHMMSSZ>.json.gz    one chain run: every response with URL, status, times
    liquidations/{1m,events}/, oi/                    derived files: listed, refused

Nothing else of the cache is opened (the journal in particular is never read).
Each file found is mapped to a family and source profile only when its format is
recognized; every other file is recorded as refused, with the reason.

It writes one import tree, built in a ``.partial`` directory and renamed when
complete::

    <root>/_imports/<import_id>/
      import.json                                     the ledger (written last)
      original/<path in the cache>                    the original bytes, unchanged
      <family>/<source>/raw/dt=<day>/<HH>.jsonl.gz    sealed raw lines, ``origin: "desktop-import"``
      <family>/<source>/sessions/dt=<day>.jsonl       sessions taken from the desktop records

A raw line keeps the venue message (liquidations) or the run's responses (option
chains) unchanged, with the receive time the desktop recorded, its file and line
in the cache, and a session. Imported observations are never merged into server
sessions: the reader serves an import only when asked for it by name and drops
what a server session covers (:meth:`ObservationReader.query`, ``origin``).
``available_at`` of an imported row is the import's seal time, the instant it
became readable on the server.

Coverage is claimed only where the desktop recorded it: a liquidation session is
the interval of a closed desktop connection record that received at least one
message (one that received nothing proves no liveness and is listed as not
claimed), minus the hours whose file is
not part of this import (open, refused, or imported before) and minus what an
earlier import already claimed; a line outside every recorded session is kept
but covers nothing (``desktop-unrecorded``). An option-chain run is a session from
its first request to its last response. No missing event is reconstructed.

Re-importing is idempotent: a file whose path and SHA-256 an earlier import holds
is ``already_imported``; the same path with other bytes is refused as
``changed_since_import``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import time
from typing import Any

from quant_platform.canonical import canonical_bytes

from . import liquidation, option_chain
from .store import ObservationStoreError, encode_line, write_sealed_file

IMPORT_SCHEMA = "observation-import-v1"
ORIGIN = "desktop-import"
IMPORTS_DIR = "_imports"
LEDGER = "import.json"
UNRECORDED_SESSION = "desktop-unrecorded"
SCANNED = ("liquidations", "oi", "options")
IMPORT_ID_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")

# desktop feed or venue directory -> ADR-0076 source
LIQUIDATION_FEEDS = {
    "bybit_linear": "bybit-linear", "bybit_inverse": "bybit-inverse",
    "binance_usdm": "binance-usdm", "binance_coinm": "binance-coinm", "okx_swap": "okx-swap",
}
OPTION_VENUES = {"deribit": "deribit", "bybit": "bybit-option", "binance": "binance-option", "okx": "okx-option"}

_HOUR_MS = 3_600_000
_DAY_RE = re.compile(r"^dt=(\d{4}-\d{2}-\d{2})$")
_HOUR_FILE_RE = re.compile(r"^([0-2][0-9])\.jsonl(\.gz)?$")
_RUN_FILE_RE = re.compile(r"^([0-2][0-9])([0-5][0-9])([0-5][0-9])Z\.json\.gz$")


class DesktopImportError(RuntimeError):
    """The import cannot run (bad roots, an unfinished earlier import)."""


# --------------------------------------------------------------------------- desktop formats


def _kind_of(profile: option_chain.ChainProfile, url: str) -> str | None:
    for kind, known in profile.requests:
        if url == known:
            return kind
    if profile.venue == "binance" and "/openInterest?" in url:
        return "open_interest"
    return None


def desktop_snapshot_line(profile: option_chain.ChainProfile, document: Mapping[str, Any], *, name: str,
                          number: int) -> dict[str, Any] | None:
    """One desktop chain-run document as a snapshot line the decoder reads (``None`` if it has no response)."""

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
    received = [r["received_at"] for r in responses if type(r.get("received_at")) is int]
    if not received:
        return None
    started = [r["requested_at"] for r in responses if type(r.get("requested_at")) is int]
    status = option_chain.snapshot_status(profile, responses)
    return {"rx": max(received), "session": "desktop-cache", "seq": number, "snapshot_id": name,
            "snapshot": {"started_at": min(started) if started else max(received), "status": status,
                         "responses": responses}}


def _iso_ms(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    return int(round(stamp.timestamp() * 1000))


def _end_reason(desktop_reason: Any) -> str:
    text = str(desktop_reason or "")
    if text.startswith(("ConnectionClosed", "ConnectionResetError", "TimeoutError", "OSError", "gaierror")):
        return "disconnect"
    return "error" if text else "clean_stop"


# --------------------------------------------------------------------------- the plan


@dataclass(slots=True)
class CacheFile:
    """One file found under a scanned subtree, and what the import makes of it."""

    path: str  # relative to the cache root, POSIX separators
    status: str  # "imported" | "already_imported" | "refused"
    role: str | None = None  # "raw_hour" | "sessions" | "runs" | "snapshot"
    family: str | None = None
    source: str | None = None
    reason: str | None = None
    hour: int | None = None  # raw_hour: start of the UTC hour the desktop filed it under
    size: int | None = None
    sha256: str | None = None
    lines: int | None = None

    def ledger(self) -> dict[str, Any]:
        entry = {"path": self.path, "status": self.status, "role": self.role, "family": self.family,
                 "source": self.source, "reason": self.reason,
                 "bytes": self.size, "sha256": self.sha256,
                 "lines": self.lines}
        return {k: v for k, v in entry.items() if v is not None}


def _rel(path: Path, root: Path) -> str:
    return PurePosixPath(*path.relative_to(root).parts).as_posix()


def _walk(root: Path, top: str) -> list[Path]:
    base = root / top
    if not base.is_dir():
        return []
    found = []
    for directory, _dirs, files in os.walk(base):
        for name in files:
            found.append(Path(directory) / name)
    return sorted(found)


def _hour_start(day: str, hour: int) -> int:
    stamp = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(stamp.timestamp() * 1000) + hour * _HOUR_MS


def _classify(root: Path) -> list[CacheFile]:
    return [_classify_one(path, _rel(path, root), _rel(path, root).split("/"))
            for top in SCANNED for path in _walk(root, top)]


def _classify_one(path: Path, rel: str, parts: list[str]) -> CacheFile:
    def refused(reason: str, **extra: Any) -> CacheFile:
        return CacheFile(rel, "refused", reason=reason, **extra)

    top = parts[0]
    if top == "oi":
        return refused("derived_without_receive_time")
    if top == "liquidations":
        if len(parts) >= 2 and parts[1] in ("1m", "events"):
            return refused("derived")
        if len(parts) == 3 and parts[1] == "raw" and parts[2].startswith("_"):
            return refused("not_data")
        if len(parts) < 4 or parts[1] != "raw":
            return refused("unrecognized_format")
        feed = parts[2]
        source = LIQUIDATION_FEEDS.get(feed)
        if source is None:
            return refused("unknown_source")
        if len(parts) == 4 and parts[3] == "_sessions.jsonl":
            return CacheFile(rel, "imported", role="sessions", family="liquidation", source=source)
        day = _DAY_RE.match(parts[3])
        hour = _HOUR_FILE_RE.match(parts[4]) if len(parts) == 5 else None
        if day is None or hour is None or int(hour.group(1)) > 23:
            return refused("unrecognized_format", family="liquidation", source=source)
        start = _hour_start(day.group(1), int(hour.group(1)))
        if hour.group(2) is None:
            return refused("open_hour", role="raw_hour", family="liquidation", source=source, hour=start)
        if path.with_name(f"{hour.group(1)}.jsonl").exists():
            return refused("open_hour_leftover_present", role="raw_hour", family="liquidation", source=source,
                           hour=start)
        return CacheFile(rel, "imported", role="raw_hour", family="liquidation", source=source, hour=start)
    # options
    if len(parts) == 2 and parts[1] == "_runs.jsonl":
        return CacheFile(rel, "imported", role="runs", family="option-chain")
    if len(parts) != 5 or parts[2] != "BTC":
        return refused("unrecognized_format")
    source = OPTION_VENUES.get(parts[1])
    if source is None:
        return refused("unknown_source")
    if _DAY_RE.match(parts[3]) is None or _RUN_FILE_RE.match(parts[4]) is None:
        return refused("unrecognized_format", family="option-chain", source=source)
    return CacheFile(rel, "imported", role="snapshot", family="option-chain", source=source)


# --------------------------------------------------------------------------- earlier imports


def import_dirs(root: Path) -> list[Path]:
    """Completed imports under ``root`` (an import directory holding its ledger), in id order."""

    base = Path(root) / IMPORTS_DIR
    if not base.is_dir():
        return []
    return sorted(p for p in base.iterdir()
                  if p.is_dir() and IMPORT_ID_RE.match(p.name) and (p / LEDGER).is_file())


def read_ledger(import_dir: Path) -> dict[str, Any]:
    return json.loads((Path(import_dir) / LEDGER).read_text(encoding="utf-8"))


@dataclass(slots=True)
class _Earlier:
    files: dict[str, tuple[str, str]] = field(default_factory=dict)  # path -> (sha256, import_id)
    claimed: dict[tuple[str, str], list[tuple[int, int]]] = field(default_factory=dict)  # (source, desktop id)


def _earlier(root: Path) -> _Earlier:
    base = Path(root) / IMPORTS_DIR
    if base.is_dir():
        unfinished = sorted(p.name for p in base.iterdir() if p.name.endswith(".partial"))
        if unfinished:
            raise DesktopImportError(f"an earlier import did not finish: {', '.join(unfinished)}; inspect it first")
    earlier = _Earlier()
    for directory in import_dirs(root):
        ledger = read_ledger(directory)
        for entry in ledger["files"]:
            if entry["status"] == "imported" and entry.get("role") in ("raw_hour", "snapshot"):
                earlier.files[entry["path"]] = (entry["sha256"], ledger["import_id"])
        for claim in ledger.get("sessions", []):
            key = (claim["source"], claim["desktop_session"])
            earlier.claimed.setdefault(key, []).extend((lo, hi) for lo, hi in claim["segments"])
    return earlier


# --------------------------------------------------------------------------- intervals


def _subtract(interval: tuple[int, int], holes: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    pieces = [interval]
    for h_lo, h_hi in sorted(holes):
        out = []
        for lo, hi in pieces:
            if h_hi <= lo or h_lo >= hi:
                out.append((lo, hi))
                continue
            if lo < h_lo:
                out.append((lo, h_lo))
            if h_hi < hi:
                out.append((h_hi, hi))
        pieces = out
    return [(lo, hi) for lo, hi in pieces if lo < hi]


# --------------------------------------------------------------------------- the import


@dataclass(frozen=True, slots=True)
class ImportResult:
    import_id: str
    directory: Path
    ledger: dict[str, Any]


def _day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d")


def _copy_original(source: Path, target: Path) -> tuple[str, int]:
    """Copy ``source`` to ``target`` byte for byte; return the SHA-256 and size of the bytes copied."""

    target.parent.mkdir(parents=True, exist_ok=True)
    digest, size = hashlib.sha256(), 0
    with open(source, "rb") as src, open(target, "wb") as dst:
        while chunk := src.read(1 << 20):
            digest.update(chunk)
            size += len(chunk)
            dst.write(chunk)
        dst.flush()
        os.fsync(dst.fileno())
    return digest.hexdigest(), size


def _sha_of(path: Path) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    with open(path, "rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


class _HourSealer:
    """Encoded lines of one source grouped by the UTC hour of ``rx``; an hour is sealed when flushed."""

    def __init__(self, work: Path, family: str, source: str, profile_version: str, tool_commit: str | None,
                 sealed_at: int):
        self._args = (work, family, source, profile_version, tool_commit, sealed_at)
        self._pending: dict[int, list[tuple[tuple, bytes]]] = {}
        self.outputs: list[dict[str, Any]] = []

    def add(self, line: Mapping[str, Any], order: tuple) -> None:
        hour = line["rx"] - line["rx"] % _HOUR_MS
        self._pending.setdefault(hour, []).append(((line["rx"], *order), encode_line(line)))

    def flush_before(self, hour: int | None) -> None:
        work, family, source, profile_version, tool_commit, sealed_at = self._args
        for pending_hour in sorted(self._pending):
            if hour is not None and pending_hour >= hour:
                break
            chunk = sorted(self._pending.pop(pending_hour), key=lambda item: item[0])
            day, stem = _day(pending_hour), f"{(pending_hour % 86_400_000) // _HOUR_MS:02d}"
            try:
                write_sealed_file(work / family / source / "raw" / f"dt={day}", stem,
                                  b"".join(encoded for _, encoded in chunk), family=family, source=source,
                                  collector_commit=tool_commit, profile_version=profile_version,
                                  sealed_by="import", sealed_at=sealed_at)
            except ObservationStoreError as error:  # pragma: no cover - a fresh tree holds no file
                raise DesktopImportError(str(error)) from error
            self.outputs.append({"family": family, "source": source, "raw_file": f"dt={day}/{stem}",
                                 "lines": len(chunk)})


def run_import(
    cache_root: Path | str,
    obs_root: Path | str,
    *,
    host: str,
    tool_commit: str | None,
    clock_ms: Callable[[], int] | None = None,
    import_id: str | None = None,
) -> ImportResult:
    """Import the recognized closed files of a frozen desktop cache into ``<obs_root>/_imports/<id>/``."""

    clock = clock_ms or (lambda: time.time_ns() // 1_000_000)
    cache = Path(cache_root).resolve()
    root = Path(obs_root).resolve()
    if not cache.is_dir():
        raise DesktopImportError("the cache root is not a directory")
    if cache == root or root in cache.parents or cache in root.parents:
        raise DesktopImportError("the cache and the observational root must not contain each other")
    started_at = clock()
    if import_id is None:
        stamp = datetime.fromtimestamp(started_at / 1000, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        import_id = f"{stamp}-{secrets.token_hex(4)}"
    if not IMPORT_ID_RE.match(import_id):
        raise DesktopImportError("import_id must be <YYYYMMDDTHHMMSSZ>-<8 hex>")
    earlier = _earlier(root)
    final = root / IMPORTS_DIR / import_id
    work = root / IMPORTS_DIR / f"{import_id}.partial"
    if final.exists() or work.exists():
        raise DesktopImportError(f"import {import_id} exists")
    work.mkdir(parents=True)
    original = work / "original"

    files = _classify(cache)
    by_path = {f.path: f for f in files}

    # 1. fingerprint; copy what is new. Everything decoded below is read back from the copy,
    #    so the bytes kept are the bytes imported.
    for item in files:
        if item.status != "imported":
            continue
        if item.role in ("raw_hour", "snapshot") and item.path in earlier.files:
            item.sha256, size = _sha_of(cache / item.path)
            item.size = size
            sha, previous = earlier.files[item.path]
            if sha == item.sha256:
                item.status, item.reason = "already_imported", previous
            else:
                item.status, item.reason = "refused", f"changed_since_import:{previous}"
            continue
        item.sha256, item.size = _copy_original(cache / item.path, original / item.path)

    def kept(item: CacheFile) -> bytes:
        return (original / item.path).read_bytes()

    # 2. option runs: only a file a run record lists is a finished run.
    listed: set[str] = set()
    runs_without_file: dict[str, int] = {}
    for item in files:
        if item.role == "runs" and item.status == "imported":
            for raw in kept(item).splitlines():
                try:
                    record = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                name = str(record.get("file") or "").replace("\\", "/")
                if name:
                    listed.add(f"options/{name}")
                elif record.get("venue") in OPTION_VENUES:
                    source = OPTION_VENUES[record["venue"]]
                    runs_without_file[source] = runs_without_file.get(source, 0) + 1

    stats: dict[str, Any] = {}
    outputs: list[dict[str, Any]] = []
    claims: list[dict[str, Any]] = []
    unclaimed: list[dict[str, Any]] = []
    sealed_at = clock()

    # 3. liquidations: lines, sessions, coverage.
    for feed, source in sorted(LIQUIDATION_FEEDS.items()):
        profile = liquidation.PROFILES[source]
        hours = [f for f in files if f.role == "raw_hour" and f.source == source]
        lines: list[tuple[int, str, int, dict[str, Any]]] = []
        for item in hours:
            if item.status != "imported":
                continue
            parsed = _liquidation_lines(kept(item))
            if parsed is None:
                item.status, item.reason = "refused", "unrecognized_line"
                continue
            item.lines = len(parsed)
            lines.extend((rx, item.path, number, body) for number, (rx, body) in enumerate(parsed, start=1))
        sessions_file = by_path.get(f"liquidations/raw/{feed}/_sessions.jsonl")
        desktop_sessions = (_desktop_sessions(kept(sessions_file))
                            if sessions_file is not None and sessions_file.status == "imported" else [])
        # hours this import does not hold: a session claims no coverage there.
        not_here = [(f.hour, f.hour + _HOUR_MS) for f in hours if f.status != "imported" and f.hour is not None]
        segments: list[tuple[int, int, str, dict[str, Any], str]] = []
        for record in desktop_sessions:
            if type(record["messages"]) is not int or record["messages"] < 1:
                # Nothing at all was received (no ack, no pong, no event): the connection proves no
                # liveness, so "nothing was pushed" cannot be claimed for its interval.
                unclaimed.append({"family": "liquidation", "source": source, "desktop_session": record["id"],
                                  "reason": "no_message_received", "interval": [record["opened"], record["closed"]]})
                continue
            holes = not_here + earlier.claimed.get((source, record["id"]), [])
            pieces = _subtract((record["opened"], record["closed"]), holes)
            if not pieces:
                continue
            whole = pieces == [(record["opened"], record["closed"])]
            for index, (lo, hi) in enumerate(pieces):
                sid = record["id"] if whole else f"{record['id']}.s{index + 1}"
                segments.append((lo, hi, sid, record,
                                 record["end_reason"] if hi == record["closed"] else "import_boundary"))
            claims.append({"family": "liquidation", "source": source, "desktop_session": record["id"],
                           "segments": [[lo, hi] for lo, hi in pieces]})
        lines.sort(key=lambda item: (item[0], item[1], item[2]))
        counters: dict[str, int] = {}
        sealer = _HourSealer(work, "liquidation", source, profile.profile_version, tool_commit, sealed_at)
        for rx, path, number, body in lines:
            sid = next((s[2] for s in segments if s[0] <= rx <= s[1]), UNRECORDED_SESSION)
            counters[sid] = counters.get(sid, 0) + 1
            sealer.add({"rx": rx, "session": sid, "seq": counters[sid], "origin": ORIGIN,
                        "import_file": path, "import_line": number, "msg": body}, (path, number))
        sealer.flush_before(None)
        outputs.extend(sealer.outputs)
        _write_sessions(work, "liquidation", source, [
            (lo, hi, sid, reason, {"desktop_session": record["id"], "desktop_reason": record["reason"],
                                   "received": record["messages"], "kept": record["kept"],
                                   "lines_here": counters.get(sid, 0)}, profile.profile_version)
            for lo, hi, sid, record, reason in segments], tool_commit)
        stats[f"liquidation/{source}"] = {
            "lines": len(lines), "unrecorded_lines": counters.get(UNRECORDED_SESSION, 0),
            "sessions": len(segments)}

    # 4. option chains: one run, one line, one session; sealed hour by hour (runs are filed by start time,
    #    and a run's receive time is at or after it).
    for venue, source in sorted(OPTION_VENUES.items()):
        profile = option_chain.PROFILES[source]
        sessions = []
        sealer = _HourSealer(work, "option-chain", source, profile.profile_version, tool_commit, sealed_at)
        runs = sorted((f for f in files if f.role == "snapshot" and f.source == source), key=lambda f: f.path)
        for item in runs:
            if item.status == "imported" and item.path not in listed:
                item.status, item.reason = "refused", "run_not_listed"
            if item.status != "imported":
                continue
            name = item.path.split("/")[-1]
            day = item.path.split("/")[-2][3:]
            filed = _hour_start(day, int(name[:2]))
            sealer.flush_before(filed)
            try:
                document = json.loads(gzip.decompress(kept(item)))
            except (OSError, ValueError, EOFError):
                item.status, item.reason = "refused", "unreadable"
                continue
            if not isinstance(document, dict) or document.get("venue") != venue:
                item.status, item.reason = "refused", "unrecognized_format"
                continue
            line = desktop_snapshot_line(profile, document, name=f"{day}/{name}", number=1)
            del document
            if line is None:
                item.status, item.reason = "refused", "no_response"
                continue
            if line["rx"] < filed:
                item.status, item.reason = "refused", "received_before_filed"
                continue
            sid = f"desktop-{venue}-{day}-{name[:-len('.json.gz')]}"
            item.lines = 1
            sealer.add({"rx": line["rx"], "session": sid, "seq": 1, "origin": ORIGIN, "import_file": item.path,
                        "import_line": 1, "snapshot_id": line["snapshot_id"], "snapshot": line["snapshot"]},
                       (item.path,))
            sessions.append((line["snapshot"]["started_at"], line["rx"], sid, "clean_stop",
                             {"desktop_run": item.path, "snapshot_status": line["snapshot"]["status"]},
                             profile.profile_version))
        sealer.flush_before(None)
        outputs.extend(sealer.outputs)
        _write_sessions(work, "option-chain", source, sorted(sessions), tool_commit)
        stats[f"option-chain/{source}"] = {"lines": len(sessions), "sessions": len(sessions),
                                           "runs_without_file": runs_without_file.get(source, 0)}

    # 5. a copied file the import then refused keeps no copy: the tree holds only what it used.
    for item in files:
        if item.status == "refused" and item.sha256 is not None and (original / item.path).exists():
            (original / item.path).unlink()

    counts: dict[str, int] = {}
    for item in files:
        counts[item.status] = counts.get(item.status, 0) + 1
    ledger = {
        "schema": IMPORT_SCHEMA,
        "import_id": import_id,
        "origin": ORIGIN,
        "host": host,
        "cache_root": str(cache),
        "tool_commit": tool_commit,
        "started_at": started_at,
        "sealed_at": sealed_at,
        "scanned": list(SCANNED),
        "not_read": "everything outside the scanned subtrees, the journal included",
        "files": [f.ledger() for f in files],
        "counts": counts,
        "sessions": claims,
        "sessions_not_claimed": unclaimed,
        "outputs": outputs,
        "stats": stats,
    }
    (work / LEDGER).write_bytes(canonical_bytes(ledger, profile="sorted-compact-ascii-v1", allow_nan=False) + b"\n")
    os.replace(work, final)
    return ImportResult(import_id, final, ledger)


def _liquidation_lines(data: bytes) -> list[tuple[int, dict[str, Any]]] | None:
    try:
        content = gzip.decompress(data)
    except (OSError, EOFError):
        return None
    parsed = []
    for raw in content.splitlines():
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except ValueError:
            return None
        if (not isinstance(record, dict) or set(record) != {"rx", "msg"} or type(record["rx"]) is not int
                or not isinstance(record["msg"], dict)):
            return None
        parsed.append((record["rx"], record["msg"]))
    return parsed


def _desktop_sessions(data: bytes) -> list[dict[str, Any]]:
    records = []
    for raw in data.splitlines():
        try:
            record = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        opened, closed = _iso_ms(record.get("opened_at")), _iso_ms(record.get("closed_at"))
        if opened is None or closed is None or closed < opened:
            continue
        records.append({"id": f"desktop-{record.get('feed')}-{opened}", "opened": opened, "closed": closed,
                        "reason": record.get("reason"), "end_reason": _end_reason(record.get("reason")),
                        "messages": record.get("messages"), "kept": record.get("kept")})
    return records


def _write_sessions(work: Path, family: str, source: str,
                    sessions: list[tuple[int, int, str, str, dict[str, Any], str]], tool_commit: str | None) -> None:
    by_day: dict[str, list[bytes]] = {}
    for lo, hi, sid, reason, detail, profile_version in sessions:
        start = {"schema": "observation-session-v1", "event": "start", "session_id": sid, "family": family,
                 "source": source, "started_rx": lo, "clock": None, "collector_commit": tool_commit,
                 "profile_version": profile_version, "origin": ORIGIN}
        end = {"schema": "observation-session-v1", "event": "end", "session_id": sid, "family": family,
               "source": source, "ended_rx": hi, "end_reason": reason, "detected_rx": hi,
               "lines": detail.get("lines_here"), "detail": detail, "origin": ORIGIN}
        for record in (start, end):
            by_day.setdefault(_day(lo), []).append(encode_line(record))
    for day, records in sorted(by_day.items()):
        target = work / family / source / "sessions" / f"dt={day}.jsonl"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"".join(records))


__all__ = [
    "DesktopImportError",
    "IMPORTS_DIR",
    "IMPORT_ID_RE",
    "IMPORT_SCHEMA",
    "ImportResult",
    "LIQUIDATION_FEEDS",
    "OPTION_VENUES",
    "ORIGIN",
    "UNRECORDED_SESSION",
    "desktop_snapshot_line",
    "import_dirs",
    "read_ledger",
    "run_import",
]
