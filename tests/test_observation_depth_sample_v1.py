"""ADR-0076 Q05: the ``depth-sample`` polling family (profiles, decoder, collector, normalization, read).

No network: every response is a recorded payload of the venues
(``tests/fixtures/observations/depth_sample_responses_v1.jsonl``, captured 2026-12-13).
"""

from __future__ import annotations

import asyncio
import gzip
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import pyarrow.parquet as pq

from quant_platform.application.observation_collector import CollectorTuning, run_family, run_polling_source
from quant_platform.application.observation_normalize import normalize_pending
from quant_platform.observations import PressureReading, SourceStore
from quant_platform.observations import depth_sample
from quant_platform.observations.depth_sample import PROFILES, decode, failure
from quant_platform.observations.reader import ObservationReader

FIXTURE = ROOT / "tests" / "fixtures" / "observations" / "depth_sample_responses_v1.jsonl"
RESPONSES = {(r["source"], r["note"]): r for r in
             (json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines())}
NORMAL = PressureReading("NORMAL", "d-normal")
CRITICAL = PressureReading("CRITICAL", "d-critical")
CLOCK = {"synchronized": True}
T0 = 1797195100000  # 2026-12-13T22:11:40Z, just after the recorded snapshots
FAST = CollectorTuning(pressure_check_seconds=3600, backoff_initial_seconds=0, backoff_max_seconds=0,
                       pressure_retry_seconds=0, live_seconds=0)


def body(source: str, note: str = "ok") -> dict:
    return json.loads(RESPONSES[(source, note)]["body_text"])


def line_of(source: str, note: str = "ok", *, rx: int = T0) -> dict:
    recorded = RESPONSES[(source, note)]
    return {
        "rx": rx, "session": "s1", "seq": 1,
        "request": {"kind": "live", "acquisition": "live", "url": PROFILES[source].live_url,
                    "requested_at": rx - 80, "window": None},
        "status": recorded["status"], "body": json.loads(recorded["body_text"]),
    }


class Clock:
    def __init__(self, start: int = T0, step: int = 1000):
        self.now, self.step = start, step

    def __call__(self) -> int:
        self.now += self.step
        return self.now


class FakeFetch:
    def __init__(self, stop: asyncio.Event, *, limit: int, script: dict | None = None):
        self.stop, self.limit, self.script = stop, limit, {k: list(v) for k, v in (script or {}).items()}
        self.urls: list[str] = []

    async def __call__(self, url: str):
        self.urls.append(url)
        if len(self.urls) >= self.limit:
            self.stop.set()
        source = "bybit-linear" if "bybit" in url else "binance-usdm"
        notes = self.script.get(source)
        note = notes.pop(0) if notes else "ok"
        if note == "transport":
            return None, None, "URLError: <urlopen error timed out>"
        recorded = RESPONSES[(source, note)]
        return recorded["status"], recorded["body_text"].encode("utf-8"), None


class ProfileTests(unittest.TestCase):
    def test_two_sources_every_ten_seconds_with_a_stated_depth(self):
        self.assertEqual(set(PROFILES), {"bybit-linear", "binance-usdm"})
        for profile in PROFILES.values():
            self.assertEqual((profile.instrument, profile.depth_levels, profile.live_seconds),
                             ("BTCUSDT", 500, 10.0))
            self.assertIn("limit=500", profile.live_url)
            self.assertEqual((profile.price_unit, profile.size_unit), ("quote", "base"))
            self.assertIsNone(profile.history_endpoint)
            self.assertTrue(any("ADR-0070" in limit for limit in profile.known_limits))

    def test_the_recorded_depth_covers_a_tenth_of_a_percent_of_mid(self):
        for source in PROFILES:
            (row,) = decode(PROFILES[source], line_of(source))
            mid = (float(row["best_bid"]) + float(row["best_ask"])) / 2
            self.assertGreater((mid - float(row["bids"][-1][0])) / mid, 0.001, source)
            self.assertGreater((float(row["asks"][-1][0]) - mid) / mid, 0.001, source)


class DecoderTests(unittest.TestCase):
    def test_bybit_sample_keeps_levels_ids_and_stated_times(self):
        line = line_of("bybit-linear")
        (row,) = decode(PROFILES["bybit-linear"], line)
        result = line["body"]["result"]
        self.assertEqual(row["observation"], "sample")
        self.assertEqual(row["bids"], result["b"])
        self.assertEqual(row["asks"], result["a"])
        self.assertEqual((row["bid_levels"], row["ask_levels"]), (500, 500))
        self.assertEqual((row["best_bid"], row["best_ask"]), (result["b"][0][0], result["a"][0][0]))
        self.assertLess(float(row["best_bid"]), float(row["best_ask"]))
        self.assertEqual((row["source_ts"], row["source_ts_kind"]), (result["ts"], "snapshot_time"))
        self.assertEqual((row["venue_update_id"], row["venue_seq"]), (str(result["u"]), str(result["seq"])))
        self.assertEqual(row["venue_detail"], {"times": {"ts": result["ts"], "cts": result["cts"],
                                                          "time": line["body"]["time"]}})
        self.assertEqual((row["received_at"], row["requested_at"]), (T0, T0 - 80))
        self.assertEqual(row["decoder_version"], "depth-sample-decoder-v1")

    def test_binance_sample_names_the_requested_instrument_and_transaction_time(self):
        line = line_of("binance-usdm")
        (row,) = decode(PROFILES["binance-usdm"], line)
        stated = line["body"]
        self.assertEqual(row["instrument"], "BTCUSDT")
        self.assertEqual((row["bids"], row["asks"]), (stated["bids"], stated["asks"]))
        self.assertEqual((row["source_ts"], row["source_ts_kind"]), (stated["T"], "transaction_time"))
        self.assertEqual((row["venue_update_id"], row["venue_seq"]), (str(stated["lastUpdateId"]), None))
        self.assertEqual(row["venue_detail"], {"times": {"T": stated["T"], "E": stated["E"]}})

    def test_a_sample_is_never_a_book_event(self):
        for source in PROFILES:
            (row,) = decode(PROFILES[source], line_of(source))
            self.assertNotIn("schema", row)
            self.assertFalse(any("l2-book-event" in str(value) for value in row.values()))

    def test_failed_requests_decode_to_nothing_and_are_failed_samples(self):
        for source, (status, code) in {"bybit-linear": (200, "10001"), "binance-usdm": (400, "-1121")}.items():
            line = line_of(source, "venue_error")
            self.assertEqual(decode(PROFILES[source], line), [])
            sample = failure(PROFILES[source], line)
            self.assertEqual((sample["status"], sample["venue_code"], sample["received_at"]), (status, code, T0))
            self.assertIsNone(failure(PROFILES[source], line_of(source)))

    def test_another_instrument_is_not_returned(self):
        line = line_of("bybit-linear")
        line["body"]["result"]["s"] = "ETHUSDT"
        self.assertEqual(decode(PROFILES["bybit-linear"], line), [])


class CollectorTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "observational"

    def tearDown(self):
        self._tmp.cleanup()

    def collect(self, source, *, limit, script=None, pressure=lambda: NORMAL, clock=None, profile=None):
        clock = clock or Clock()
        profile = profile or PROFILES[source]
        store = SourceStore(self.root, "depth-sample", source, collector_commit="c0ffee",
                            profile_version=profile.profile_version, clock_ms=clock)

        async def go():
            stop = asyncio.Event()
            fetch = FakeFetch(stop, limit=limit, script=script)
            store.open()
            try:
                await asyncio.wait_for(run_polling_source(
                    store, profile, stop=stop, pressure=pressure, fetch=fetch,
                    clock_state=lambda: CLOCK, tuning=FAST, clock_ms=clock), timeout=20)
            finally:
                store.close()
            return fetch

        return store, asyncio.run(go())

    def raw_lines(self, store):
        lines = []
        for gz in sorted((store.base / "raw").rglob("*.jsonl.gz")):
            lines += [json.loads(x) for x in gzip.decompress(gz.read_bytes()).splitlines()]
        return lines

    def sessions(self, store):
        return [json.loads(x) for p in sorted((store.base / "sessions").glob("dt=*.jsonl"))
                for x in p.read_text(encoding="utf-8").splitlines()]


class CollectorTests(CollectorTestCase):
    def test_only_the_snapshot_is_requested_and_every_request_is_one_line(self):
        store, fetch = self.collect("bybit-linear", limit=4, script={"bybit-linear": ["ok", "venue_error", "transport"]})
        self.assertEqual(set(fetch.urls), {PROFILES["bybit-linear"].live_url})
        lines = self.raw_lines(store)
        self.assertEqual([line["status"] for line in lines], [200, 200, None, 200])
        self.assertEqual([line["request"]["acquisition"] for line in lines], ["live"] * 4)
        events = self.sessions(store)
        self.assertEqual([e["event"] for e in events], ["start", "end"])
        self.assertEqual(events[1]["end_reason"], "clean_stop")
        self.assertEqual({k: events[1]["detail"][k] for k in ("requests", "ok", "failed", "rows")},
                         {"requests": 4, "ok": 2, "failed": 2, "rows": 2})
        self.assertIsNone(events[0]["detail"]["history_endpoint"])

    def test_critical_pressure_stops_the_depth_family(self):
        calls = []

        def pressure():
            calls.append(1)
            if len(calls) > 2:
                holder[0].set()
            return CRITICAL

        holder = []
        store = SourceStore(self.root, "depth-sample", "binance-usdm", collector_commit="c",
                            profile_version="p", clock_ms=Clock())

        async def go():
            stop = asyncio.Event()
            holder.append(stop)
            fetch = FakeFetch(stop, limit=100)
            store.open()
            try:
                await asyncio.wait_for(run_polling_source(store, PROFILES["binance-usdm"], stop=stop,
                                                          pressure=pressure, fetch=fetch, clock_state=lambda: CLOCK,
                                                          tuning=FAST), timeout=20)
            finally:
                store.close()
            return fetch

        self.assertEqual(asyncio.run(go()).urls, [])
        self.assertEqual(self.sessions(store), [])

    def test_a_backfill_is_refused(self):
        store = SourceStore(self.root, "depth-sample", "bybit-linear", collector_commit="c", profile_version="p")
        store.open()
        try:
            with self.assertRaises(ValueError):
                asyncio.run(run_polling_source(store, PROFILES["bybit-linear"], stop=asyncio.Event(),
                                               pressure=lambda: NORMAL, backfill_from_ms=T0))
        finally:
            store.close()
        with self.assertRaises(ValueError):
            asyncio.run(run_family(self.root, "depth-sample", collector_commit="c", stop=asyncio.Event(),
                                   pressure=lambda: NORMAL, backfill_from_ms=T0))
        refused = subprocess.run([sys.executable, str(ROOT / "tools" / "observation_collector.py"),
                                  "--root", str(self.root.resolve()), "--family", "depth-sample",
                                  "--collector-commit", "c", "--backfill-from", "2026-12-01"],
                                 capture_output=True, text=True, timeout=60)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("with history only", refused.stderr)


class FamilyTests(CollectorTestCase):
    def test_run_family_samples_both_sources_and_normalizes_on_exit(self):
        async def go():
            stop = asyncio.Event()
            await asyncio.wait_for(run_family(self.root, "depth-sample", collector_commit="c0ffee", stop=stop,
                                              pressure=lambda: NORMAL, fetch=FakeFetch(stop, limit=6),
                                              clock_state=lambda: CLOCK, tuning=FAST), timeout=20)

        asyncio.run(go())
        for source in PROFILES:
            files = list((self.root / "depth-sample" / source / "norm" / depth_sample.DECODER_VERSION)
                         .rglob("*.parquet"))
            self.assertEqual(len(files), 1, source)
            table = pq.read_table(files[0])
            self.assertEqual(table.schema.metadata[b"observation.schema"], b"observation-depth-sample-norm-v1")
            self.assertTrue(table.num_rows >= 1)

    def test_normalized_rows_equal_the_decoder(self):
        store, _ = self.collect("binance-usdm", limit=2)
        (written,) = normalize_pending(store.base, PROFILES["binance-usdm"])
        expected = [r for line in self.raw_lines(store) for r in decode(PROFILES["binance-usdm"], line)]
        rows = pq.read_table(written).to_pylist()
        self.assertEqual(len(rows), 2)
        for got, want in zip(rows, expected):
            self.assertEqual(json.loads(got.pop("venue_detail")), want.pop("venue_detail"))
            for key in ("available_at", "raw_file", "raw_line"):
                got.pop(key)
            self.assertEqual(got, want)


class ReadTests(CollectorTestCase):
    def test_query_serves_samples_and_failed_samples(self):
        self.collect("bybit-linear", limit=3, script={"bybit-linear": ["ok", "venue_error"]})
        reader = ObservationReader(self.root, clock_ms=lambda: T0 + 7_200_000)
        result = reader.query(family="depth-sample", sources=["bybit-linear"], axis="received_at",
                              start=T0, end=T0 + 3_600_000)
        self.assertEqual([r["bid_levels"] for r in result["rows"]], [500, 500])
        self.assertEqual(len(result["failed_samples"]), 1)
        self.assertEqual(result["failed_samples"][0]["venue_code"], "10001")
        self.assertTrue(all(r["available_at"] > r["received_at"] for r in result["rows"]))
        served = {(s["family"], s["source"]): s for s in reader.sources()["sources"]}
        self.assertEqual(served[("depth-sample", "bybit-linear")]["kind"], "polling")


def decoder_holds(decode_fn) -> bool:
    """Levels and times are as the venue states them."""

    for source in PROFILES:
        line = line_of(source)
        rows = decode_fn(PROFILES[source], line)
        if len(rows) != 1:
            return False
        row = rows[0]
        stated = line["body"]["result"] if source == "bybit-linear" else line["body"]
        bids = stated["b"] if source == "bybit-linear" else stated["bids"]
        if row["bids"] != bids or row["bid_levels"] != len(bids):
            return False
        if row["source_ts"] != (stated["ts"] if source == "bybit-linear" else stated["T"]):
            return False
    return True


class MutationChecks(CollectorTestCase):
    def test_truncated_or_reordered_levels_are_detected(self):
        self.assertTrue(decoder_holds(decode))
        truncated = lambda profile, line: [r | {"bids": r["bids"][:50]} for r in decode(profile, line)]
        reordered = lambda profile, line: [r | {"bids": sorted(r["bids"], key=lambda level: float(level[0]))}
                                           for r in decode(profile, line)]
        self.assertFalse(decoder_holds(truncated))
        self.assertFalse(decoder_holds(reordered))

    def test_a_source_time_taken_from_the_receive_time_is_detected(self):
        local = lambda profile, line: [r | {"source_ts": r["received_at"]} for r in decode(profile, line)]
        self.assertFalse(decoder_holds(local))


if __name__ == "__main__":
    result = unittest.main(verbosity=2, exit=False)
    raise SystemExit(0 if result.result.wasSuccessful() else 1)
