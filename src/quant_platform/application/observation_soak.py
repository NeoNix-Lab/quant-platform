"""The soak evidence of the observational collectors (ADR-0076 section 10; atom ``Q10``).

Two steps, both read-only on the tier:

- :func:`sample` takes one reading: free and total bytes of the observational
  root, bytes per family under it, and for each running collector process (found
  in ``/proc`` by its command line ``observation_collector.py --family <f>``) its
  pid, CPU seconds and resident memory. The tool appends one reading per line.
- :func:`report` turns the readings of a window, plus what the tier itself holds
  (sessions, end reasons, gaps, sealed hours, lines and failed samples, through
  :meth:`ObservationReader.coverage`), into one evidence document: disk growth
  per family and per day, CPU and memory per collector, restarts (a change of
  pid), and coverage per source. It states what it measured and nothing else.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import os
from pathlib import Path
import shutil
from typing import Any

from quant_platform.observations.reader import ObservationReader
from quant_platform.observations.store import FAMILIES

SOAK_SCHEMA = "observation-soak-evidence-v1"
SAMPLE_SCHEMA = "observation-soak-sample-v1"
_DAY_MS = 86_400_000


def _clock_ticks() -> int:
    try:
        return int(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, ValueError, OSError):  # pragma: no cover - not Linux
        return 100


def _tree_bytes(path: Path) -> int:
    total = 0
    if not path.is_dir():
        return 0
    for directory, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(directory) / name).stat().st_size
            except FileNotFoundError:  # sealed and removed between the listing and the stat
                continue
    return total


def collector_processes(proc_root: Path | str = "/proc") -> dict[str, dict[str, int]]:
    """Running collectors by family: pid, CPU seconds (user + system) and resident bytes."""

    proc = Path(proc_root)
    ticks = _clock_ticks()
    found: dict[str, dict[str, int]] = {}
    if not proc.is_dir():
        return found
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            stat = (entry / "stat").read_text(encoding="ascii")
            status = (entry / "status").read_text(encoding="ascii")
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        args = [a.decode("utf-8", "replace") for a in argv if a]
        if not any(a.endswith("observation_collector.py") for a in args) or "--family" not in args:
            continue
        index = args.index("--family") + 1
        if index >= len(args):
            continue
        # stat: "pid (comm) state ..." - fields after the closing parenthesis; utime and stime are 14 and 15.
        fields = stat[stat.rindex(")") + 2:].split()
        cpu = (int(fields[11]) + int(fields[12])) / ticks
        rss = next((int(line.split()[1]) * 1024 for line in status.splitlines() if line.startswith("VmRSS:")), 0)
        found[args[index]] = {"pid": int(entry.name), "cpu_seconds": round(cpu, 2), "rss_bytes": rss}
    return found


def sample(root: Path | str, *, at_ms: int, proc_root: Path | str = "/proc") -> dict[str, Any]:
    """One reading of the root's disk and the collectors' processes."""

    root = Path(root)
    usage = shutil.disk_usage(root)
    families = {family: _tree_bytes(root / family) for family in FAMILIES}
    return {"schema": SAMPLE_SCHEMA, "at": at_ms, "free_bytes": usage.free, "total_bytes": usage.total,
            "family_bytes": families, "imports_bytes": _tree_bytes(root / "_imports"),
            "processes": collector_processes(proc_root)}


def _processes(samples: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    families = sorted({f for s in samples for f in s["processes"]})
    for family in families:
        pids: list[int] = []
        rates: list[float] = []
        rss: list[int] = []
        missing = 0
        previous = None
        for item in samples:
            process = item["processes"].get(family)
            if process is None:
                missing += 1
                previous = None
                continue
            if not pids or pids[-1] != process["pid"]:
                pids.append(process["pid"])
            rss.append(process["rss_bytes"])
            if previous is not None and previous[1]["pid"] == process["pid"] and item["at"] > previous[0]:
                rates.append((process["cpu_seconds"] - previous[1]["cpu_seconds"]) / ((item["at"] - previous[0]) / 1000))
            previous = (item["at"], process)
        out[family] = {
            "samples_running": len(samples) - missing, "samples_not_running": missing,
            "processes": len(pids), "restarts": max(len(pids) - 1, 0),
            "cpu_percent_mean": round(100 * sum(rates) / len(rates), 2) if rates else None,
            "cpu_percent_max": round(100 * max(rates), 2) if rates else None,
            "rss_bytes_max": max(rss, default=None),
        }
    return out


def report(root: Path | str, samples: Iterable[Mapping[str, Any]], *, start: int, end: int,
           as_of: int | None = None, reader: ObservationReader | None = None) -> dict[str, Any]:
    """The soak evidence over ``[start, end)``: disk, processes and the tier's own coverage."""

    if start >= end:
        raise ValueError("the window must be [start, end) with start < end")
    window = sorted((s for s in samples if s.get("schema") == SAMPLE_SCHEMA and start <= s["at"] < end),
                    key=lambda s: s["at"])
    if len(window) < 2:
        raise ValueError("the window holds fewer than two samples")
    first, last = window[0], window[-1]
    span_ms = last["at"] - first["at"]
    per_day = _DAY_MS / span_ms
    disk = {
        "first_at": first["at"], "last_at": last["at"], "free_bytes_first": first["free_bytes"],
        "free_bytes_last": last["free_bytes"], "total_bytes": last["total_bytes"],
        "families": {
            family: {"bytes_first": first["family_bytes"].get(family, 0), "bytes_last": last["family_bytes"].get(family, 0),
                     "bytes_per_day": round((last["family_bytes"].get(family, 0)
                                             - first["family_bytes"].get(family, 0)) * per_day)}
            for family in FAMILIES
        },
    }
    growth = sum(v["bytes_per_day"] for v in disk["families"].values())
    disk["bytes_per_day_total"] = growth
    disk["days_to_exhaust_free"] = round(last["free_bytes"] / growth, 1) if growth > 0 else None
    reader = reader or ObservationReader(root)
    coverage = {family: reader.coverage(family=family, sources=None, start=start, end=end, as_of=as_of)["sources"]
                for family in FAMILIES}
    return {
        "schema": SOAK_SCHEMA, "start": start, "end": end, "samples": len(window),
        "sampled_span_ms": span_ms, "disk": disk, "processes": _processes(window), "coverage": coverage,
    }


__all__ = ["SAMPLE_SCHEMA", "SOAK_SCHEMA", "collector_processes", "report", "sample"]
