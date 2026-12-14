"""Observational store core (ADR-0076 sections 2 and 4; atom ``Q01``).

One :class:`SourceStore` owns the files of one ``<family>/<source>`` under the
observational root::

    <root>/<family>/<source>/
      raw/dt=<YYYY-MM-DD>/<HH>[.p<k>].jsonl        the open file of the current hour (unsealed)
      raw/dt=<YYYY-MM-DD>/<HH>[.p<k>].jsonl.gz     a sealed file
      raw/dt=<YYYY-MM-DD>/<HH>[.p<k>].manifest.json
      sessions/dt=<YYYY-MM-DD>.jsonl               session start and end records
      sessions/open.json                           the session currently open, if any
      .writer.lock                                 held by the one writing process

A raw line is ``{"rx": <receive UTC ms>, "session": <id>, "seq": <n>, ...payload}``;
the payload (a venue message or a polled response) is kept unchanged. Lines are
only appended. When the UTC hour of a line differs from the open file's hour, or
the writer stops, the open file is sealed: compressed (deterministically), then
described by a manifest carrying the SHA-256 of the sealed bytes. A seal that
happens within an hour already sealed once (a restart, a recovery) writes the
next *part* of that hour (``<HH>.p1``, ``<HH>.p2``...), so a sealed file is never
reopened or rewritten.

Restart recovery truncates an unsealed file to its last complete line, seals it
with ``sealed_by: recovery`` and the number of bytes dropped, and ends a session
left open as ``unclean_stop`` at the last ``rx`` it holds. Nothing is invented
for the time after that ``rx``: the interval until the next session is a gap.

The only files this module removes are the unsealed plain file, and only after its
sealed, verified copy and manifest exist, the leftover ``*.tmp`` of an interrupted
atomic write (its target was never replaced) and the ``open.json`` marker of a
session that has ended. It writes no catalog row and opens no
canonical dataset.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO

from quant_platform.canonical import canonical_bytes
from quant_platform.observations.pressure_gate import PressureReading, acquisition_allowed

if os.name == "nt":  # pragma: no cover - exercised on the platform it runs on
    import msvcrt
else:  # pragma: no cover
    import fcntl

FAMILIES = ("liquidation", "perp-oi", "option-chain", "depth-sample", "kline-1m")
END_REASONS = ("clean_stop", "disconnect", "error", "unclean_stop", "pressure", "source_refused")
SEALED_BY = ("hour_end", "stop", "recovery", "import")  # "import": ADR-0076 section 7 (Q09)
MANIFEST_SCHEMA = "observation-raw-manifest-v1"
SESSION_SCHEMA = "observation-session-v1"
RESERVED_KEYS = frozenset({"rx", "session", "seq"})

_SOURCE_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_STEM_RE = re.compile(r"^(?P<hour>[0-2][0-9])(?:\.p(?P<part>[1-9][0-9]*))?$")
_HOUR_MS = 3_600_000


class ObservationStoreError(RuntimeError):
    """The store refused an operation or found its files inconsistent."""


class SourceBusyError(ObservationStoreError):
    """Another writer holds this source."""


@dataclass(frozen=True, slots=True)
class RawLineRef:
    """Where one appended line lives: the raw file stem, its day and the line's session and sequence."""

    day: str
    stem: str
    session_id: str
    seq: int
    rx: int


def _utc_ms() -> int:
    return time.time_ns() // 1_000_000


def _day_and_hour(rx_ms: int) -> tuple[str, int]:
    moment = datetime.fromtimestamp(rx_ms / 1000, tz=timezone.utc)
    return moment.strftime("%Y-%m-%d"), moment.hour


def _hour_start(rx_ms: int) -> int:
    return rx_ms - rx_ms % _HOUR_MS


def _stem(hour: int, part: int) -> str:
    return f"{hour:02d}" if part == 0 else f"{hour:02d}.p{part}"


def _fsync_dir(path: Path) -> None:
    if os.name == "nt":  # directories cannot be opened for fsync on Windows
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _append_durable(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _json_line(record: Mapping[str, Any]) -> bytes:
    # Field order is the caller's (``rx``, ``session``, ``seq`` first, then the payload as received);
    # non-ASCII characters are escaped, which keeps the JSON value unchanged.
    return canonical_bytes(record, profile="ordered-compact-ascii-line-v1", allow_nan=False)


def _complete_prefix_length(data: bytes) -> int:
    """Length of the longest prefix of ``data`` that ends with a complete line."""

    return data.rfind(b"\n") + 1


def _summarize_lines(content: bytes) -> dict[str, Any]:
    first_rx = last_rx = None
    sessions: dict[str, dict[str, int]] = {}
    count = 0
    for raw in content.splitlines():
        record = json.loads(raw)
        rx, session = record["rx"], record["session"]
        count += 1
        first_rx = rx if first_rx is None else min(first_rx, rx)
        last_rx = rx if last_rx is None else max(last_rx, rx)
        entry = sessions.setdefault(session, {"first_rx": rx, "last_rx": rx, "lines": 0})
        entry["first_rx"] = min(entry["first_rx"], rx)
        entry["last_rx"] = max(entry["last_rx"], rx)
        entry["lines"] += 1
    return {"line_count": count, "first_rx": first_rx, "last_rx": last_rx, "sessions": sessions}


def _sealed_bytes(content: bytes) -> bytes:
    # mtime=0 and no file name make the compressed bytes a function of the content only,
    # so sealing the same content twice yields the same digest.
    return gzip.compress(content, compresslevel=6, mtime=0)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_sealed(manifest_path: Path) -> dict[str, Any]:
    """Check a sealed raw file against its manifest; return the manifest.

    Raises :class:`ObservationStoreError` when the sealed bytes, the content
    digest or the line summary differ from what the manifest records.
    """

    manifest_path = Path(manifest_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise ObservationStoreError(f"{manifest_path}: not a {MANIFEST_SCHEMA} manifest")
    sealed_path = manifest_path.with_name(manifest["raw_file"])
    sealed = sealed_path.read_bytes()
    if len(sealed) != manifest["sealed_bytes"] or _sha256(sealed) != manifest["sealed_sha256"]:
        raise ObservationStoreError(f"{sealed_path}: sealed bytes differ from the manifest")
    content = gzip.decompress(sealed)
    if _sha256(content) != manifest["content_sha256"]:
        raise ObservationStoreError(f"{sealed_path}: content digest differs from the manifest")
    summary = _summarize_lines(content)
    for key in ("line_count", "first_rx", "last_rx", "sessions"):
        if summary[key] != manifest[key]:
            raise ObservationStoreError(f"{sealed_path}: {key} differs from the manifest")
    return manifest


def encode_line(record: Mapping[str, Any]) -> bytes:
    """One raw line as the store writes it (field order kept, ASCII, newline-terminated)."""

    return _json_line(record)


def write_sealed_file(
    directory: Path,
    stem: str,
    content: bytes,
    *,
    family: str,
    source: str,
    collector_commit: str | None,
    profile_version: str | None,
    sealed_by: str,
    sealed_at: int,
) -> Path:
    """Seal ``content`` (lines from :func:`encode_line`) as ``<directory>/<stem>.jsonl.gz`` with its manifest.

    Returns the manifest path. The writer of a tree that is built once and never appended to (the desktop import,
    ADR-0076 section 7): same bytes, digest and manifest as a collector's seal. An
    existing file is never replaced.
    """

    if sealed_by not in SEALED_BY:
        raise ObservationStoreError(f"unknown sealed_by: {sealed_by!r}")
    if not _STEM_RE.match(stem) or not content or not content.endswith(b"\n"):
        raise ObservationStoreError("a sealed file needs an hour stem and at least one line")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    sealed_path = directory / f"{stem}.jsonl.gz"
    manifest_path = directory / f"{stem}.manifest.json"
    if sealed_path.exists() or manifest_path.exists():
        raise ObservationStoreError(f"{sealed_path}: already sealed; a sealed file is never replaced")
    sealed = _sealed_bytes(content)
    _write_atomic(sealed_path, sealed)
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "family": family,
        "source": source,
        "raw_file": sealed_path.name,
        "sealed_sha256": _sha256(sealed),
        "sealed_bytes": len(sealed),
        "content_sha256": _sha256(content),
        "content_bytes": len(content),
        **_summarize_lines(content),
        "collector_commit": collector_commit,
        "profile_version": profile_version,
        "sealed_by": sealed_by,
        "bytes_dropped": 0,
        "sealed_at": sealed_at,
    }
    _write_atomic(manifest_path, canonical_bytes(manifest, profile="sorted-compact-ascii-v1", allow_nan=False) + b"\n")
    verify_sealed(manifest_path)
    return manifest_path


class SourceStore:
    """The writer of one ``<family>/<source>`` of the observational tier.

    Use as a context manager, or call :meth:`open` and :meth:`close`. Opening
    takes an exclusive lock on the source and runs restart recovery.
    """

    def __init__(
        self,
        root: Path,
        family: str,
        source: str,
        *,
        collector_commit: str,
        profile_version: str,
        clock_ms: Callable[[], int] | None = None,
        fsync_every_lines: int = 100,
        fsync_interval_ms: int = 1000,
    ) -> None:
        if family not in FAMILIES:
            raise ObservationStoreError(f"unknown family: {family!r}")
        if not isinstance(source, str) or not _SOURCE_RE.match(source):
            raise ObservationStoreError(f"malformed source: {source!r}")
        for name, value in (("collector_commit", collector_commit), ("profile_version", profile_version)):
            if not isinstance(value, str) or not value.strip():
                raise ObservationStoreError(f"{name} must be a non-empty string")
        if fsync_every_lines < 1 or fsync_interval_ms < 0:
            raise ObservationStoreError("fsync bounds must be positive")
        self.root = Path(root)
        self.family = family
        self.source = source
        self.collector_commit = collector_commit
        self.profile_version = profile_version
        self._clock_ms = clock_ms or _utc_ms
        self._fsync_every_lines = fsync_every_lines
        self._fsync_interval_ms = fsync_interval_ms
        self.base = self.root / family / source
        self.raw_dir = self.base / "raw"
        self.sessions_dir = self.base / "sessions"
        self._lock_handle: BinaryIO | None = None
        self._file: BinaryIO | None = None
        self._file_path: Path | None = None
        self._file_hour_start: int | None = None
        self._unsynced_lines = 0
        self._last_sync_ms = 0
        self._session: dict[str, Any] | None = None
        self.recovery_report: dict[str, Any] = {}

    # ------------------------------------------------------------------ lifecycle

    def __enter__(self) -> "SourceStore":
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close("error" if exc_type is not None else "clean_stop")

    def open(self) -> dict[str, Any]:
        """Lock the source and run restart recovery; return the recovery report."""

        if self._lock_handle is not None:
            raise ObservationStoreError("store already open")
        self.base.mkdir(parents=True, exist_ok=True)
        self._lock_handle = self._acquire_lock()
        try:
            self.recovery_report = self._recover()
        except BaseException:
            self._release_lock()
            raise
        return self.recovery_report

    def close(self, end_reason: str = "clean_stop") -> None:
        """End the open session (``end_reason``), seal the open file and release the lock."""

        if self._lock_handle is None:
            return
        try:
            if self._session is not None:
                self.end_session(end_reason)
            self._seal_current("stop")
        finally:
            self._release_lock()

    # ------------------------------------------------------------------ sessions

    @property
    def session_id(self) -> str | None:
        return None if self._session is None else self._session["session_id"]

    def start_session(self, clock_state: Mapping[str, Any], *, detail: Mapping[str, Any] | None = None) -> str:
        """Start a session; ``clock_state`` records the host clock synchronization at start.

        ``clock_state`` must carry ``synchronized`` (``True``, ``False`` or ``None`` when unknown).
        """

        self._require_open()
        if self._session is not None:
            raise ObservationStoreError("a session is already open")
        if "synchronized" not in clock_state or clock_state["synchronized"] not in (True, False, None):
            raise ObservationStoreError("clock_state must carry synchronized: true, false or null")
        started = self._clock_ms()
        session_id = f"{datetime.fromtimestamp(started / 1000, tz=timezone.utc):%Y%m%dT%H%M%S}Z-{secrets.token_hex(4)}"
        record = {
            "schema": SESSION_SCHEMA,
            "event": "start",
            "session_id": session_id,
            "family": self.family,
            "source": self.source,
            "started_rx": started,
            "clock": dict(clock_state),
            "collector_commit": self.collector_commit,
            "profile_version": self.profile_version,
        }
        if detail:
            record["detail"] = dict(detail)
        self._append_session_record(record, started)
        self._session = {"session_id": session_id, "started_rx": started, "seq": 0, "last_rx": None}
        _write_atomic(self.sessions_dir / "open.json", _json_line({"session_id": session_id, "started_rx": started}))
        return session_id

    def end_session(
        self,
        end_reason: str,
        *,
        ended_rx: int | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        """End the open session with ``end_reason`` (one of :data:`END_REASONS`)."""

        self._require_open()
        if end_reason not in END_REASONS or end_reason == "unclean_stop":
            raise ObservationStoreError(f"end_reason not allowed here: {end_reason!r}")
        if self._session is None:
            raise ObservationStoreError("no session is open")
        self._sync_current()
        now = self._clock_ms()
        self._write_end(
            self._session["session_id"], end_reason,
            ended_rx=now if ended_rx is None else ended_rx,
            lines=self._session["seq"], detected_rx=now, detail=detail,
        )
        self._session = None

    def apply_pressure(self, reading: PressureReading) -> bool:
        """Whether this family may acquire under ``reading``; ends the open session ``pressure`` if not."""

        self._require_open()
        allowed = acquisition_allowed(self.family, reading)
        if not allowed and self._session is not None:
            self.end_session("pressure", detail={"pressure": reading.stable_dict()})
        return allowed

    # ------------------------------------------------------------------ raw lines

    def append(self, payload: Mapping[str, Any], *, rx_ms: int | None = None) -> RawLineRef:
        """Append one received message or response to the raw file of its hour."""

        self._require_open()
        if self._session is None:
            raise ObservationStoreError("append needs an open session")
        clash = RESERVED_KEYS.intersection(payload)
        if clash:
            raise ObservationStoreError(f"payload uses reserved keys: {sorted(clash)}")
        rx = self._clock_ms() if rx_ms is None else rx_ms
        if type(rx) is not int or rx < 0:
            raise ObservationStoreError("rx must be a non-negative integer of milliseconds")
        hour_start = _hour_start(rx)
        if self._file is not None and hour_start > self._file_hour_start:
            self._seal_current("hour_end")
        if self._file is None:
            # A receive instant earlier than the open hour (the wall clock stepped back) stays in the
            # file being written: sealed files are never reopened. The manifest keeps the true min/max.
            self._open_file(max(hour_start, self._file_hour_start or 0))
        self._session["seq"] += 1
        record = {"rx": rx, "session": self._session["session_id"], "seq": self._session["seq"]}
        record.update(payload)
        self._file.write(_json_line(record))
        self._file.flush()
        self._unsynced_lines += 1
        self._session["last_rx"] = rx
        if (self._unsynced_lines >= self._fsync_every_lines
                or self._clock_ms() - self._last_sync_ms >= self._fsync_interval_ms):
            self._sync_current()
        day, _ = _day_and_hour(self._file_hour_start)
        return RawLineRef(day, self._file_path.name[: -len(".jsonl")], record["session"], record["seq"], rx)

    def seal_due(self) -> Path | None:
        """Seal the open file if its hour has ended; return the manifest written, if any."""

        self._require_open()
        if self._file is not None and _hour_start(self._clock_ms()) > self._file_hour_start:
            return self._seal_current("hour_end")
        return None

    # ------------------------------------------------------------------ internals

    def _require_open(self) -> None:
        if self._lock_handle is None:
            raise ObservationStoreError("store is not open")

    def _acquire_lock(self) -> BinaryIO:
        handle = open(self.base / ".writer.lock", "a+b")
        try:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise SourceBusyError(f"{self.family}/{self.source} is held by another writer") from exc
        return handle

    def _release_lock(self) -> None:
        handle, self._lock_handle = self._lock_handle, None
        if handle is None:
            return
        try:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def _hour_dir(self, hour_start: int) -> Path:
        day, _ = _day_and_hour(hour_start)
        return self.raw_dir / f"dt={day}"

    def _next_part(self, directory: Path, hour: int) -> int:
        parts = [-1]
        if directory.exists():
            for path in directory.iterdir():
                stem = path.name.split(".jsonl")[0].split(".manifest")[0]
                match = _STEM_RE.match(stem)
                if match and int(match["hour"]) == hour:
                    parts.append(int(match["part"] or 0))
        return max(parts) + 1

    def _open_file(self, hour_start: int) -> None:
        directory = self._hour_dir(hour_start)
        directory.mkdir(parents=True, exist_ok=True)
        _, hour = _day_and_hour(hour_start)
        path = directory / f"{_stem(hour, self._next_part(directory, hour))}.jsonl"
        self._file = open(path, "xb")
        self._file_path = path
        self._file_hour_start = hour_start
        self._unsynced_lines = 0
        self._last_sync_ms = self._clock_ms()

    def _sync_current(self) -> None:
        if self._file is not None:
            self._file.flush()
            os.fsync(self._file.fileno())
            self._unsynced_lines = 0
            self._last_sync_ms = self._clock_ms()

    def _seal_current(self, sealed_by: str) -> Path | None:
        if self._file is None:
            return None
        self._sync_current()
        self._file.close()
        path, self._file, self._file_path = self._file_path, None, None
        return self._seal(path, sealed_by=sealed_by, bytes_dropped=0)

    def _seal(self, plain: Path, *, sealed_by: str, bytes_dropped: int) -> Path:
        if sealed_by not in SEALED_BY:
            raise ObservationStoreError(f"unknown sealed_by: {sealed_by!r}")
        stem = plain.name[: -len(".jsonl")]
        sealed_path = plain.with_name(stem + ".jsonl.gz")
        manifest_path = plain.with_name(stem + ".manifest.json")
        content = plain.read_bytes()
        if manifest_path.exists():
            # A previous seal wrote its manifest and stopped before removing the plain file.
            manifest = verify_sealed(manifest_path)
            if gzip.decompress(sealed_path.read_bytes()) != content:
                raise ObservationStoreError(f"{plain}: differs from its sealed copy; refusing to remove it")
            plain.unlink()
            _fsync_dir(plain.parent)
            return manifest_path
        sealed = _sealed_bytes(content)
        _write_atomic(sealed_path, sealed)
        summary = _summarize_lines(content)
        manifest = {
            "schema": MANIFEST_SCHEMA,
            "family": self.family,
            "source": self.source,
            "raw_file": sealed_path.name,
            "sealed_sha256": _sha256(sealed),
            "sealed_bytes": len(sealed),
            "content_sha256": _sha256(content),
            "content_bytes": len(content),
            **summary,
            "collector_commit": self.collector_commit,
            "profile_version": self.profile_version,
            "sealed_by": sealed_by,
            "bytes_dropped": bytes_dropped,
            "sealed_at": self._clock_ms(),
        }
        _write_atomic(manifest_path, canonical_bytes(manifest, profile="sorted-compact-ascii-v1", allow_nan=False) + b"\n")
        verify_sealed(manifest_path)
        plain.unlink()
        _fsync_dir(plain.parent)
        return manifest_path

    def _append_session_record(self, record: Mapping[str, Any], at_ms: int) -> None:
        day, _ = _day_and_hour(at_ms)
        _append_durable(self.sessions_dir / f"dt={day}.jsonl", _json_line(record))

    def _write_end(
        self,
        session_id: str,
        end_reason: str,
        *,
        ended_rx: int,
        lines: int | None,
        detected_rx: int,
        detail: Mapping[str, Any] | None,
    ) -> None:
        record: dict[str, Any] = {
            "schema": SESSION_SCHEMA,
            "event": "end",
            "session_id": session_id,
            "family": self.family,
            "source": self.source,
            "ended_rx": ended_rx,
            "end_reason": end_reason,
            "detected_rx": detected_rx,
            "lines": lines,
        }
        if detail:
            record["detail"] = dict(detail)
        self._append_session_record(record, detected_rx)
        open_marker = self.sessions_dir / "open.json"
        if open_marker.exists():
            open_marker.unlink()
            _fsync_dir(self.sessions_dir)

    def _recover(self) -> dict[str, Any]:
        report: dict[str, Any] = {"sealed": [], "bytes_dropped": 0, "unclean_session": None}
        for directory in (self.raw_dir, self.sessions_dir):
            if directory.exists():
                for leftover in sorted(directory.rglob("*.tmp")):
                    leftover.unlink()  # an interrupted atomic write; its target was never replaced
        if self.raw_dir.exists():
            for plain in sorted(self.raw_dir.rglob("*.jsonl")):
                data = plain.read_bytes()
                keep = _complete_prefix_length(data)
                dropped = len(data) - keep
                if dropped:
                    with open(plain, "r+b") as handle:
                        handle.truncate(keep)
                        handle.flush()
                        os.fsync(handle.fileno())
                manifest = self._seal(plain, sealed_by="recovery", bytes_dropped=dropped)
                report["sealed"].append(str(manifest.relative_to(self.base)))
                report["bytes_dropped"] += dropped
        open_marker = self.sessions_dir / "open.json"
        if open_marker.exists():
            marker = json.loads(open_marker.read_text(encoding="utf-8"))
            session_id, started = marker["session_id"], marker["started_rx"]
            last_rx, lines = self._last_rx_of(session_id, started)
            now = self._clock_ms()
            self._write_end(
                session_id, "unclean_stop",
                ended_rx=started if last_rx is None else last_rx,
                lines=lines, detected_rx=now, detail={"recovered_by": "open"},
            )
            report["unclean_session"] = {"session_id": session_id, "ended_rx": started if last_rx is None else last_rx}
        return report

    def _last_rx_of(self, session_id: str, started_rx: int) -> tuple[int | None, int]:
        """The last ``rx`` and the line count of ``session_id``, from the sealed manifests since it started."""

        first_day, _ = _day_and_hour(started_rx)
        last_rx: int | None = None
        lines = 0
        if not self.raw_dir.exists():
            return None, 0
        for directory in sorted(self.raw_dir.iterdir()):
            if not directory.name.startswith("dt=") or directory.name[3:] < first_day:
                continue
            for manifest_path in sorted(directory.glob("*.manifest.json")):
                entry = json.loads(manifest_path.read_text(encoding="utf-8"))["sessions"].get(session_id)
                if entry:
                    lines += entry["lines"]
                    last_rx = entry["last_rx"] if last_rx is None else max(last_rx, entry["last_rx"])
        return last_rx, lines
