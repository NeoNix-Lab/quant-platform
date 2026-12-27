"""Read-only seam over the observational tier (ADR-0076 sections 4 and 6; atom ``Q07``).

It reads ``<root>/<family>/<source>/{raw,sessions}`` and nothing else: no catalog
connection, no write, and no filesystem path in any result (a raw file is named
``dt=<day>/<stem>``, relative to its source).

Two read paths, named in every result as ``availability``:

- ``sealed``: only sealed hours whose manifest verifies; a row's ``available_at``
  is the seal time of its hour.
- ``received``: also the lines of hours not sealed yet (the open hour), up to the
  last complete line, labelled ``sealed: false``; a row's ``available_at`` is its
  receive time, because that is when the open-hour path made it readable. The
  same line keeps its position when its hour is sealed, so a cursor carries over.

``as_of`` excludes anything whose ``available_at`` is later. Reading stops at
the first line of a source that is not available yet, so a cursor never moves
past a line a later read could return (no hole). A cursor names the last line it
consumed with the line's session and sequence; if that line is gone or differs
(an unclean stop lost unsynced lines) the cursor is refused as ``cursor_stale``,
never silently continued.

Coverage is explicit: the sessions overlapping the window, and the gaps (the
window minus the union of session intervals) on the receive-time axis. A polling
family also reports its **failed samples**: every recorded request that did not
return a usable response, placed on the receive-time axis (a ``query`` keeps
those received in ``[start, end)`` whatever its axis; a ``follow`` keeps all it
consumed). Within a session of a polling family only the sample instants are
observed: the interval between two samples is not, and nothing is filled.

Desktop imports (ADR-0076 section 7; atom ``Q09``) are never merged into the
server's observations. ``sources`` lists them; a ``query`` reads one only when
its ``origin`` names it, and then serves the import's own rows, sessions and gaps
with ``origin: "desktop-import"``, **preferring the server**: an imported row or
failed sample received inside a server session of its source is not served, and
the server-covered intervals are reported as ``overlap`` with what was dropped.
Its cursor carries the ``origin``; an import does not grow, so it is not followed.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
import gzip
import heapq
import json
from pathlib import Path
import re
import time
from typing import Any

from . import depth_sample, kline_1m, liquidation, option_chain, perp_oi
from .desktop_import import IMPORT_ID_RE, IMPORTS_DIR, ORIGIN as IMPORT_ORIGIN, import_dirs, read_ledger
from .store import FAMILIES, ObservationStoreError, verify_sealed

CURSOR_VERSION = "obs-cursor-v1"
AXES = ("source_ts", "received_at")
AVAILABILITY = ("sealed", "received")
MAX_LIMIT = 10_000
DEFAULT_LIMIT = 1_000
# A source_ts window scans raw hours received up to this long after its end: a
# venue may state an event time well before the push (OKX). Rows received later
# than that are not returned by that window; the bound is stated in the result.
SOURCE_TS_LAG_BOUND_MS = 3_600_000
# ... and from this long before its start (venue clock ahead of the host clock).
SOURCE_TS_LEAD_BOUND_MS = 60_000

_DAY_RE = re.compile(r"^dt=(\d{4}-\d{2}-\d{2})$")
_STEM_RE = re.compile(r"^(?P<hour>[0-2][0-9])(?:\.p(?P<part>[1-9][0-9]*))?$")
_RAW_FILE_RE = re.compile(r"^dt=\d{4}-\d{2}-\d{2}/[0-2][0-9](?:\.p[1-9][0-9]*)?$")
_SOURCE_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class ObservationReadError(ValueError):
    """A refused read; ``reason`` is stable and carries no path."""

    def __init__(self, reason: str, message: str):
        super().__init__(f"{reason}: {message}")
        self.reason = reason


@dataclass(frozen=True, slots=True)
class FamilyReader:
    profiles: Mapping[str, Any]
    decode: Callable[[Any, Mapping[str, Any]], list[dict[str, Any]]]
    decoder_version: str
    kind: str  # "stream" | "polling"
    failure: Callable[[Any, Mapping[str, Any]], dict[str, Any] | None] | None = None


FAMILY_READERS: dict[str, FamilyReader] = {
    "liquidation": FamilyReader(liquidation.PROFILES, liquidation.decode, liquidation.DECODER_VERSION, "stream"),
    "perp-oi": FamilyReader(perp_oi.PROFILES, perp_oi.decode, perp_oi.DECODER_VERSION, "polling", perp_oi.failure),
    "depth-sample": FamilyReader(depth_sample.PROFILES, depth_sample.decode, depth_sample.DECODER_VERSION, "polling",
                                 depth_sample.failure),
    "kline-1m": FamilyReader(kline_1m.PROFILES, kline_1m.decode, kline_1m.DECODER_VERSION, "polling", kline_1m.failure),
    # One raw line is one snapshot: a page can exceed ``limit`` by the rows of its last snapshot.
    "option-chain": FamilyReader(option_chain.PROFILES, option_chain.decode, option_chain.DECODER_VERSION, "snapshot",
                                 option_chain.failure),
}


def _file_key(raw_file: str) -> tuple[str, int, int]:
    day, stem = raw_file.split("/")
    match = _STEM_RE.match(stem)
    return day, int(match["hour"]), int(match["part"] or 0)


@dataclass(slots=True)
class _RawFile:
    raw_file: str  # dt=<day>/<stem>
    key: tuple[str, int, int]
    sealed: Path | None  # manifest path
    plain: Path | None


@dataclass(slots=True)
class _Line:
    source: str
    raw_file: str
    key: tuple[str, int, int]
    number: int
    record: dict[str, Any]
    sealed: bool
    sealed_at: int | None


class ObservationReader:
    """The read-only view of one observational root."""

    def __init__(self, root: Path | str, *, clock_ms: Callable[[], int] | None = None,
                 families: Mapping[str, FamilyReader] | None = None):
        self._root = Path(root)
        self._clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)
        self._families = dict(FAMILY_READERS if families is None else families)
        self._verified: dict[tuple[str, int, int], dict[str, Any]] = {}

    # ------------------------------------------------------------------ discovery

    def _family(self, family: Any) -> FamilyReader:
        if not isinstance(family, str) or family not in FAMILIES:
            raise ObservationReadError("unknown_family", "the family is not an ADR-0076 family")
        reader = self._families.get(family)
        if reader is None:
            raise ObservationReadError("family_not_served", "no reader is composed for this family")
        return reader

    def _sources(self, family: str, sources: Sequence[str] | None) -> list[str]:
        reader = self._family(family)
        if sources is None:
            return sorted(reader.profiles)
        if (not isinstance(sources, (list, tuple)) or not sources
                or any(not isinstance(s, str) or not _SOURCE_RE.match(s) for s in sources)
                or len(set(sources)) != len(sources)):
            raise ObservationReadError("invalid_sources", "sources must be distinct source names")
        unknown = sorted(set(sources) - set(reader.profiles))
        if unknown:
            raise ObservationReadError("unknown_source", ", ".join(unknown))
        return sorted(sources)

    def _base(self, family: str, source: str) -> Path:
        return self._root / family / source

    def _raw_files(self, family: str, source: str) -> list[_RawFile]:
        raw = self._base(family, source) / "raw"
        files: dict[str, _RawFile] = {}
        if not raw.is_dir():
            return []
        for day_dir in raw.iterdir():
            if not day_dir.is_dir() or not _DAY_RE.match(day_dir.name):
                continue
            for path in day_dir.iterdir():
                name = path.name
                if name.endswith(".manifest.json"):
                    stem, sealed = name[: -len(".manifest.json")], True
                elif name.endswith(".jsonl") and not name.endswith(".tmp"):
                    stem, sealed = name[: -len(".jsonl")], False
                else:
                    continue
                if not _STEM_RE.match(stem):
                    continue
                raw_file = f"{day_dir.name}/{stem}"
                entry = files.setdefault(raw_file, _RawFile(raw_file, _file_key(raw_file), None, None))
                if sealed:
                    entry.sealed = path
                else:
                    entry.plain = path
        return sorted(files.values(), key=lambda f: f.key)

    def _manifest(self, path: Path) -> dict[str, Any]:
        stat = path.stat()
        cache_key = (str(path), stat.st_size, stat.st_mtime_ns)
        manifest = self._verified.get(cache_key)
        if manifest is None:
            try:
                manifest = verify_sealed(path)
            except (ObservationStoreError, OSError, ValueError) as error:
                raise ObservationReadError("integrity_failure", "a sealed hour does not verify") from error
            self._verified[cache_key] = manifest
        return manifest

    def _lines_of(self, source: str, entry: _RawFile, *, include_unsealed: bool) -> Iterator[_Line]:
        if entry.sealed is not None:
            manifest = self._manifest(entry.sealed)
            content = gzip.decompress(entry.sealed.with_name(manifest["raw_file"]).read_bytes())
            sealed, sealed_at = True, manifest["sealed_at"]
        elif include_unsealed and entry.plain is not None:
            try:
                data = entry.plain.read_bytes()
            except FileNotFoundError:
                # Sealed between the listing and the read: read the sealed copy.
                manifest_path = entry.plain.with_name(entry.plain.name[: -len(".jsonl")] + ".manifest.json")
                if not manifest_path.exists():
                    return
                yield from self._lines_of(source, _RawFile(entry.raw_file, entry.key, manifest_path, None),
                                          include_unsealed=include_unsealed)
                return
            content = data[: data.rfind(b"\n") + 1]  # complete lines only
            sealed, sealed_at = False, None
        else:
            return
        for number, raw in enumerate(content.splitlines(), start=1):
            yield _Line(source, entry.raw_file, entry.key, number, json.loads(raw), sealed, sealed_at)

    # ------------------------------------------------------------------ sessions

    def _session_records(self, family: str, source: str) -> list[dict[str, Any]]:
        directory = self._base(family, source) / "sessions"
        if not directory.is_dir():
            return []
        records: list[dict[str, Any]] = []
        for path in sorted(directory.glob("dt=*.jsonl")):
            data = path.read_bytes()
            for raw in data[: data.rfind(b"\n") + 1].splitlines():
                records.append(json.loads(raw))
        return records

    def _sessions(self, family: str, source: str, as_of: int) -> list[dict[str, Any]]:
        started: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for record in self._session_records(family, source):
            sid = record.get("session_id")
            if record.get("event") == "start" and record["started_rx"] <= as_of:
                started[sid] = {
                    "source": source, "session_id": sid, "started_rx": record["started_rx"],
                    "ended_rx": None, "end_reason": None, "counts": None,
                    "clock": record.get("clock"), "collector_commit": record.get("collector_commit"),
                    "profile_version": record.get("profile_version"),
                }
                order.append(sid)
            elif record.get("event") == "end" and sid in started and record.get("detected_rx", record["ended_rx"]) <= as_of:
                detail = record.get("detail") or {}
                started[sid].update(
                    ended_rx=record["ended_rx"], end_reason=record["end_reason"],
                    counts={k: detail[k] for k in ("received", "kept", "discarded", "keepalive") if k in detail} or None,
                )
        return [started[sid] for sid in order]

    @staticmethod
    def _gaps(source: str, sessions: list[dict[str, Any]], start: int, end: int) -> list[dict[str, Any]]:
        if start >= end:
            return []
        intervals = sorted(
            (s["started_rx"], end if s["ended_rx"] is None else s["ended_rx"]) for s in sessions
        )
        gaps, cursor = [], start
        for lo, hi in intervals:
            if hi <= cursor:
                continue
            if lo > cursor:
                gaps.append({"source": source, "axis": "received_at", "start": cursor, "end": min(lo, end)})
            cursor = max(cursor, hi)
            if cursor >= end:
                break
        if cursor < end:
            gaps.append({"source": source, "axis": "received_at", "start": cursor, "end": end})
        return [g for g in gaps if g["start"] < g["end"]]

    # ------------------------------------------------------------------ cursors

    def _position(self, family: str, source: str, value: Any) -> dict[str, Any] | None:
        if value is None:
            return None
        if (type(value) is not dict or set(value) != {"raw_file", "line", "session", "seq", "available_at"}
                or not isinstance(value["raw_file"], str) or not _RAW_FILE_RE.match(value["raw_file"])
                or type(value["line"]) is not int or value["line"] < 1
                or not isinstance(value["session"], str) or type(value["seq"]) is not int
                or type(value["available_at"]) is not int):
            raise ObservationReadError("invalid_cursor", "a cursor position is malformed")
        # The line the cursor names must still be the line it consumed.
        entry = next((f for f in self._raw_files(family, source) if f.raw_file == value["raw_file"]), None)
        line = None
        if entry is not None:
            line = next((item for item in self._lines_of(source, entry, include_unsealed=True)
                         if item.number == value["line"]), None)
        if line is None or line.record.get("session") != value["session"] or line.record.get("seq") != value["seq"]:
            raise ObservationReadError("cursor_stale", "the line a cursor names is gone or changed; query again")
        return value

    def _decode_cursor(self, cursor: Any) -> tuple[str, str, dict[str, dict[str, Any] | None]]:
        if (type(cursor) is not dict or set(cursor) != {"cursor_version", "family", "availability", "positions"}
                or cursor["cursor_version"] != CURSOR_VERSION or cursor["availability"] not in AVAILABILITY
                or type(cursor["positions"]) is not dict):
            raise ObservationReadError("invalid_cursor", "not an obs-cursor-v1 cursor")
        family = cursor["family"]
        sources = self._sources(family, sorted(cursor["positions"]))
        return family, cursor["availability"], {s: self._position(family, s, cursor["positions"][s]) for s in sources}

    # ------------------------------------------------------------------ reads

    def sources(self) -> dict[str, Any]:
        """Families and sources served, with versions, first/last receive time and last session state."""

        now = self._clock_ms()
        result = []
        for family in sorted(self._families):
            reader = self._families[family]
            for source in sorted(reader.profiles):
                files = self._raw_files(family, source)
                first_rx = last_rx = None
                sealed_hours = 0
                for entry in files:
                    if entry.sealed is not None:
                        manifest = self._manifest(entry.sealed)
                        sealed_hours += 1
                        if manifest["line_count"]:
                            first_rx = manifest["first_rx"] if first_rx is None else min(first_rx, manifest["first_rx"])
                            last_rx = manifest["last_rx"] if last_rx is None else max(last_rx, manifest["last_rx"])
                    else:
                        for line in self._lines_of(source, entry, include_unsealed=True):
                            first_rx = line.record["rx"] if first_rx is None else min(first_rx, line.record["rx"])
                            last_rx = line.record["rx"] if last_rx is None else max(last_rx, line.record["rx"])
                sessions = self._sessions(family, source, now)
                result.append({
                    "family": family, "source": source, "kind": reader.kind,
                    "profile_version": reader.profiles[source].profile_version,
                    "decoder_version": reader.decoder_version,
                    "first_received_at": first_rx, "last_received_at": last_rx,
                    "sealed_hours": sealed_hours,
                    "last_session": sessions[-1] if sessions else None,
                })
        return {"as_of": now, "sources": result, "imports": self._imports(now)}

    def _imports(self, now: int) -> list[dict[str, Any]]:
        imports = []
        for directory in import_dirs(self._root):
            ledger = read_ledger(directory)
            if ledger.get("sealed_at") is None or ledger["sealed_at"] > now:
                continue
            served = {}
            for output in ledger.get("outputs", []):
                key = (output["family"], output["source"])
                entry = served.setdefault(key, {"family": key[0], "source": key[1], "sealed_hours": 0, "lines": 0})
                entry["sealed_hours"] += 1
                entry["lines"] += output["lines"]
            imports.append({
                "import_id": ledger["import_id"], "origin": ledger["origin"], "host": ledger.get("host"),
                "tool_commit": ledger.get("tool_commit"), "available_at": ledger["sealed_at"],
                "files": dict(sorted(ledger.get("counts", {}).items())),
                "sources": [served[key] for key in sorted(served)],
            })
        return imports

    def query(self, *, family: str, sources: Sequence[str] | None, axis: str, start: int, end: int,
              as_of: int | None = None, limit: int | None = None, include_unsealed: bool = False,
              after: Any = None, origin: str | None = None) -> dict[str, Any]:
        """Rows in ``[start, end)`` on ``axis`` available at ``as_of``, with gaps, sessions and a cursor.

        ``origin`` names a desktop import to read instead of the server's observations.
        """

        if origin is not None:
            return self._query_import(origin, family=family, sources=sources, axis=axis, start=start, end=end,
                                      as_of=as_of, limit=limit, include_unsealed=include_unsealed, after=after)
        if axis not in AXES:
            raise ObservationReadError("invalid_axis", "axis must be source_ts or received_at")
        if type(start) is not int or type(end) is not int or start >= end:
            raise ObservationReadError("invalid_window", "the window must be [start, end) with start < end, in ms")
        if type(include_unsealed) is not bool:
            raise ObservationReadError("invalid_request", "include_unsealed must be a boolean")
        as_of, limit = self._as_of_and_limit(as_of, limit)
        availability = "received" if include_unsealed else "sealed"
        chosen = self._sources(family, sources)
        positions: dict[str, Any] = {s: None for s in chosen}
        if after is not None:
            cursor_family, cursor_availability, cursor_positions = self._decode_cursor(after)
            if cursor_family != family or cursor_availability != availability or set(cursor_positions) != set(chosen):
                raise ObservationReadError("invalid_cursor", "the cursor belongs to another query")
            positions = cursor_positions
        if axis == "received_at":
            rx_lo, rx_hi = start, end
        else:
            rx_lo, rx_hi = start - SOURCE_TS_LEAD_BOUND_MS, end + SOURCE_TS_LAG_BOUND_MS

        def in_window(row: dict[str, Any]) -> bool:
            value = row[axis]
            return value is not None and start <= value < end

        rows, failed, cursor, complete = self._scan(
            family, chosen, positions, availability, as_of, limit, rx_lo=rx_lo, rx_hi=rx_hi, keep=in_window,
            keep_failed=lambda sample: start <= sample["received_at"] < end)
        sessions, gaps = self._coverage(family, chosen, start if axis == "received_at" else rx_lo,
                                        min(end if axis == "received_at" else rx_hi, as_of), as_of)
        return {
            "family": family, "sources": chosen, "axis": axis, "start": start, "end": end, "origin": "server",
            "as_of": as_of, "availability": availability, "rows": rows, "gaps": gaps,
            "failed_samples": failed, "sessions": sessions, "cursor": cursor, "complete": complete,
            "scan": {"received_from": rx_lo, "received_to": rx_hi},
        }

    def _query_import(self, origin: Any, *, after: Any, **request: Any) -> dict[str, Any]:
        if not isinstance(origin, str) or not IMPORT_ID_RE.match(origin):
            raise ObservationReadError("unknown_import", "origin must name a desktop import")
        directory = self._root / IMPORTS_DIR / origin
        if directory not in import_dirs(self._root):
            raise ObservationReadError("unknown_import", "no finished import has this id")
        inner_after = None
        if after is not None:
            if type(after) is not dict or after.get("origin") != origin:
                raise ObservationReadError("invalid_cursor", "the cursor belongs to another origin")
            inner_after = {key: value for key, value in after.items() if key != "origin"}
        imported = ObservationReader(directory, clock_ms=self._clock_ms, families=self._families)
        imported._verified = self._verified
        result = imported.query(after=inner_after, **request)
        as_of = result["as_of"]
        lo, hi = ((result["start"], result["end"]) if result["axis"] == "received_at"
                  else (result["scan"]["received_from"], result["scan"]["received_to"]))
        hi = min(hi, as_of)
        covered: dict[str, list[tuple[int, int]]] = {}
        for source in result["sources"]:
            covered[source] = sorted(
                (s["started_rx"], as_of if s["ended_rx"] is None else s["ended_rx"])
                for s in self._sessions(result["family"], source, as_of))

        def server_interval(source: str, rx: int) -> tuple[int, int] | None:
            return next(((a, b) for a, b in covered[source] if a <= rx < b), None)

        dropped: dict[tuple[str, int, int], list[int]] = {}

        def keep(item: dict[str, Any], slot: int) -> bool:
            interval = server_interval(item["source"], item["received_at"])
            if interval is None:
                return True
            dropped.setdefault((item["source"], *interval), [0, 0])[slot] += 1
            return False

        tag = {"origin": IMPORT_ORIGIN, "import_id": origin}
        rows = [row | tag for row in result["rows"] if keep(row, 0)]
        failed = [sample | tag for sample in result["failed_samples"] if keep(sample, 1)]
        overlap = []
        for source, intervals in covered.items():
            for a, b in intervals:
                if b <= lo or a >= hi:
                    continue
                rows_dropped, failed_dropped = dropped.get((source, a, b), [0, 0])
                overlap.append({"source": source, "axis": "received_at", "start": max(a, lo), "end": min(b, hi),
                                "rows_dropped": rows_dropped, "failed_samples_dropped": failed_dropped})
        cursor = dict(result["cursor"]) | {"origin": origin}
        return result | {
            "origin": IMPORT_ORIGIN, "import_id": origin, "rows": rows, "failed_samples": failed,
            "sessions": [session | tag for session in result["sessions"]], "overlap": overlap, "cursor": cursor,
        }

    def follow(self, *, cursor: Any, limit: int | None = None, as_of: int | None = None) -> dict[str, Any]:
        """What became available after ``cursor``, on the ``received`` path, with gaps and sessions."""

        if type(cursor) is dict and "origin" in cursor:
            raise ObservationReadError("invalid_cursor", "an import does not grow: query it, do not follow it")
        family, availability, positions = self._decode_cursor(cursor)
        if availability != "received":
            raise ObservationReadError("invalid_cursor", "follow continues a cursor of the received path")
        as_of, limit = self._as_of_and_limit(as_of, limit)
        chosen = sorted(positions)
        rows, failed, next_cursor, complete = self._scan(
            family, chosen, positions, availability, as_of, limit, rx_lo=None, rx_hi=None,
            keep=lambda row: True, keep_failed=lambda sample: True)
        since = min((p["available_at"] for p in positions.values() if p is not None), default=as_of)
        sessions, gaps = self._coverage(family, chosen, since, as_of, as_of)
        return {
            "family": family, "sources": chosen, "as_of": as_of, "availability": availability,
            "rows": rows, "gaps": gaps, "failed_samples": failed, "sessions": sessions,
            "cursor": next_cursor, "complete": complete,
        }

    def coverage(self, *, family: str, sources: Sequence[str] | None, start: int, end: int,
                 as_of: int | None = None) -> dict[str, Any]:
        """What was collected in ``[start, end)`` on the receive-time axis, without returning rows (atom ``Q10``).

        Per source: the sessions overlapping the window with their end reasons, the gaps, and the sealed
        hours received in the window with their lines and failed samples (a polling or snapshot family's
        recorded requests without a usable response). The soak evidence of ADR-0076 section 10 reads this.
        """

        if type(start) is not int or type(end) is not int or start >= end:
            raise ObservationReadError("invalid_window", "the window must be [start, end) with start < end, in ms")
        as_of, _ = self._as_of_and_limit(as_of, None)
        reader = self._family(family)
        result = []
        for source in self._sources(family, sources):
            sessions, gaps = self._coverage(family, [source], start, min(end, as_of), as_of)
            sealed_hours = lines = failed = 0
            for entry in self._raw_files(family, source):
                if entry.sealed is None:
                    continue
                manifest = self._manifest(entry.sealed)
                if (not manifest["line_count"] or manifest["sealed_at"] > as_of
                        or manifest["last_rx"] < start or manifest["first_rx"] >= end):
                    continue
                sealed_hours += 1
                for line in self._lines_of(source, entry, include_unsealed=False):
                    if not start <= line.record["rx"] < end:
                        continue
                    lines += 1
                    if reader.failure is not None and reader.failure(reader.profiles[source], line.record) is not None:
                        failed += 1
            end_reasons: dict[str, int] = {}
            for session in sessions:
                key = session["end_reason"] or "open"
                end_reasons[key] = end_reasons.get(key, 0) + 1
            gap_ms = [g["end"] - g["start"] for g in gaps]
            result.append({
                "source": source, "sessions": len(sessions), "end_reasons": dict(sorted(end_reasons.items())),
                "gaps": len(gaps), "gap_ms_total": sum(gap_ms), "gap_ms_longest": max(gap_ms, default=0),
                "sealed_hours": sealed_hours, "lines": lines, "failed_samples": failed,
            })
        return {"family": family, "start": start, "end": end, "as_of": as_of, "sources": result}

    # ------------------------------------------------------------------ internals

    def _as_of_and_limit(self, as_of: Any, limit: Any) -> tuple[int, int]:
        now = self._clock_ms()
        if as_of is None:
            as_of = now
        elif type(as_of) is not int:
            raise ObservationReadError("invalid_as_of", "as_of must be epoch milliseconds")
        as_of = min(as_of, now)
        if limit is None:
            limit = DEFAULT_LIMIT
        elif type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
            raise ObservationReadError("invalid_limit", f"limit must be 1..{MAX_LIMIT}")
        return as_of, limit

    def _coverage(self, family: str, sources: list[str], lo: int, hi: int, as_of: int):
        sessions, gaps = [], []
        for source in sources:
            items = self._sessions(family, source, as_of)
            overlapping = [s for s in items
                           if s["started_rx"] < hi and (s["ended_rx"] is None or s["ended_rx"] > lo)]
            sessions.extend(overlapping)
            gaps.extend(self._gaps(source, overlapping, lo, hi))
        return sessions, gaps

    def _scan(self, family, sources, positions, availability, as_of, limit, *, rx_lo, rx_hi, keep, keep_failed):
        reader = self._family(family)
        include_unsealed = availability == "received"

        def stream(source: str) -> Iterator[_Line]:
            position = positions.get(source)
            after_key = None if position is None else (_file_key(position["raw_file"]), position["line"])
            for entry in self._raw_files(family, source):
                if after_key is not None and entry.key < after_key[0]:
                    continue
                if entry.sealed is not None and rx_lo is not None:
                    manifest = self._manifest(entry.sealed)
                    if manifest["line_count"] and manifest["first_rx"] >= rx_hi:
                        return  # after the window: not consumed, so a follow continues from here
                    if (manifest["line_count"] and manifest["last_rx"] < rx_lo and manifest["sealed_at"] <= as_of
                            and (after_key is None or entry.key > after_key[0])):
                        # Before the window and available: skipped whole, the cursor moves past it.
                        yield _Line(source, entry.raw_file, entry.key, manifest["line_count"], {}, True,
                                    manifest["sealed_at"])
                        continue
                for line in self._lines_of(source, entry, include_unsealed=include_unsealed):
                    if after_key is not None and (line.key, line.number) <= after_key:
                        continue
                    if rx_hi is not None and line.record["rx"] >= rx_hi:
                        return  # past the window: not consumed
                    yield line
                if entry.sealed is None and not include_unsealed:
                    return  # the sealed path stops at the first hour not sealed yet

        def available_at(line: _Line) -> int:
            return line.record["rx"] if include_unsealed else line.sealed_at

        heap: list[tuple[int, str, tuple, int, int, Iterator[_Line], _Line]] = []
        counter = 0
        iterators = {source: stream(source) for source in sources}
        for source, iterator in iterators.items():
            line = next(iterator, None)
            if line is not None:
                heap.append((self._order(line), source, line.key, line.number, counter, iterator, line))
                counter += 1
        heapq.heapify(heap)
        last = dict(positions)
        rows: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        blocked: set[str] = set()
        while heap:
            if len(rows) >= limit:
                break
            _, source, _, _, _, iterator, line = heapq.heappop(heap)
            if not line.record:  # a skipped sealed hour: only the position moves
                last[source] = {"raw_file": line.raw_file, "line": line.number,
                                "session": "", "seq": 0, "available_at": line.sealed_at, "_skip": True}
            else:
                if available_at(line) > as_of:
                    blocked.add(source)
                    continue  # not available yet: this source stops here, its cursor does not move
                profile = reader.profiles[source]
                where = {"raw_file": line.raw_file, "raw_line": line.number, "sealed": line.sealed,
                         "available_at": available_at(line)}
                for row in reader.decode(profile, line.record):
                    if keep(row):
                        rows.append(row | where)
                if reader.failure is not None:
                    sample = reader.failure(profile, line.record)
                    if sample is not None and keep_failed(sample):
                        failed.append(sample | where)
                last[source] = {"raw_file": line.raw_file, "line": line.number,
                                "session": line.record["session"], "seq": line.record["seq"],
                                "available_at": available_at(line)}
            following = next(iterator, None)
            if following is not None:
                heapq.heappush(heap, (self._order(following), source, following.key, following.number,
                                      counter, iterator, following))
                counter += 1
        complete = not heap
        return rows, failed, self._cursor(family, availability, last), complete

    @staticmethod
    def _order(line: _Line) -> int:
        return line.record.get("rx", 0) if line.record else 0

    def _cursor(self, family: str, availability: str, last: Mapping[str, Any]) -> dict[str, Any]:
        positions = {}
        for source, position in last.items():
            if position is not None and position.get("_skip"):
                # A skipped hour has no line identity to check; name its last line.
                entry = next(f for f in self._raw_files(family, source) if f.raw_file == position["raw_file"])
                line = None
                for line in self._lines_of(source, entry, include_unsealed=True):
                    pass
                position = {"raw_file": position["raw_file"], "line": line.number,
                            "session": line.record["session"], "seq": line.record["seq"],
                            "available_at": position["available_at"]}
            positions[source] = position
        return {"cursor_version": CURSOR_VERSION, "family": family, "availability": availability,
                "positions": positions}


__all__ = [
    "AVAILABILITY",
    "AXES",
    "CURSOR_VERSION",
    "DEFAULT_LIMIT",
    "FAMILY_READERS",
    "MAX_LIMIT",
    "ObservationReadError",
    "ObservationReader",
    "SOURCE_TS_LAG_BOUND_MS",
]
