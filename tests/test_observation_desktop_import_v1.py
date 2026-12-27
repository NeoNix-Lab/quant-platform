#!/usr/bin/env python3
"""Q09 desktop cache import (ADR-0076 section 7): recognition, originals, sessions, server preference."""

from __future__ import annotations

from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from quant_platform.application.market_data import ConsumerApiError  # noqa: E402
from quant_platform.application.observation_read_transport import (  # noqa: E402
    decode_obs_read_request, execute_obs_read,
)
from quant_platform.observations import SourceStore, desktop_import, liquidation, verify_sealed  # noqa: E402
from quant_platform.observations.desktop_import import (  # noqa: E402
    DesktopImportError, UNRECORDED_SESSION, read_ledger, run_import,
)
from quant_platform.observations.reader import ObservationReadError, ObservationReader  # noqa: E402

T0 = int(datetime(2026, 12, 25, tzinfo=timezone.utc).timestamp() * 1000)
MIN, HOUR = 60_000, 3_600_000
IMPORT_AT = T0 + 10 * HOUR
FRAMES = [json.loads(line) for line in
          (ROOT / "tests/fixtures/observations/liquidation_frames_v1.jsonl").read_text(encoding="utf-8").splitlines()]
BYBIT_MSG = json.loads([f["frame"] for f in FRAMES if f["source"] == "bybit-linear"][1])  # two BTCUSDT rows
CHAINS = {(r["source"], r["note"]): r for r in (json.loads(line) for line in (
    ROOT / "tests/fixtures/observations/option_chain_responses_v1.jsonl").read_text(encoding="utf-8").splitlines())}
WINDOW = {"family": "liquidation", "sources": ["bybit-linear"], "axis": "received_at", "start": T0,
          "end": T0 + 3 * HOUR}


class Clock:
    def __init__(self, now: int):
        self.now = now

    def __call__(self) -> int:
        return self.now


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="milliseconds")


def gz_lines(path: Path, rxs: list[int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress("".join(json.dumps({"rx": rx, "msg": BYBIT_MSG}) + "\n" for rx in rxs).encode()))


def chain_doc(at: int) -> bytes:
    responses = [{"url": r["url"], "requested_ms": at + 100 * n, "received_ms": at + 100 * n + 50,
                  "status": r["status"], "body": json.loads(r["body_text"])}
                 for n, r in enumerate(CHAINS[("deribit", "ok")]["responses"])]
    return gzip.compress(json.dumps({"venue": "deribit", "asset": "BTC", "responses": responses}).encode())


def build_cache(cache: Path) -> None:
    """bybit-linear: hours 00 and 01 sealed, hour 02 open; sessions A [00:00:05, 00:20] and B [01:00, 02:30].

    A line at 00:40 lies in no recorded session. deribit: one listed run at 00:05, one unlisted at 00:10,
    and an okx run that failed without a file. Plus a derived parquet, the OI cache, a lock and a journal.
    """

    feed = cache / "liquidations" / "raw" / "bybit_linear"
    gz_lines(feed / "dt=2026-12-25" / "00.jsonl.gz", [T0 + 10_000, T0 + 40 * MIN])
    gz_lines(feed / "dt=2026-12-25" / "01.jsonl.gz", [T0 + HOUR + 10 * MIN])
    (feed / "dt=2026-12-25" / "02.jsonl").write_text(json.dumps({"rx": T0 + 2 * HOUR + 5 * MIN, "msg": BYBIT_MSG})
                                                     + "\n", encoding="utf-8")
    (feed / "_sessions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in (
        {"feed": "bybit_linear", "opened_at": iso(T0 + 5_000), "messages": 9, "kept": 1,
         "reason": "ConnectionClosedError: no close frame received or sent", "closed_at": iso(T0 + 20 * MIN)},
        {"feed": "bybit_linear", "opened_at": iso(T0 + HOUR), "messages": 4, "kept": 2,
         "reason": "ConnectionClosedError: no close frame received or sent", "closed_at": iso(T0 + 150 * MIN)},
        {"feed": "bybit_linear", "opened_at": iso(T0 + 160 * MIN), "messages": 0, "kept": 0,
         "reason": "ConnectionClosedError: no close frame received or sent", "closed_at": iso(T0 + 170 * MIN)},
    )), encoding="utf-8")
    (cache / "liquidations" / "raw" / "_recorder.lock").write_bytes(b"")
    (cache / "liquidations" / "1m").mkdir(parents=True)
    (cache / "liquidations" / "1m" / "dt=2026-12-25.parquet").write_bytes(b"PAR1")
    (cache / "oi").mkdir()
    (cache / "oi" / "bybit_linear_btcusdt.parquet").write_bytes(b"PAR1")
    runs = cache / "options" / "deribit" / "BTC" / "dt=2026-12-25"
    runs.mkdir(parents=True)
    (runs / "000500Z.json.gz").write_bytes(chain_doc(T0 + 5 * MIN))
    (runs / "001000Z.json.gz").write_bytes(chain_doc(T0 + 10 * MIN))
    (cache / "options" / "_runs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in (
        {"run": iso(T0 + 5 * MIN), "venue": "deribit", "file": "deribit\\BTC\\dt=2026-12-25\\000500Z.json.gz"},
        {"run": iso(T0 + 5 * MIN), "venue": "okx", "file": None, "error": "URLError"},
    )), encoding="utf-8")
    (cache / "journal").mkdir()
    (cache / "journal" / "DIARIO_TRADING.md").write_text("private", encoding="utf-8")


def seal_open_hour(cache: Path) -> None:
    hour = cache / "liquidations" / "raw" / "bybit_linear" / "dt=2026-12-25" / "02.jsonl"
    hour.with_name("02.jsonl.gz").write_bytes(gzip.compress(hour.read_bytes()))
    hour.unlink()


class ImportCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.cache, self.root = base / "cache", base / "obs"
        self.root.mkdir()
        build_cache(self.cache)
        self.reader = ObservationReader(self.root, clock_ms=Clock(IMPORT_AT + HOUR))

    def tearDown(self):
        self._tmp.cleanup()

    def run_import(self, at: int = IMPORT_AT, number: int = 1):
        stamp = datetime.fromtimestamp(at / 1000, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return run_import(self.cache, self.root, host="desktop-pc", tool_commit="c0ffee", clock_ms=Clock(at),
                          import_id=f"{stamp}-{number:08x}")

    def query(self, origin, **extra):
        return self.reader.query(**(WINDOW | {"origin": origin} | extra))

    @staticmethod
    def files(ledger):
        return {entry["path"]: entry for entry in ledger["files"]}


class RecognitionTests(ImportCase):
    def test_every_file_of_the_scanned_subtrees_is_imported_or_refused_with_its_reason(self):
        ledger = self.run_import().ledger
        files = self.files(ledger)
        expected = {
            "liquidations/raw/bybit_linear/dt=2026-12-25/00.jsonl.gz": ("imported", None),
            "liquidations/raw/bybit_linear/dt=2026-12-25/01.jsonl.gz": ("imported", None),
            "liquidations/raw/bybit_linear/dt=2026-12-25/02.jsonl": ("refused", "open_hour"),
            "liquidations/raw/bybit_linear/_sessions.jsonl": ("imported", None),
            "liquidations/raw/_recorder.lock": ("refused", "not_data"),
            "liquidations/1m/dt=2026-12-25.parquet": ("refused", "derived"),
            "oi/bybit_linear_btcusdt.parquet": ("refused", "derived_without_receive_time"),
            "options/_runs.jsonl": ("imported", None),
            "options/deribit/BTC/dt=2026-12-25/000500Z.json.gz": ("imported", None),
            "options/deribit/BTC/dt=2026-12-25/001000Z.json.gz": ("refused", "run_not_listed"),
        }
        self.assertEqual({path: (e["status"], e.get("reason")) for path, e in files.items()}, expected)
        self.assertEqual(ledger["counts"], {"imported": 5, "refused": 5})
        self.assertEqual(ledger["stats"]["option-chain/okx-option"]["runs_without_file"], 1)
        self.assertEqual((ledger["host"], ledger["tool_commit"], ledger["origin"]),
                         ("desktop-pc", "c0ffee", "desktop-import"))

    def test_the_journal_is_never_read_or_copied(self):
        result = self.run_import()
        self.assertFalse(any(e["path"].startswith("journal/") for e in result.ledger["files"]))
        self.assertEqual(list(result.directory.rglob("DIARIO*")), [])

    def test_a_leftover_beside_a_sealed_hour_refuses_both(self):
        hour = self.cache / "liquidations" / "raw" / "bybit_linear" / "dt=2026-12-25"
        (hour / "01.jsonl").write_text(json.dumps({"rx": T0 + HOUR + 1, "msg": BYBIT_MSG}) + "\n", encoding="utf-8")
        files = self.files(self.run_import().ledger)
        self.assertEqual(files["liquidations/raw/bybit_linear/dt=2026-12-25/01.jsonl.gz"]["reason"],
                         "open_hour_leftover_present")
        self.assertEqual(files["liquidations/raw/bybit_linear/dt=2026-12-25/01.jsonl"]["reason"], "open_hour")

    def test_a_line_not_in_the_recorder_format_refuses_its_whole_file(self):
        path = self.cache / "liquidations" / "raw" / "bybit_linear" / "dt=2026-12-25" / "01.jsonl.gz"
        path.write_bytes(gzip.compress(b'{"rx": 1, "msg": {}, "extra": 1}\n'))
        result = self.run_import()
        entry = self.files(result.ledger)["liquidations/raw/bybit_linear/dt=2026-12-25/01.jsonl.gz"]
        self.assertEqual((entry["status"], entry["reason"]), ("refused", "unrecognized_line"))
        self.assertFalse((result.directory / "original" / entry["path"]).exists())

    def test_roots_that_contain_each_other_and_unfinished_imports_are_refused(self):
        with self.assertRaises(DesktopImportError):
            run_import(self.cache, self.cache / "obs", host="h", tool_commit="c")
        (self.root / "_imports" / "20261225T000000Z-00000009.partial").mkdir(parents=True)
        with self.assertRaisesRegex(DesktopImportError, "did not finish"):
            self.run_import()


class OriginalsAndSealTests(ImportCase):
    def test_original_bytes_are_kept_unchanged_with_their_digest(self):
        result = self.run_import()
        for entry in result.ledger["files"]:
            if entry["status"] != "imported":
                continue
            original = (self.cache / entry["path"]).read_bytes()
            kept = (result.directory / "original" / entry["path"]).read_bytes()
            self.assertEqual(kept, original)
            self.assertEqual(entry["sha256"], hashlib.sha256(original).hexdigest())
            self.assertEqual(entry["bytes"], len(original))

    def test_sealed_hours_verify_and_lines_name_their_origin_file_and_line(self):
        result = self.run_import()
        manifests = sorted(result.directory.rglob("*.manifest.json"))
        self.assertEqual(len(manifests), 3)  # liquidation 00, 01; option-chain 00
        for path in manifests:
            manifest = verify_sealed(path)
            self.assertEqual((manifest["sealed_by"], manifest["sealed_at"], manifest["collector_commit"]),
                             ("import", IMPORT_AT, "c0ffee"))
        hour0 = result.directory / "liquidation" / "bybit-linear" / "raw" / "dt=2026-12-25" / "00.jsonl.gz"
        lines = [json.loads(line) for line in gzip.decompress(hour0.read_bytes()).splitlines()]
        self.assertEqual([(x["rx"], x["origin"], x["import_line"]) for x in lines],
                         [(T0 + 10_000, "desktop-import", 1), (T0 + 40 * MIN, "desktop-import", 2)])
        self.assertEqual(lines[0]["msg"], BYBIT_MSG)
        self.assertEqual(lines[0]["import_file"], "liquidations/raw/bybit_linear/dt=2026-12-25/00.jsonl.gz")


class SessionAndReadTests(ImportCase):
    def test_sessions_come_from_desktop_records_and_lines_outside_them_cover_nothing(self):
        result = self.run_import()
        page = self.query(result.import_id)
        self.assertEqual(page["origin"], "desktop-import")
        self.assertEqual(len(page["rows"]), 6)
        self.assertTrue(all(r["origin"] == "desktop-import" and r["import_id"] == result.import_id
                            for r in page["rows"]))
        self.assertEqual([r["session_id"] for r in page["rows"]].count(UNRECORDED_SESSION), 2)
        sessions = {s["session_id"]: s for s in page["sessions"]}
        a, b = f"desktop-bybit_linear-{T0 + 5_000}", f"desktop-bybit_linear-{T0 + HOUR}"
        self.assertEqual(set(sessions), {a, f"{b}.s1"})
        self.assertEqual(sessions[a]["end_reason"], "disconnect")
        # hour 02 is open on the desktop: B's coverage stops at 02:00 in this import.
        self.assertEqual((sessions[f"{b}.s1"]["ended_rx"], sessions[f"{b}.s1"]["end_reason"]),
                         (T0 + 2 * HOUR, "import_boundary"))
        self.assertEqual([(g["start"], g["end"]) for g in page["gaps"]],
                         [(T0, T0 + 5_000), (T0 + 20 * MIN, T0 + HOUR), (T0 + 2 * HOUR, T0 + 3 * HOUR)])

    def test_a_connection_that_received_nothing_claims_no_coverage(self):
        ledger = self.run_import().ledger
        self.assertEqual(ledger["sessions_not_claimed"], [{
            "family": "liquidation", "source": "bybit-linear", "desktop_session": f"desktop-bybit_linear-{T0 + 160 * MIN}",
            "reason": "no_message_received", "interval": [T0 + 160 * MIN, T0 + 170 * MIN]}])

    def test_available_at_is_the_import_time_and_as_of_is_respected(self):
        result = self.run_import()
        page = self.query(result.import_id)
        self.assertEqual({r["available_at"] for r in page["rows"]}, {IMPORT_AT})
        self.assertEqual(self.query(result.import_id, as_of=IMPORT_AT - 1)["rows"], [])
        early = ObservationReader(self.root, clock_ms=Clock(IMPORT_AT - 1)).sources()
        self.assertEqual(early["imports"], [])

    def test_sources_lists_finished_imports_without_paths(self):
        result = self.run_import()
        (listed,) = self.reader.sources()["imports"]
        self.assertEqual((listed["import_id"], listed["available_at"], listed["host"]),
                         (result.import_id, IMPORT_AT, "desktop-pc"))
        self.assertEqual({(s["family"], s["source"], s["lines"]) for s in listed["sources"]},
                         {("liquidation", "bybit-linear", 3), ("option-chain", "deribit", 1)})
        self.assertNotIn(str(self.root), json.dumps(listed))

    def test_option_chain_runs_read_like_collected_snapshots(self):
        result = self.run_import()
        page = self.reader.query(family="option-chain", sources=["deribit"], axis="received_at", start=T0,
                                 end=T0 + HOUR, origin=result.import_id)
        self.assertGreater(len(page["rows"]), 0)
        self.assertEqual({r["received_at"] for r in page["rows"]}, {T0 + 5 * MIN + 250})
        (session,) = page["sessions"]
        self.assertEqual((session["started_rx"], session["ended_rx"]), (T0 + 5 * MIN, T0 + 5 * MIN + 250))

    def test_import_cursors_page_and_are_never_followed(self):
        result = self.run_import()
        first = self.query(result.import_id, limit=1)
        self.assertEqual(first["cursor"]["origin"], result.import_id)
        rows = list(first["rows"])
        page = first
        while not page["complete"]:
            page = self.query(result.import_id, limit=1, after=page["cursor"])
            rows.extend(page["rows"])
        self.assertEqual(rows, self.query(result.import_id)["rows"])
        with self.assertRaisesRegex(ObservationReadError, "invalid_cursor"):
            self.reader.follow(cursor=first["cursor"])
        with self.assertRaisesRegex(ObservationReadError, "invalid_cursor"):
            self.reader.query(**WINDOW, after=first["cursor"])  # an import cursor on the server
        server = self.reader.query(**WINDOW)
        with self.assertRaisesRegex(ObservationReadError, "invalid_cursor"):
            self.query(result.import_id, after=server["cursor"])

    def test_an_unknown_import_is_refused(self):
        for origin in ("nope", "20261225T000000Z-0000000a", 7):
            with self.assertRaisesRegex(ObservationReadError, "unknown_import"):
                self.query(origin)

    def test_a_tampered_import_fails_integrity(self):
        result = self.run_import()
        path = result.directory / "liquidation" / "bybit-linear" / "raw" / "dt=2026-12-25" / "01.jsonl.gz"
        path.write_bytes(gzip.compress(b'{"rx":1,"session":"x","seq":1}\n'))
        with self.assertRaisesRegex(ObservationReadError, "integrity_failure"):
            self.query(result.import_id)


class ReimportTests(ImportCase):
    def test_reimport_is_idempotent(self):
        self.run_import()
        second = self.run_import(IMPORT_AT + HOUR, 2).ledger
        files = self.files(second)
        self.assertEqual(files["liquidations/raw/bybit_linear/dt=2026-12-25/00.jsonl.gz"]["status"],
                         "already_imported")
        self.assertEqual(files["options/deribit/BTC/dt=2026-12-25/000500Z.json.gz"]["status"], "already_imported")
        self.assertEqual(second["outputs"], [])
        self.assertEqual(second["sessions"], [])

    def test_a_later_copy_adds_only_the_newly_closed_hour_and_its_coverage(self):
        first = self.run_import()
        seal_open_hour(self.cache)
        second = self.run_import(IMPORT_AT + HOUR, 2)
        self.assertEqual([(o["raw_file"], o["lines"]) for o in second.ledger["outputs"]], [("dt=2026-12-25/02", 1)])
        b = f"desktop-bybit_linear-{T0 + HOUR}"
        self.assertEqual(second.ledger["sessions"],
                         [{"family": "liquidation", "source": "bybit-linear", "desktop_session": b,
                           "segments": [[T0 + 2 * HOUR, T0 + 150 * MIN]]}])
        page = ObservationReader(self.root, clock_ms=Clock(IMPORT_AT + 2 * HOUR)).query(
            **WINDOW, origin=second.import_id)
        self.assertEqual([(s["session_id"], s["end_reason"]) for s in page["sessions"]], [(f"{b}.s1", "disconnect")])
        self.assertEqual(len(page["rows"]), 2)
        self.assertNotEqual(first.import_id, second.import_id)

    def test_a_file_changed_since_its_import_is_refused(self):
        first = self.run_import()
        gz_lines(self.cache / "liquidations" / "raw" / "bybit_linear" / "dt=2026-12-25" / "00.jsonl.gz",
                 [T0 + 10_000, T0 + 40 * MIN, T0 + 41 * MIN])
        entry = self.files(self.run_import(IMPORT_AT + HOUR, 2).ledger)[
            "liquidations/raw/bybit_linear/dt=2026-12-25/00.jsonl.gz"]
        self.assertEqual((entry["status"], entry["reason"]), ("refused", f"changed_since_import:{first.import_id}"))


class ServerPreferenceTests(ImportCase):
    def server_session(self, start: int, end: int, line_at: int) -> None:
        clock = Clock(start)
        store = SourceStore(self.root, "liquidation", "bybit-linear", collector_commit="s1",
                            profile_version=liquidation.PROFILES["bybit-linear"].profile_version, clock_ms=clock)
        store.open()
        store.start_session({"synchronized": True})
        clock.now = line_at
        store.append({"msg": BYBIT_MSG})
        clock.now = end
        store.end_session("disconnect")
        store.close()

    def test_rows_a_server_session_covers_are_dropped_and_reported_as_overlap(self):
        self.server_session(T0 + 30 * MIN, T0 + 75 * MIN, T0 + 70 * MIN)
        result = self.run_import()
        page = self.query(result.import_id)
        self.assertEqual([r["received_at"] for r in page["rows"]], [T0 + 10_000, T0 + 10_000])
        self.assertEqual(page["overlap"], [{"source": "bybit-linear", "axis": "received_at", "start": T0 + 30 * MIN,
                                            "end": T0 + 75 * MIN, "rows_dropped": 4, "failed_samples_dropped": 0}])
        server = self.reader.query(**WINDOW)
        self.assertEqual((server["origin"], len(server["rows"])), ("server", 2))
        self.assertFalse(any(s.get("origin") for s in server["sessions"]))  # never merged into server sessions


class TransportTests(ImportCase):
    BODY = {"family": "liquidation", "sources": None, "axis": "received_at", "start": T0, "end": T0 + HOUR,
            "as_of": None, "limit": None, "include_unsealed": False, "after": None}

    def test_origin_is_one_optional_key_of_query(self):
        self.assertEqual(decode_obs_read_request("query", self.BODY | {"origin": "x"})[1]["origin"], "x")
        self.assertNotIn("origin", decode_obs_read_request("query", self.BODY)[1])
        for body in (self.BODY | {"bogus": 1}, {k: v for k, v in self.BODY.items() if k != "after"}):
            with self.assertRaises(ConsumerApiError):
                decode_obs_read_request("query", body)
        with self.assertRaises(ConsumerApiError):
            decode_obs_read_request("follow", {"cursor": {}, "limit": None, "as_of": None, "origin": "x"})

    def test_an_import_query_and_an_unknown_import_over_the_handler(self):
        result = self.run_import()
        reply = execute_obs_read(self.reader, ("query", self.BODY | {"origin": result.import_id}))
        self.assertEqual((reply["delivery"], reply["data"]["origin"]), ("inline", "desktop-import"))
        with self.assertRaises(ConsumerApiError) as caught:
            execute_obs_read(self.reader, ("query", self.BODY | {"origin": "20261225T000000Z-0000000b"}))
        self.assertEqual(caught.exception.context["reason"], "unknown_import")
        self.assertEqual(len(execute_obs_read(self.reader, ("sources", {}))["data"]["imports"]), 1)

    def test_the_command_line_tool(self):
        out = subprocess.run([sys.executable, str(ROOT / "tools" / "observation_import.py"), "--cache",
                              str(self.cache), "--root", str(self.root), "--tool-commit", "c0ffee", "--host", "pc"],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        summary = json.loads(out.stdout)
        self.assertEqual(summary["refused"], {"derived": 1, "derived_without_receive_time": 1, "not_data": 1,
                                              "open_hour": 1, "run_not_listed": 1})
        self.assertEqual(read_ledger(self.root / "_imports" / summary["import_id"])["host"], "pc")


def clipping_holds() -> bool:
    with tempfile.TemporaryDirectory() as tmp:
        cache, root = Path(tmp) / "cache", Path(tmp) / "obs"
        build_cache(cache)
        ledger = run_import(cache, root, host="h", tool_commit="c", clock_ms=Clock(IMPORT_AT)).ledger
        claim = {c["desktop_session"]: c["segments"] for c in ledger["sessions"]}
        return claim.get(f"desktop-bybit_linear-{T0 + HOUR}") == [[T0 + HOUR, T0 + 2 * HOUR]]


def preference_holds() -> bool:
    case = ServerPreferenceTests("test_rows_a_server_session_covers_are_dropped_and_reported_as_overlap")
    outcome = unittest.TestResult()
    case.run(outcome)
    return outcome.wasSuccessful()


class MutationChecks(unittest.TestCase):
    def test_the_checks_hold_on_the_real_code(self):
        self.assertTrue(clipping_holds())
        self.assertTrue(preference_holds())

    def test_claiming_hours_the_import_does_not_hold_is_caught(self):
        with patch.object(desktop_import, "_subtract", lambda interval, holes: [interval]):
            self.assertFalse(clipping_holds())

    def test_serving_what_the_server_covers_is_caught(self):
        with patch.object(ObservationReader, "_sessions", lambda self, family, source, as_of: []):
            self.assertFalse(preference_holds())


if __name__ == "__main__":
    unittest.main()
