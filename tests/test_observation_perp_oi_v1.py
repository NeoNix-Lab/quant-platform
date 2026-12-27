"""ADR-0076 Q03: the ``perp-oi`` polling family (profiles, decoder, collector, normalization, read).

No network: every response is a recorded payload of the venues
(``tests/fixtures/observations/perp_oi_responses_v1.jsonl``, captured 2026-12-13).
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import pyarrow.parquet as pq

from quant_platform.application.observation_collector import CollectorTuning, run_family, run_polling_source
from quant_platform.application.observation_normalize import normalize_pending
from quant_platform.observations import PressureReading, SourceStore
from quant_platform.observations import perp_oi
from quant_platform.observations.perp_oi import BUCKET_MS, PROFILES, decode, failure, history_floor, history_pages
from quant_platform.observations.reader import ObservationReader

FIXTURE = ROOT / "tests" / "fixtures" / "observations" / "perp_oi_responses_v1.jsonl"
RESPONSES = {(r["source"], r["kind"], r["note"]): r for r in
             (json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines())}
NORMAL = PressureReading("NORMAL", "d-normal")
EXHAUSTED = PressureReading("EXHAUSTED", "d-exhausted")
CLOCK = {"synchronized": True}
T0 = 1797194000000  # 2026-12-13T21:53:20Z, just after the recorded history buckets
FAST = CollectorTuning(pressure_check_seconds=3600, backoff_initial_seconds=0, backoff_max_seconds=0,
                       pressure_retry_seconds=0, live_seconds=0, history_seconds=0, backfill_pause_seconds=0)


def line_of(source: str, kind: str, note: str = "ok", *, acquisition: str | None = None, rx: int = T0) -> dict:
    """A raw line as the collector stores it, from a recorded response."""

    recorded = RESPONSES[(source, kind, note)]
    return {
        "rx": rx, "session": "s1", "seq": 1,
        "request": {"kind": kind, "acquisition": acquisition or kind, "url": "https://example.invalid/",
                    "requested_at": rx - 120, "window": None},
        "status": recorded["status"], "body": json.loads(recorded["body_text"]),
    }


class Clock:
    def __init__(self, start: int = T0, step: int = 1000):
        self.now, self.step = start, step

    def __call__(self) -> int:
        self.now += self.step
        return self.now


class FakeFetch:
    """Serves recorded responses by URL; ``script`` maps (source, kind) to the notes to serve in order."""

    def __init__(self, stop: asyncio.Event, *, limit: int, script: dict | None = None):
        self.stop, self.limit, self.script = stop, limit, {k: list(v) for k, v in (script or {}).items()}
        self.urls: list[str] = []

    async def __call__(self, url: str):
        self.urls.append(url)
        if len(self.urls) >= self.limit:
            self.stop.set()
        parsed = urlparse(url)
        source = "bybit-linear" if "bybit" in parsed.netloc else "binance-usdm"
        kind = "live" if parsed.path.endswith(("tickers", "/openInterest")) else "history"
        notes = self.script.get((source, kind))
        note = notes.pop(0) if notes else "ok"
        if note == "transport":
            return None, None, "URLError: <urlopen error timed out>"
        if note == "throttled":
            return 429, b"Too many requests", None
        recorded = RESPONSES[(source, kind, note)]
        return recorded["status"], recorded["body_text"].encode("utf-8"), None


def query_params(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


class ProfileTests(unittest.TestCase):
    def test_two_separate_sources_with_named_units(self):
        self.assertEqual(set(PROFILES), {"bybit-linear", "binance-usdm"})
        for profile in PROFILES.values():
            self.assertEqual((profile.instrument, profile.open_interest_unit, profile.value_unit),
                             ("BTCUSDT", "base", "quote"))
            self.assertEqual((profile.live_seconds, profile.history_seconds), (60.0, 300.0))
        self.assertEqual(PROFILES["binance-usdm"].history_served_ms, 30 * 86_400_000)
        self.assertIsNone(PROFILES["bybit-linear"].history_served_ms)
        self.assertTrue(any("singleOpenInterest" in limit for limit in PROFILES["bybit-linear"].known_limits))

    def test_history_pages_cover_the_range_within_the_venue_page_size(self):
        for profile in PROFILES.values():
            start, end = T0 - 3 * 86_400_000, T0
            pages = history_pages(profile, start, end)
            self.assertEqual(pages[0][0], perp_oi.align(start))
            self.assertEqual(pages[-1][1], end - 1)
            for (first, last), following in zip(pages, pages[1:] + [None]):
                self.assertLessEqual((last - first) // BUCKET_MS + 1, profile.history_page_buckets)
                if following is not None:
                    self.assertEqual(following[0], last + BUCKET_MS)  # contiguous, no bucket skipped or repeated

    def test_the_binance_floor_stays_inside_what_the_venue_serves(self):
        floor = history_floor(PROFILES["binance-usdm"], T0)
        self.assertGreater(floor, T0 - 30 * 86_400_000)
        self.assertEqual(floor % BUCKET_MS, 0)
        self.assertIsNone(history_floor(PROFILES["bybit-linear"], T0))


class DecoderTests(unittest.TestCase):
    def test_bybit_live_keeps_both_stated_quantities_and_the_response_time(self):
        line = line_of("bybit-linear", "live")
        (row,) = decode(PROFILES["bybit-linear"], line)
        item = line["body"]["result"]["list"][0]
        self.assertEqual((row["observation"], row["acquisition"], row["request_kind"]), ("current", "live", "live"))
        self.assertEqual((row["open_interest"], row["open_interest_field"]), (item["openInterest"], "openInterest"))
        self.assertEqual(row["single_open_interest"], item["singleOpenInterest"])
        self.assertNotEqual(row["open_interest"], row["single_open_interest"])
        self.assertEqual((row["open_interest_value"], row["value_unit"]), (item["openInterestValue"], "quote"))
        self.assertEqual((row["source_ts"], row["source_ts_kind"]), (line["body"]["time"], "response_time"))
        self.assertEqual((row["received_at"], row["requested_at"], row["bucket_ms"]), (T0, T0 - 120, None))
        self.assertEqual(row["decoder_version"], "perp-oi-decoder-v1")

    def test_bybit_history_rows_are_buckets_in_time_order(self):
        rows = decode(PROFILES["bybit-linear"], line_of("bybit-linear", "history"))
        self.assertEqual([r["source_ts"] for r in rows],
                         [1797192900000, 1797193200000, 1797193500000, 1797193800000])
        self.assertEqual({(r["observation"], r["source_ts_kind"], r["bucket_ms"]) for r in rows},
                         {("bucket", "bucket", BUCKET_MS)})
        self.assertTrue(all(r["single_open_interest"] and r["open_interest_value"] is None for r in rows))

    def test_binance_live_and_history_name_their_fields(self):
        live = line_of("binance-usdm", "live")
        (row,) = decode(PROFILES["binance-usdm"], live)
        self.assertEqual((row["open_interest"], row["source_ts"], row["source_ts_kind"]),
                         (live["body"]["openInterest"], live["body"]["time"], "stated_time"))
        self.assertIsNone(row["single_open_interest"])
        rows = decode(PROFILES["binance-usdm"], line_of("binance-usdm", "history", acquisition="backfill"))
        self.assertEqual(len(rows), 4)
        self.assertEqual({(r["open_interest_field"], r["open_interest_value_field"], r["value_unit"], r["acquisition"])
                          for r in rows}, {("sumOpenInterest", "sumOpenInterestValue", "quote", "backfill")})

    def test_failed_requests_decode_to_nothing_and_are_failed_samples(self):
        cases = {
            ("bybit-linear", "history", "venue_error"): (200, "10001"),
            ("binance-usdm", "history", "out_of_window"): (400, "-1130"),
            ("binance-usdm", "live", "venue_error"): (400, "-1121"),
        }
        for (source, kind, note), (status, code) in cases.items():
            line = line_of(source, kind, note)
            self.assertEqual(decode(PROFILES[source], line), [])
            sample = failure(PROFILES[source], line)
            self.assertEqual((sample["status"], sample["venue_code"], sample["received_at"]), (status, code, T0))
        transport = line_of("bybit-linear", "live") | {"status": None, "error": "URLError: timed out"}
        del transport["body"]
        self.assertEqual(failure(PROFILES["bybit-linear"], transport)["error"], "URLError: timed out")
        for source in PROFILES:
            self.assertIsNone(failure(PROFILES[source], line_of(source, "live")))

    def test_another_instrument_is_not_returned(self):
        line = line_of("binance-usdm", "live")
        line["body"]["symbol"] = "ETHUSDT"
        self.assertEqual(decode(PROFILES["binance-usdm"], line), [])
        line = line_of("bybit-linear", "history")
        line["body"]["result"]["symbol"] = "ETHUSDT"
        self.assertEqual(decode(PROFILES["bybit-linear"], line), [])


class CollectorTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "observational"

    def tearDown(self):
        self._tmp.cleanup()

    def collect(self, source, *, limit, script=None, pressure=lambda: NORMAL, backfill_from_ms=None, clock=None):
        clock = clock or Clock()
        store = SourceStore(self.root, "perp-oi", source, collector_commit="c0ffee",
                            profile_version=PROFILES[source].profile_version, clock_ms=clock)

        async def go():
            stop = asyncio.Event()
            fetch = FakeFetch(stop, limit=limit, script=script)
            store.open()
            try:
                await asyncio.wait_for(run_polling_source(
                    store, PROFILES[source], stop=stop, pressure=pressure, fetch=fetch,
                    clock_state=lambda: CLOCK, tuning=FAST, clock_ms=clock,
                    backfill_from_ms=backfill_from_ms), timeout=20)
            finally:
                store.close()
            return fetch

        return store, asyncio.run(go())

    def raw_lines(self, store):
        import gzip
        lines = []
        for gz in sorted((store.base / "raw").rglob("*.jsonl.gz")):
            lines += [json.loads(x) for x in gzip.decompress(gz.read_bytes()).splitlines()]
        return lines

    def sessions(self, store):
        return [json.loads(x) for p in sorted((store.base / "sessions").glob("dt=*.jsonl"))
                for x in p.read_text(encoding="utf-8").splitlines()]


class CollectorTests(CollectorTestCase):
    def test_every_request_is_one_raw_line_and_a_failure_does_not_end_the_session(self):
        store, fetch = self.collect("binance-usdm", limit=4,
                                    script={("binance-usdm", "live"): ["ok", "venue_error"]})
        lines = self.raw_lines(store)
        self.assertEqual(len(lines), len(fetch.urls))
        self.assertEqual([(l["request"]["kind"], l["status"]) for l in lines],
                         [("live", 200), ("history", 200), ("live", 400), ("history", 200)])
        self.assertTrue(all(l["request"]["url"] == u for l, u in zip(lines, fetch.urls)))
        self.assertTrue(all(l["request"]["requested_at"] < l["rx"] for l in lines))
        events = self.sessions(store)
        self.assertEqual([e["event"] for e in events], ["start", "end"])
        self.assertEqual(events[1]["end_reason"], "clean_stop")
        self.assertEqual({k: events[1]["detail"][k] for k in ("requests", "ok", "failed")},
                         {"requests": 4, "ok": 3, "failed": 1})

    def test_the_first_history_window_starts_two_hours_back_then_continues_from_the_latest_bucket(self):
        clock = Clock()
        _, fetch = self.collect("bybit-linear", limit=4, clock=clock)
        history = [query_params(u) for u in fetch.urls if "open-interest" in u]
        self.assertEqual(int(history[0]["startTime"]), perp_oi.align(T0 + 2000 - 7_200_000))
        self.assertEqual(int(history[1]["startTime"]), 1797193800000)  # the latest bucket received, asked again
        self.assertEqual(history[0]["limit"], "200")

    def test_a_failed_history_page_is_recorded_and_the_next_round_asks_from_the_same_bucket(self):
        _, fetch = self.collect("bybit-linear", limit=6,
                                script={("bybit-linear", "history"): ["venue_error", "transport", "ok"]})
        history = [query_params(u)["startTime"] for u in fetch.urls if "open-interest" in u]
        self.assertEqual(history[0], history[1])
        self.assertEqual(history[1], history[2])

    def test_a_transport_failure_and_a_non_json_body_are_kept(self):
        store, _ = self.collect("bybit-linear", limit=2,
                                script={("bybit-linear", "live"): ["transport"],
                                        ("bybit-linear", "history"): ["throttled"]})
        live, history = self.raw_lines(store)
        self.assertEqual((live["status"], "body" in live), (None, False))
        self.assertIn("timed out", live["error"])
        self.assertEqual((history["status"], history["text"]), (429, "Too many requests"))

    def test_a_backfill_never_asks_binance_for_more_than_it_serves(self):
        start = T0 - 40 * 86_400_000
        store, fetch = self.collect("binance-usdm", limit=40, backfill_from_ms=start)
        lines = self.raw_lines(store)
        backfill = [l for l in lines if l["request"]["acquisition"] == "backfill"]
        self.assertGreater(len(backfill), 10)
        floor = history_floor(PROFILES["binance-usdm"], T0 + 2000)
        self.assertEqual(backfill[0]["request"]["window"][0], floor)
        for line in backfill:
            first, last = line["request"]["window"]
            self.assertGreaterEqual(first, floor)
            self.assertLessEqual((last - first) // BUCKET_MS + 1, 500)
            self.assertEqual(query_params(line["request"]["url"])["startTime"], str(first))
        # the backfill ends where the startup history begins, then the live loop runs
        self.assertEqual(backfill[-1]["request"]["window"][1] + 1, perp_oi.align(T0 + 2000 - 7_200_000))
        self.assertEqual(lines[len(backfill)]["request"]["acquisition"], "live")

    def test_backfill_rows_carry_the_fetch_time_and_the_bucket(self):
        store, _ = self.collect("bybit-linear", limit=3, backfill_from_ms=T0 - 86_400_000)
        line = next(l for l in self.raw_lines(store) if l["request"]["acquisition"] == "backfill")
        rows = decode(PROFILES["bybit-linear"], line)
        self.assertTrue(rows)
        self.assertTrue(all(r["acquisition"] == "backfill" and r["received_at"] == line["rx"]
                            and r["source_ts_kind"] == "bucket" for r in rows))

    def test_exhausted_pressure_starts_no_session_and_sends_no_request(self):
        calls = []

        def pressure():
            calls.append(1)
            if len(calls) > 2:
                stop_holder[0].set()
            return EXHAUSTED

        stop_holder = []
        store = SourceStore(self.root, "perp-oi", "bybit-linear", collector_commit="c",
                            profile_version="p", clock_ms=Clock())

        async def go():
            stop = asyncio.Event()
            stop_holder.append(stop)
            fetch = FakeFetch(stop, limit=100)
            store.open()
            try:
                await asyncio.wait_for(run_polling_source(store, PROFILES["bybit-linear"], stop=stop,
                                                          pressure=pressure, fetch=fetch, clock_state=lambda: CLOCK,
                                                          tuning=FAST), timeout=20)
            finally:
                store.close()
            return fetch

        fetch = asyncio.run(go())
        self.assertEqual(fetch.urls, [])
        self.assertEqual(self.sessions(store), [])


class FamilyTests(CollectorTestCase):
    def test_run_family_collects_both_sources_and_normalizes_on_exit(self):
        async def go():
            stop = asyncio.Event()
            fetch = FakeFetch(stop, limit=8)
            await asyncio.wait_for(run_family(self.root, "perp-oi", collector_commit="c0ffee", stop=stop,
                                              pressure=lambda: NORMAL, fetch=fetch, clock_state=lambda: CLOCK,
                                              tuning=FAST), timeout=20)

        asyncio.run(go())
        for source in PROFILES:
            files = list((self.root / "perp-oi" / source / "norm" / perp_oi.DECODER_VERSION).rglob("*.parquet"))
            self.assertEqual(len(files), 1, source)
            table = pq.read_table(files[0])
            self.assertEqual(table.schema.metadata[b"observation.schema"], b"observation-perp-oi-norm-v1")
            rows = table.to_pylist()
            self.assertTrue(rows)
            self.assertTrue(all(r["available_at"] >= r["received_at"] for r in rows))
            self.assertEqual({r["source"] for r in rows}, {source})

    def test_normalized_rows_equal_the_decoder(self):
        store, _ = self.collect("binance-usdm", limit=2)
        (written,) = normalize_pending(store.base, PROFILES["binance-usdm"])
        expected = [r for l in self.raw_lines(store) for r in decode(PROFILES["binance-usdm"], l)]
        rows = pq.read_table(written).to_pylist()
        strip = lambda r: {k: v for k, v in r.items() if k not in {"available_at", "raw_file", "raw_line"}}
        self.assertEqual([strip(r) for r in rows], expected)
        self.assertEqual(normalize_pending(store.base, PROFILES["binance-usdm"]), [])

    def test_backfill_is_refused_for_a_stream_family_and_the_cli_parses(self):
        with self.assertRaises(ValueError):
            asyncio.run(run_family(self.root, "liquidation", collector_commit="c", stop=asyncio.Event(),
                                   pressure=lambda: NORMAL, backfill_from_ms=T0))
        tool = str(ROOT / "tools" / "observation_collector.py")
        refused = subprocess.run([sys.executable, tool, "--root", str(self.root.resolve()), "--family", "liquidation",
                                  "--collector-commit", "c", "--backfill-from", "2026-12-01"],
                                 capture_output=True, text=True, timeout=60)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("polling families with history only", refused.stderr)


class ReadTests(CollectorTestCase):
    def test_query_and_follow_serve_rows_and_failed_samples(self):
        clock = Clock()
        self.collect("binance-usdm", limit=4, clock=clock,
                     script={("binance-usdm", "history"): ["out_of_window"]})
        reader = ObservationReader(self.root, clock_ms=lambda: T0 + 7_200_000)
        result = reader.query(family="perp-oi", sources=["binance-usdm"], axis="received_at",
                              start=T0, end=T0 + 3_600_000)
        self.assertEqual(result["availability"], "sealed")
        self.assertEqual(len(result["failed_samples"]), 1)
        (sample,) = result["failed_samples"]
        self.assertEqual((sample["status"], sample["venue_code"], sample["request_kind"]), (400, "-1130", "history"))
        self.assertEqual(sample["raw_line"], 2)
        kinds = [r["request_kind"] for r in result["rows"]]
        self.assertEqual(kinds, ["live", "live", "history", "history", "history", "history"])
        self.assertTrue(all(r["available_at"] > r["received_at"] for r in result["rows"]))
        by_ts = reader.query(family="perp-oi", sources=["binance-usdm"], axis="source_ts",
                             start=1797193200000, end=1797193800000)
        self.assertEqual(sorted(r["source_ts"] for r in by_ts["rows"] if r["observation"] == "bucket"),
                         [1797193200000, 1797193500000])
        opening = reader.query(family="perp-oi", sources=["binance-usdm"], axis="received_at", start=T0 - 1,
                               end=T0 + 3, include_unsealed=True)
        follow = reader.follow(cursor=opening["cursor"])
        self.assertEqual(len(follow["failed_samples"]), 1)
        self.assertEqual(len(follow["rows"]), 6)
        served = {(s["family"], s["source"]): s for s in reader.sources()["sources"]}
        self.assertEqual(served[("perp-oi", "binance-usdm")]["kind"], "polling")
        self.assertEqual(served[("perp-oi", "binance-usdm")]["decoder_version"], "perp-oi-decoder-v1")

    def test_a_gap_between_sessions_stays_a_gap(self):
        clock = Clock()
        self.collect("bybit-linear", limit=2, clock=clock)
        clock.now += 1_800_000  # the collector was down for 30 minutes
        self.collect("bybit-linear", limit=2, clock=clock)
        reader = ObservationReader(self.root, clock_ms=lambda: clock.now + 7_200_000)
        result = reader.query(family="perp-oi", sources=["bybit-linear"], axis="received_at",
                              start=T0, end=clock.now)
        self.assertEqual(len(result["sessions"]), 2)
        inner = [g for g in result["gaps"] if T0 < g["start"] and g["end"] < clock.now]
        self.assertEqual(len(inner), 1)
        self.assertGreaterEqual(inner[0]["end"] - inner[0]["start"], 1_800_000)


def decoder_holds(decode_fn, failure_fn) -> bool:
    """The decoder keeps the stated quantities apart, and every failed request is a failed sample."""

    live = line_of("bybit-linear", "live")
    (row,) = decode_fn(PROFILES["bybit-linear"], live)
    item = live["body"]["result"]["list"][0]
    if (row["open_interest"], row["single_open_interest"]) != (item["openInterest"], item["singleOpenInterest"]):
        return False
    for key in (("bybit-linear", "history", "venue_error"), ("binance-usdm", "history", "out_of_window")):
        line = line_of(*key)
        if decode_fn(PROFILES[key[0]], line) or failure_fn(PROFILES[key[0]], line) is None:
            return False
    return True


class MutationChecks(CollectorTestCase):
    def test_a_decoder_that_swaps_or_halves_the_bybit_quantity_is_detected(self):
        def swapped(profile, line):
            return [r | {"open_interest": r["single_open_interest"]} for r in decode(profile, line)]

        self.assertTrue(decoder_holds(decode, failure))
        self.assertFalse(decoder_holds(swapped, failure))

    def test_a_failure_that_is_skipped_is_detected(self):
        self.assertFalse(decoder_holds(decode, lambda profile, line: None))

    def test_a_profile_without_the_binance_floor_is_detected(self):
        unbounded = PROFILES | {"binance-usdm": replace(PROFILES["binance-usdm"], history_served_ms=None)}
        lines, _ = self.collect_with(unbounded["binance-usdm"], limit=5, backfill_from_ms=T0 - 40 * 86_400_000)
        first = json.loads(lines[0])["request"]["window"][0]
        self.assertLess(first, T0 - 30 * 86_400_000)  # the mutant would ask what Binance refuses

    def collect_with(self, profile, *, limit, backfill_from_ms):
        clock = Clock()
        store = SourceStore(self.root, "perp-oi", profile.source, collector_commit="c",
                            profile_version=profile.profile_version, clock_ms=clock)

        async def go():
            stop = asyncio.Event()
            fetch = FakeFetch(stop, limit=limit)
            store.open()
            try:
                await asyncio.wait_for(run_polling_source(store, profile, stop=stop, pressure=lambda: NORMAL,
                                                          fetch=fetch, clock_state=lambda: CLOCK, tuning=FAST,
                                                          clock_ms=clock, backfill_from_ms=backfill_from_ms),
                                       timeout=20)
            finally:
                store.close()

        asyncio.run(go())
        import gzip
        gz = sorted((store.base / "raw").rglob("*.jsonl.gz"))[0]
        return gzip.decompress(gz.read_bytes()).splitlines(), None

    def test_units_are_stated(self):
        mutant = replace(PROFILES["binance-usdm"], open_interest_unit="contracts")
        (row,) = decode(mutant, line_of("binance-usdm", "live"))
        self.assertNotEqual(row["open_interest_unit"], PROFILES["binance-usdm"].open_interest_unit)


if __name__ == "__main__":
    result = unittest.main(verbosity=2, exit=False)
    raise SystemExit(0 if result.result.wasSuccessful() else 1)
