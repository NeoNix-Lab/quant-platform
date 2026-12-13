"""ADR-0076 Q06: the ``kline-1m`` polling family (profile, decoder, collector, normalization, read).

No network: every response is a recorded payload of the venue
(``tests/fixtures/observations/kline_1m_responses_v1.jsonl``, captured 2026-12-13).
"""

from __future__ import annotations

import asyncio
import gzip
import json
from pathlib import Path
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
from quant_platform.observations import kline_1m
from quant_platform.observations.kline_1m import INTERVAL_MS, PROFILES, decode, failure, history_pages
from quant_platform.observations.reader import ObservationReader

FIXTURE = ROOT / "tests" / "fixtures" / "observations" / "kline_1m_responses_v1.jsonl"
RESPONSES = {r["note"]: r for r in (json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines())}
NORMAL = PressureReading("NORMAL", "d-normal")
CRITICAL = PressureReading("CRITICAL", "d-critical")
CLOCK = {"synchronized": True}
T0 = 1797196000000  # 2026-12-13T22:26:40Z, just after the recorded candles
PROFILE = PROFILES["bybit-linear"]
FAST = CollectorTuning(pressure_check_seconds=3600, backoff_initial_seconds=0, backoff_max_seconds=0,
                       pressure_retry_seconds=0, history_seconds=0, backfill_pause_seconds=0)


def line_of(note: str = "recent", *, acquisition: str = "history", rx: int = T0) -> dict:
    recorded = RESPONSES[note]
    return {
        "rx": rx, "session": "s1", "seq": 1,
        "request": {"kind": "history", "acquisition": acquisition, "url": recorded["url"],
                    "requested_at": rx - 90, "window": None},
        "status": recorded["status"], "body": json.loads(recorded["body_text"]),
    }


def params(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


class Clock:
    def __init__(self, start: int = T0, step: int = 1000):
        self.now, self.step = start, step

    def __call__(self) -> int:
        self.now += self.step
        return self.now


class FakeFetch:
    def __init__(self, stop: asyncio.Event, *, limit: int, script: list[str] | None = None):
        self.stop, self.limit, self.script = stop, limit, list(script or [])
        self.urls: list[str] = []

    async def __call__(self, url: str):
        self.urls.append(url)
        if len(self.urls) >= self.limit:
            self.stop.set()
        note = self.script.pop(0) if self.script else "recent"
        if note == "transport":
            return None, None, "URLError: <urlopen error timed out>"
        recorded = RESPONSES[note]
        return recorded["status"], recorded["body_text"].encode("utf-8"), None


class ProfileTests(unittest.TestCase):
    def test_one_bybit_source_from_the_history_endpoint_only(self):
        self.assertEqual(set(PROFILES), {"bybit-linear"})
        self.assertEqual((PROFILE.instrument, PROFILE.history_seconds, PROFILE.history_page_buckets),
                         ("BTCUSDT", 60.0, 1000))
        self.assertIsNone(PROFILE.live_url)
        self.assertEqual((PROFILE.price_unit, PROFILE.volume_unit, PROFILE.turnover_unit), ("quote", "base", "quote"))
        self.assertTrue(any("trade-derived" in limit for limit in PROFILE.known_limits))
        query = params(PROFILE.history_url(T0 - 60_000, T0))
        self.assertEqual((query["interval"], query["start"], query["end"], query["limit"]),
                         ("1", str(T0 - 60_000), str(T0), "1000"))

    def test_pages_are_contiguous_and_within_the_page_size(self):
        pages = history_pages(PROFILE, T0 - 3 * 86_400_000, T0)
        self.assertEqual(pages[0][0], kline_1m.window_start(PROFILE, T0 - 3 * 86_400_000))
        self.assertEqual(pages[-1][1], T0 - 1)
        for (first, last), following in zip(pages, pages[1:]):
            self.assertLessEqual((last - first) // INTERVAL_MS + 1, 1000)
            self.assertEqual(following[0], last + INTERVAL_MS)


class DecoderTests(unittest.TestCase):
    def test_candles_are_venue_candles_in_time_order_with_values_as_stated(self):
        line = line_of()
        rows = decode(PROFILE, line)
        stated = sorted(line["body"]["result"]["list"], key=lambda item: int(item[0]))
        self.assertEqual([r["source_ts"] for r in rows], [int(item[0]) for item in stated])
        for row, item in zip(rows, stated):
            self.assertEqual([row[k] for k in ("open", "high", "low", "close", "volume", "turnover")], item[1:7])
            self.assertEqual((row["observation"], row["interval"], row["source_ts_kind"]),
                             ("venue_candle", "1m", "candle_open_time"))
        self.assertEqual({r["received_at"] for r in rows}, {T0})

    def test_the_open_candle_is_judged_by_the_venue_response_time(self):
        line = line_of()
        rows = decode(PROFILE, line)
        response_time = line["body"]["time"]
        self.assertEqual([r["closed_at_response"] for r in rows],
                         [r["source_ts"] + INTERVAL_MS <= response_time for r in rows])
        self.assertFalse(rows[-1]["closed_at_response"])  # the newest candle was still open
        self.assertTrue(all(r["closed_at_response"] for r in rows[:-1]))
        later = line_of(rx=T0 + 10 * 86_400_000)  # a later local receive time changes nothing
        self.assertEqual([r["closed_at_response"] for r in decode(PROFILE, later)],
                         [r["closed_at_response"] for r in rows])

    def test_backfill_candles_keep_their_acquisition(self):
        rows = decode(PROFILE, line_of("backfill", acquisition="backfill"))
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(r["acquisition"] == "backfill" and r["closed_at_response"] for r in rows))

    def test_a_venue_error_is_a_failed_sample(self):
        line = line_of("venue_error")
        self.assertEqual(decode(PROFILE, line), [])
        sample = failure(PROFILE, line)
        self.assertEqual((sample["status"], sample["venue_code"], sample["received_at"]), (200, "10001", T0))
        self.assertIsNone(failure(PROFILE, line_of()))

    def test_another_instrument_is_not_returned(self):
        line = line_of()
        line["body"]["result"]["symbol"] = "ETHUSDT"
        self.assertEqual(decode(PROFILE, line), [])


class CollectorTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "observational"

    def tearDown(self):
        self._tmp.cleanup()

    def collect(self, *, limit, script=None, pressure=lambda: NORMAL, backfill_from_ms=None, clock=None):
        clock = clock or Clock()
        store = SourceStore(self.root, "kline-1m", "bybit-linear", collector_commit="c0ffee",
                            profile_version=PROFILE.profile_version, clock_ms=clock)

        async def go():
            stop = asyncio.Event()
            fetch = FakeFetch(stop, limit=limit, script=script)
            store.open()
            try:
                await asyncio.wait_for(run_polling_source(
                    store, PROFILE, stop=stop, pressure=pressure, fetch=fetch, clock_state=lambda: CLOCK,
                    tuning=FAST, clock_ms=clock, backfill_from_ms=backfill_from_ms), timeout=20)
            finally:
                store.close()
            return fetch

        return store, asyncio.run(go())

    def raw_lines(self, store):
        lines = []
        for gz in sorted((store.base / "raw").rglob("*.jsonl.gz")):
            lines += [json.loads(x) for x in gzip.decompress(gz.read_bytes()).splitlines()]
        return lines


class CollectorTests(CollectorTestCase):
    def test_only_the_kline_endpoint_is_polled_from_the_latest_candle_received(self):
        _, fetch = self.collect(limit=3)
        self.assertTrue(all("/v5/market/kline" in url for url in fetch.urls))
        starts = [int(params(url)["start"]) for url in fetch.urls]
        self.assertEqual(starts[0], kline_1m.window_start(PROFILE, T0 + 2000 - 7_200_000))
        latest = max(int(item[0]) for item in json.loads(RESPONSES["recent"]["body_text"])["result"]["list"])
        self.assertEqual(starts[1:], [latest, latest])  # the open candle is asked for again

    def test_a_failed_request_is_kept_and_retried_from_the_same_candle(self):
        store, fetch = self.collect(limit=4, script=["recent", "venue_error", "transport", "recent"])
        lines = self.raw_lines(store)
        self.assertEqual([line["status"] for line in lines], [200, 200, None, 200])
        starts = [params(url)["start"] for url in fetch.urls]
        self.assertEqual(starts[1], starts[2])
        self.assertEqual(starts[2], starts[3])

    def test_a_backfill_pages_from_the_requested_instant(self):
        start = T0 - 2 * 86_400_000
        store, _ = self.collect(limit=4, backfill_from_ms=start)
        backfill = [l for l in self.raw_lines(store) if l["request"]["acquisition"] == "backfill"]
        self.assertEqual(len(backfill), 3)  # 2 days less the 2-hour startup window = 2760 candles, 3 pages
        self.assertEqual(backfill[0]["request"]["window"][0], kline_1m.window_start(PROFILE, start))
        self.assertEqual(backfill[-1]["request"]["window"][1] + 1,
                         kline_1m.window_start(PROFILE, T0 + 2000 - 7_200_000))

    def test_critical_pressure_does_not_stop_a_small_family(self):
        _, fetch = self.collect(limit=2, pressure=lambda: CRITICAL)
        self.assertEqual(len(fetch.urls), 2)


class FamilyTests(CollectorTestCase):
    def test_run_family_collects_and_normalizes_on_exit(self):
        async def go():
            stop = asyncio.Event()
            await asyncio.wait_for(run_family(self.root, "kline-1m", collector_commit="c0ffee", stop=stop,
                                              pressure=lambda: NORMAL, fetch=FakeFetch(stop, limit=2),
                                              clock_state=lambda: CLOCK, tuning=FAST), timeout=20)

        asyncio.run(go())
        (written,) = (self.root / "kline-1m" / "bybit-linear" / "norm" / kline_1m.DECODER_VERSION).rglob("*.parquet")
        table = pq.read_table(written)
        self.assertEqual(table.schema.metadata[b"observation.schema"], b"observation-kline-1m-norm-v1")
        self.assertEqual(table.num_rows, 8)

    def test_normalized_rows_equal_the_decoder(self):
        store, _ = self.collect(limit=2)
        (written,) = normalize_pending(store.base, PROFILE)
        expected = [r for line in self.raw_lines(store) for r in decode(PROFILE, line)]
        rows = pq.read_table(written).to_pylist()
        strip = lambda r: {k: v for k, v in r.items() if k not in {"available_at", "raw_file", "raw_line"}}
        self.assertEqual([strip(r) for r in rows], expected)


class ReadTests(CollectorTestCase):
    def test_query_by_candle_open_time_serves_every_observation_of_a_candle(self):
        self.collect(limit=3, script=["recent", "venue_error", "recent"])
        reader = ObservationReader(self.root, clock_ms=lambda: T0 + 7_200_000)
        stated = json.loads(RESPONSES["recent"]["body_text"])
        newest = max(int(item[0]) for item in stated["result"]["list"])
        result = reader.query(family="kline-1m", sources=None, axis="source_ts", start=newest,
                              end=newest + INTERVAL_MS)
        self.assertEqual(len(result["rows"]), 2)  # the same candle observed by two responses, both kept
        self.assertEqual(len(result["failed_samples"]), 1)
        served = {(s["family"], s["source"]): s for s in reader.sources()["sources"]}
        self.assertEqual(served[("kline-1m", "bybit-linear")]["decoder_version"], "kline-1m-decoder-v1")


def decoder_holds(decode_fn) -> bool:
    """Values as stated; closedness from the venue's time; candle order by open time."""

    line = line_of()
    rows = decode_fn(PROFILE, line)
    stated = sorted(line["body"]["result"]["list"], key=lambda item: int(item[0]))
    if [r["source_ts"] for r in rows] != [int(item[0]) for item in stated]:
        return False
    if any([r["open"], r["close"], r["volume"]] != [item[1], item[4], item[5]] for r, item in zip(rows, stated)):
        return False
    later = decode_fn(PROFILE, line_of(rx=T0 + 10 * 86_400_000))
    return [r["closed_at_response"] for r in later] == [r["closed_at_response"] for r in rows] \
        and rows[-1]["closed_at_response"] is False


class MutationChecks(unittest.TestCase):
    def test_closedness_from_the_local_clock_is_detected(self):
        self.assertTrue(decoder_holds(decode))
        local = lambda profile, line: [r | {"closed_at_response": r["source_ts"] + INTERVAL_MS <= line["rx"]}
                                       for r in decode(profile, line)]
        self.assertFalse(decoder_holds(local))

    def test_swapped_columns_or_venue_order_are_detected(self):
        swapped = lambda profile, line: [r | {"volume": r["turnover"]} for r in decode(profile, line)]
        venue_order = lambda profile, line: list(reversed(decode(profile, line)))
        self.assertFalse(decoder_holds(swapped))
        self.assertFalse(decoder_holds(venue_order))


if __name__ == "__main__":
    result = unittest.main(verbosity=2, exit=False)
    raise SystemExit(0 if result.result.wasSuccessful() else 1)
