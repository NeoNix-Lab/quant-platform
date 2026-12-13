#!/usr/bin/env python3
"""Q01 observational store core (ADR-0076 sections 2 and 4)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from quant_platform.application.observation_pressure import observation_pressure_reading
from quant_platform.observations import (
    FAMILIES,
    LARGE_FAMILIES,
    ObservationStoreError,
    PressureReading,
    SourceBusyError,
    SourceStore,
    acquisition_allowed,
    verify_sealed,
)
from quant_platform.observations import pressure_gate, store as store_module
from quant_platform.operations.capacity import CapacityObservation, CapacityUnavailable, StorageRoot
from quant_platform.operations.pressure import PressurePolicyDefinition

SYNCED = {"synchronized": True, "offset_ms": 1}


def ms(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp() * 1000)


class Clock:
    def __init__(self, start: str) -> None:
        self.now = ms(start)

    def __call__(self) -> int:
        return self.now

    def set(self, text: str) -> None:
        self.now = ms(text)


def lines_of(gz_path: Path) -> list[dict]:
    return [json.loads(line) for line in gzip.decompress(gz_path.read_bytes()).splitlines()]


def session_records(base: Path) -> list[dict]:
    records = []
    for path in sorted((base / "sessions").glob("dt=*.jsonl")):
        records.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines())
    return records


def all_files(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def simulate_crash(store: SourceStore, torn: bytes = b"") -> None:
    """Leave the store as a killed process would: open file unsealed, session open, lock released."""

    if torn:
        store._file.write(torn)
    store._file.flush()
    store._file.close()
    store._file = None
    store._release_lock()


class ObservationStoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "observational"
        self.clock = Clock("2026-12-13T10:15:00")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def make(self, family: str = "liquidation", source: str = "bybit-linear", **kwargs) -> SourceStore:
        return SourceStore(
            self.root, family, source,
            collector_commit="abc1234", profile_version="bybit-linear-liquidation-v1",
            clock_ms=self.clock, **kwargs,
        )


class RawLineTests(ObservationStoreTestCase):
    def test_lines_carry_rx_session_seq_and_the_payload_unchanged_and_the_seal_matches_its_manifest(self):
        payload = {"msg": {"topic": "allLiquidation.BTCUSDT", "data": [{"p": "100000.5", "v": "0.010", "S": "Buy"}]}}
        with self.make() as store:
            session = store.start_session(SYNCED)
            for second in range(3):
                self.clock.now += 1000
                ref = store.append(payload)
            self.assertEqual((ref.seq, ref.session_id, ref.day, ref.stem), (3, session, "2026-12-13", "10"))
        directory = self.root / "liquidation" / "bybit-linear" / "raw" / "dt=2026-12-13"
        self.assertEqual(sorted(p.name for p in directory.iterdir()), ["10.jsonl.gz", "10.manifest.json"])
        lines = lines_of(directory / "10.jsonl.gz")
        self.assertEqual([line["seq"] for line in lines], [1, 2, 3])
        self.assertEqual({line["session"] for line in lines}, {session})
        self.assertEqual([line["rx"] for line in lines], [ms("2026-12-13T10:15:01"), ms("2026-12-13T10:15:02"), ms("2026-12-13T10:15:03")])
        for line in lines:
            self.assertEqual({k: v for k, v in line.items() if k not in {"rx", "session", "seq"}}, payload)
        manifest = verify_sealed(directory / "10.manifest.json")
        self.assertEqual(manifest["line_count"], 3)
        self.assertEqual(manifest["sealed_by"], "stop")
        self.assertEqual(manifest["bytes_dropped"], 0)
        self.assertEqual(manifest["sessions"][session]["lines"], 3)
        self.assertEqual((manifest["collector_commit"], manifest["profile_version"]), ("abc1234", "bybit-linear-liquidation-v1"))
        self.assertEqual(manifest["sealed_at"], self.clock.now)

    def test_refusals(self):
        with self.assertRaises(ObservationStoreError):
            self.make(family="trades")
        for source in ("Bybit", "bybit_linear", "", "-x", "../up"):
            with self.assertRaises(ObservationStoreError):
                self.make(source=source)
        with self.make() as store:
            with self.assertRaisesRegex(ObservationStoreError, "open session"):
                store.append({"msg": 1})
            store.start_session(SYNCED)
            for key in ("rx", "session", "seq"):
                with self.assertRaisesRegex(ObservationStoreError, "reserved"):
                    store.append({key: 1})
            with self.assertRaisesRegex(ObservationStoreError, "already open"):
                store.start_session(SYNCED)
            with self.assertRaisesRegex(ObservationStoreError, "not allowed"):
                store.end_session("unclean_stop")
        with self.make() as store:
            with self.assertRaisesRegex(ObservationStoreError, "synchronized"):
                store.start_session({})

    def test_every_family_of_the_adr_is_accepted(self):
        self.assertEqual(FAMILIES, ("liquidation", "perp-oi", "option-chain", "depth-sample", "kline-1m"))
        for family in FAMILIES:
            with self.make(family=family) as store:
                store.start_session(SYNCED)
                store.append({"msg": family})

    def test_writes_stay_under_the_root(self):
        with self.make() as store:
            store.start_session(SYNCED)
            store.append({"msg": 1})
        outside = [p for p in self.tmp.rglob("*") if p.is_file() and self.root not in p.parents]
        self.assertEqual(outside, [])


class LockTests(ObservationStoreTestCase):
    def test_a_second_writer_of_the_same_source_is_refused_and_other_sources_are_free(self):
        first = self.make()
        first.open()
        try:
            with self.assertRaises(SourceBusyError):
                self.make().open()
            with self.make(source="binance-usdm"):
                pass
        finally:
            first.close()
        with self.make():
            pass


class SealTests(ObservationStoreTestCase):
    def test_an_hour_change_seals_the_previous_hour_and_seal_due_seals_a_quiet_hour(self):
        with self.make() as store:
            store.start_session(SYNCED)
            self.clock.set("2026-12-13T10:59:59.900")
            store.append({"msg": "a"})
            self.clock.set("2026-12-13T11:00:00.100")
            store.append({"msg": "b"})
            directory = store.raw_dir / "dt=2026-12-13"
            self.assertEqual(verify_sealed(directory / "10.manifest.json")["sealed_by"], "hour_end")
            self.assertTrue((directory / "11.jsonl").exists())
            self.clock.set("2026-12-13T11:30:00")
            self.assertIsNone(store.seal_due())
            self.clock.set("2026-12-13T12:00:00")
            self.assertEqual(store.seal_due(), directory / "11.manifest.json")
            self.assertEqual(verify_sealed(directory / "11.manifest.json")["line_count"], 1)

    def test_a_midnight_crossing_seals_into_the_day_of_each_line(self):
        self.clock.set("2026-12-13T23:59:59")
        with self.make() as store:
            store.start_session(SYNCED)
            store.append({"msg": "a"})
            self.clock.set("2026-12-14T00:00:01")
            store.append({"msg": "b"})
        self.assertTrue((store.raw_dir / "dt=2026-12-13" / "23.manifest.json").exists())
        self.assertTrue((store.raw_dir / "dt=2026-12-14" / "00.manifest.json").exists())

    def test_sealing_is_deterministic_and_a_seal_interrupted_before_removing_the_plain_file_completes(self):
        with self.make() as store:
            store.start_session(SYNCED)
            store.append({"msg": "a"})
        directory = store.raw_dir / "dt=2026-12-13"
        before = all_files(self.root)
        content = gzip.decompress((directory / "10.jsonl.gz").read_bytes())
        self.assertEqual(store_module._sealed_bytes(content), (directory / "10.jsonl.gz").read_bytes())
        # The process died after the manifest was written and before the plain file was removed.
        (directory / "10.jsonl").write_bytes(content)
        with self.make() as again:
            self.assertEqual(again.recovery_report["bytes_dropped"], 0)
        after = all_files(self.root)
        for name, data in before.items():
            if "raw" in name:
                self.assertEqual(after[name], data, name)
        self.assertFalse((directory / "10.jsonl").exists())

    def test_a_plain_file_that_differs_from_its_sealed_copy_is_refused_not_removed(self):
        with self.make() as store:
            store.start_session(SYNCED)
            store.append({"msg": "a"})
        plain = store.raw_dir / "dt=2026-12-13" / "10.jsonl"
        plain.write_bytes(b'{"rx":1,"session":"x","seq":1}\n')
        with self.assertRaisesRegex(ObservationStoreError, "differs from its sealed copy"):
            self.make().open()
        self.assertTrue(plain.exists())

    def test_verify_detects_tampering(self):
        with self.make() as store:
            store.start_session(SYNCED)
            store.append({"msg": "a"})
            store.append({"msg": "b"})
        manifest_path = store.raw_dir / "dt=2026-12-13" / "10.manifest.json"
        sealed = manifest_path.with_name("10.jsonl.gz")
        original = sealed.read_bytes()
        sealed.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        with self.assertRaisesRegex(ObservationStoreError, "sealed bytes"):
            verify_sealed(manifest_path)
        sealed.write_bytes(original)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["line_count"] = 3
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ObservationStoreError, "line_count"):
            verify_sealed(manifest_path)


class SessionAndRecoveryTests(ObservationStoreTestCase):
    def test_session_records_and_clean_stop(self):
        with self.make() as store:
            session = store.start_session({"synchronized": None}, detail={"url": "wss://example"})
            store.append({"msg": 1})
            self.clock.now += 5000
            store.end_session("disconnect", detail={"close_code": 1006})
            second = store.start_session(SYNCED)
        records = session_records(store.base)
        self.assertEqual([(r["event"], r["session_id"]) for r in records],
                         [("start", session), ("end", session), ("start", second), ("end", second)])
        self.assertEqual(records[0]["clock"], {"synchronized": None})
        self.assertEqual(records[1]["end_reason"], "disconnect")
        self.assertEqual(records[1]["lines"], 1)
        self.assertEqual(records[1]["detail"], {"close_code": 1006})
        self.assertEqual(records[3]["end_reason"], "clean_stop")
        self.assertFalse((store.sessions_dir / "open.json").exists())

    def test_recovery_truncates_the_torn_line_seals_it_and_ends_the_session_at_its_last_rx(self):
        store = self.make()
        store.open()
        session = store.start_session(SYNCED)
        for _ in range(3):
            self.clock.now += 1000
            store.append({"msg": "x"})
        last_rx = self.clock.now
        torn = b'{"rx":99,"session":"' + session.encode() + b'","seq":4,"msg":"x'
        simulate_crash(store, torn)
        self.clock.set("2026-12-13T14:00:00")  # restarted hours later
        with self.make() as again:
            report = again.recovery_report
            self.assertEqual(report["bytes_dropped"], len(torn))
            self.assertEqual(report["unclean_session"], {"session_id": session, "ended_rx": last_rx})
        manifest = verify_sealed(again.raw_dir / "dt=2026-12-13" / "10.manifest.json")
        self.assertEqual((manifest["sealed_by"], manifest["bytes_dropped"], manifest["line_count"]), ("recovery", len(torn), 3))
        end = [r for r in session_records(again.base) if r["event"] == "end" and r["session_id"] == session]
        self.assertEqual(len(end), 1)
        self.assertEqual(end[0]["end_reason"], "unclean_stop")
        self.assertEqual(end[0]["ended_rx"], last_rx)  # never the restart instant
        self.assertEqual(end[0]["detected_rx"], ms("2026-12-13T14:00:00"))
        self.assertEqual(end[0]["lines"], 3)

    def test_recovery_of_a_session_without_lines_ends_it_at_its_start(self):
        store = self.make()
        store.open()
        session = store.start_session(SYNCED)
        started = self.clock.now
        store._release_lock()
        self.clock.now += 60_000
        with self.make() as again:
            self.assertEqual(again.recovery_report["unclean_session"], {"session_id": session, "ended_rx": started})

    def test_a_restart_within_a_sealed_hour_writes_the_next_part_and_never_touches_sealed_files(self):
        with self.make() as store:
            store.start_session(SYNCED)
            store.append({"msg": 1})
        sealed_before = all_files(self.root / "liquidation" / "bybit-linear" / "raw")
        self.clock.now += 1000
        store = self.make()
        store.open()
        store.start_session(SYNCED)
        store.append({"msg": 2})
        simulate_crash(store)
        self.clock.now += 1000
        with self.make() as again:
            again.start_session(SYNCED)
            again.append({"msg": 3})
        directory = self.root / "liquidation" / "bybit-linear" / "raw" / "dt=2026-12-13"
        self.assertEqual(sorted(p.name for p in directory.glob("*.manifest.json")),
                         ["10.manifest.json", "10.p1.manifest.json", "10.p2.manifest.json"])
        self.assertEqual(verify_sealed(directory / "10.p1.manifest.json")["sealed_by"], "recovery")
        self.assertEqual(verify_sealed(directory / "10.p2.manifest.json")["sealed_by"], "stop")
        after = all_files(self.root / "liquidation" / "bybit-linear" / "raw")
        for name, data in sealed_before.items():
            self.assertEqual(after[name], data, name)

    def test_leftover_temporary_files_are_removed_and_their_targets_kept(self):
        with self.make() as store:
            store.start_session(SYNCED)
            store.append({"msg": 1})
        directory = store.raw_dir / "dt=2026-12-13"
        (directory / "10.manifest.json.tmp").write_bytes(b"partial")
        with self.make():
            pass
        self.assertFalse((directory / "10.manifest.json.tmp").exists())
        verify_sealed(directory / "10.manifest.json")


def gate_table_holds(gate) -> bool:
    """The ADR-0076 section 2 table: exhausted stops all, critical (and unavailable) stop the large families."""

    expected = {
        "NORMAL": set(FAMILIES),
        "PRESSURE": set(FAMILIES),
        "CRITICAL": set(FAMILIES) - {"option-chain", "depth-sample"},
        "UNAVAILABLE": set(FAMILIES) - {"option-chain", "depth-sample"},
        "EXHAUSTED": set(),
    }
    return all(
        {f for f in FAMILIES if gate(f, PressureReading(state))} == allowed
        for state, allowed in expected.items()
    )


class PressureTests(ObservationStoreTestCase):
    def test_the_gate_follows_the_adr_table(self):
        self.assertEqual(LARGE_FAMILIES, frozenset({"option-chain", "depth-sample"}))
        self.assertTrue(gate_table_holds(acquisition_allowed))
        with self.assertRaises(ValueError):
            PressureReading("FULL")

    def test_a_stopped_family_ends_its_session_pressure_and_a_small_family_keeps_collecting(self):
        reading = PressureReading("CRITICAL", "decision-1")
        with self.make(family="option-chain", source="deribit") as large, self.make() as small:
            large_session = large.start_session(SYNCED)
            small.start_session(SYNCED)
            self.assertFalse(large.apply_pressure(reading))
            self.assertIsNone(large.session_id)
            self.assertTrue(small.apply_pressure(reading))
            self.assertIsNotNone(small.session_id)
            self.assertFalse(small.apply_pressure(PressureReading("EXHAUSTED", "decision-2")))
        end = [r for r in session_records(large.base) if r["event"] == "end"]
        self.assertEqual(end[0]["session_id"], large_session)
        self.assertEqual(end[0]["end_reason"], "pressure")
        self.assertEqual(end[0]["detail"]["pressure"], {"state": "CRITICAL", "decision_identity": "decision-1", "detail": None})
        self.assertFalse(large.raw_dir.exists())  # nothing was acquired, nothing was written or deleted

    def test_application_reading_composes_k04_and_k05(self):
        policy = PressurePolicyDefinition(
            max_capacity_observation_age=timedelta(minutes=5),
            pressure_available_bytes=1000, critical_available_bytes=500, exhausted_available_bytes=100,
        )
        root = StorageRoot("hot", self.root)
        now = datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc)

        def observed(available):
            return lambda r: CapacityObservation(r.storage_root_id, r.root_path, now, 10_000, 10_000 - available, available)

        for available, state in ((5000, "NORMAL"), (800, "PRESSURE"), (300, "CRITICAL"), (50, "EXHAUSTED")):
            reading = observation_pressure_reading(policy, root, as_of=now, _observe=observed(available))
            self.assertEqual(reading.state, state)
            self.assertIsNotNone(reading.decision_identity)
        unavailable = observation_pressure_reading(
            policy, root, as_of=now, _observe=lambda r: CapacityUnavailable(r.storage_root_id, r.root_path, "root missing"),
        )
        self.assertEqual((unavailable.state, unavailable.detail), ("UNAVAILABLE", "capacity_unavailable"))


class MutationChecks(ObservationStoreTestCase):
    def test_a_wrong_seal_digest_is_caught_before_the_plain_file_is_removed(self):
        real = store_module._sha256
        calls = []

        def corrupt(data):
            calls.append(1)
            return "0" * 64 if len(calls) == 1 else real(data)

        with self.make() as store:
            store.start_session(SYNCED)
            store.append({"msg": 1})
            with patch.object(store_module, "_sha256", corrupt):
                with self.assertRaisesRegex(ObservationStoreError, "sealed bytes"):
                    store._seal_current("hour_end")
        self.assertTrue((store.raw_dir / "dt=2026-12-13" / "10.jsonl").exists())

    def test_a_wrong_truncation_point_is_caught(self):
        store = self.make()
        store.open()
        store.start_session(SYNCED)
        store.append({"msg": 1})
        simulate_crash(store, b'{"rx":1,"sess')
        with patch.object(store_module, "_complete_prefix_length", lambda data: len(data)):
            with self.assertRaises(ValueError):  # the torn line is not JSON: sealing refuses it
                self.make().open()

    def test_mutated_pressure_gates_are_detected(self):
        mutants = (
            lambda f, r: r.state != "EXHAUSTED" or True,                      # exhausted stops nothing
            lambda f, r: r.state not in {"EXHAUSTED", "CRITICAL"},           # critical stops everything
            lambda f, r: r.state != "EXHAUSTED",                             # critical stops nothing
            lambda f, r: r.state not in {"EXHAUSTED"} and not (r.state == "CRITICAL" and f in LARGE_FAMILIES),
                                                                             # unavailable treated as normal
        )
        for mutant in mutants:
            self.assertFalse(gate_table_holds(mutant))
        with patch.object(pressure_gate, "LARGE_FAMILIES", frozenset()):
            self.assertFalse(gate_table_holds(acquisition_allowed))


if __name__ == "__main__":
    result = unittest.main(verbosity=2, exit=False)
    raise SystemExit(0 if result.result.wasSuccessful() else 1)
