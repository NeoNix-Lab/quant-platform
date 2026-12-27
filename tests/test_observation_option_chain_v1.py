"""ADR-0076 Q04: the ``option-chain`` snapshot family (profiles, snapshots, decoder, collector, read, OI delay).

No network: every response is a recorded payload of the venues, trimmed to a few instruments
(``tests/fixtures/observations/option_chain_responses_v1.jsonl``, captured 2026-12-13).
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

from quant_platform.application.observation_collector import CollectorTuning, run_family, run_snapshot_source
from quant_platform.application.observation_normalize import normalize_pending
from quant_platform.application.observation_oi_delay import desktop_rows, desktop_snapshot_line, measure
from quant_platform.observations import PressureReading, SourceStore
from quant_platform.observations import option_chain
from quant_platform.observations.option_chain import (
    PROFILES, decode, expand, failure, oi_lag_scan, parse_instrument, snapshot_status,
)
from quant_platform.observations.reader import ObservationReader

FIXTURE = ROOT / "tests" / "fixtures" / "observations" / "option_chain_responses_v1.jsonl"
RECORDED = {(r["source"], r["note"]): r for r in
            (json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines())}
NORMAL = PressureReading("NORMAL", "d-normal")
CRITICAL = PressureReading("CRITICAL", "d-critical")
CLOCK = {"synchronized": True}
T0 = 1797197200000
FAST = CollectorTuning(pressure_check_seconds=3600, backoff_initial_seconds=0, backoff_max_seconds=0,
                       pressure_retry_seconds=0, snapshot_seconds=0, request_pause_seconds=0)


def responses(source: str, note: str = "ok", *, at: int = T0) -> list[dict]:
    out = []
    for number, recorded in enumerate(RECORDED[(source, note)]["responses"]):
        response = {"kind": recorded["kind"], "url": recorded["url"], "requested_at": at + 100 * number,
                    "received_at": at + 100 * number + 50, "status": recorded["status"]}
        response["body"] = json.loads(recorded["body_text"])
        out.append(response)
    return out


def snapshot_line(source: str, parts: list[dict] | None = None, *, rx: int = T0 + 5000, snapshot_id: str = "s1-000001"):
    parts = responses(source) if parts is None else parts
    profile = PROFILES[source]
    return {"rx": rx, "session": "s1", "seq": 1, "snapshot_id": snapshot_id,
            "snapshot": {"started_at": T0, "finished_at": rx, "status": snapshot_status(profile, parts),
                         "requests": len(parts), "error": None, "responses": parts}}


def by_instrument(rows):
    return {row["instrument"]: row for row in rows}


class Clock:
    def __init__(self, start: int = T0, step: int = 1000):
        self.now, self.step = start, step

    def __call__(self) -> int:
        self.now += self.step
        return self.now


class FakeFetch:
    """Serves the recorded ``ok`` responses by URL; ``script`` maps a URL fragment to replacements in order."""

    def __init__(self, stop: asyncio.Event, source: str, *, snapshots: int, script: dict | None = None):
        self.stop, self.snapshots = stop, snapshots
        self.by_url = {r["url"]: (r["status"], r["body_text"]) for r in RECORDED[(source, "ok")]["responses"]}
        self.primary_url = dict(PROFILES[source].requests)[PROFILES[source].primary]
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.urls: list[str] = []

    async def __call__(self, url: str):
        self.urls.append(url)
        if url == self.primary_url and sum(u == self.primary_url for u in self.urls) >= self.snapshots:
            self.stop.set()  # the snapshot still completes: a stop is honoured between snapshots
        for fragment, outcomes in self.script.items():
            if fragment in url and outcomes:
                outcome = outcomes.pop(0)
                if outcome == "transport":
                    return None, None, "URLError: <urlopen error timed out>"
                if outcome != "ok":
                    return outcome
        if url not in self.by_url:
            return 404, b"not recorded", None
        status, text = self.by_url[url]
        return status, text.encode("utf-8"), None


class ProfileTests(unittest.TestCase):
    def test_four_sources_every_five_minutes_with_a_measured_oi_delay(self):
        self.assertEqual(set(PROFILES), {"deribit", "bybit-option", "binance-option", "okx-option"})
        for profile in PROFILES.values():
            self.assertEqual(profile.snapshot_seconds, 300.0)
            self.assertIn(profile.primary, dict(profile.requests))
            self.assertEqual(profile.oi_delay.evidence["method"], "oi-trade-lag-scan-v1")
        self.assertEqual((PROFILES["deribit"].oi_delay.status, PROFILES["deribit"].oi_delay.delay_ms),
                         ("delayed", 8 * 3_600_000))
        self.assertEqual(PROFILES["deribit"].oi_delay.evidence["peak_lag_minutes"], 480)
        for source in ("bybit-option", "binance-option", "okx-option"):
            self.assertEqual((PROFILES[source].oi_delay.status, PROFILES[source].oi_delay.delay_ms), ("current", 0))

    def test_binance_asks_the_oi_of_every_expiration_the_mark_lists(self):
        mark = next(r for r in responses("binance-option") if r["kind"] == "mark")
        expirations = sorted({item["symbol"].split("-")[1] for item in mark["body"]})
        self.assertEqual(expand(PROFILES["binance-option"], "mark", mark["body"]),
                         [("open_interest", f"https://eapi.binance.com/eapi/v1/openInterest?underlyingAsset=BTC&expiration={e}")
                          for e in expirations])
        self.assertEqual(expand(PROFILES["okx-option"], "mark_price", {}), [])

    def test_instrument_names_state_expiry_strike_and_side(self):
        cases = {
            ("deribit", "BTC-18DEC26-50000-C"): ("2026-12-18", "50000", "call"),
            ("deribit", "BTC-3JAN27-100000-P"): ("2027-01-03", "100000", "put"),
            ("bybit", "BTC-14DEC26-39000-C-USDT"): ("2026-12-14", "39000", "call"),
            ("binance", "BTC-261225-85000-P"): ("2026-12-25", "85000", "put"),
            ("okx", "BTC-USD-261218-44000-C"): ("2026-12-18", "44000", "call"),
        }
        for (venue, name), expected in cases.items():
            parsed = parse_instrument(venue, name)
            self.assertEqual((parsed["expiry"], parsed["strike"], parsed["option_type"]), expected)
        for venue, name in (("deribit", "BTC-29JAN27"), ("okx", "ETH-USD-261218-44000-C"),
                            ("binance", "BTC-USD-261218-44000-C"), ("okx", "BTC-261218-44000-C")):
            self.assertIsNone(parse_instrument(venue, name))


class DecoderTests(unittest.TestCase):
    def test_deribit_rows_keep_units_and_the_measured_delay(self):
        line = snapshot_line("deribit")
        rows = decode(PROFILES["deribit"], line)
        stated = {i["instrument_name"]: i for i in responses("deribit")[0]["body"]["result"]}
        self.assertEqual(sorted(r["instrument"] for r in rows), sorted(stated))
        for row in rows:
            item = stated[row["instrument"]]
            self.assertEqual(row["open_interest"], repr(item["open_interest"]))
            self.assertEqual((row["open_interest_unit"], row["mark_iv_unit"], row["mark_price_unit"]),
                             ("contracts", "percent", "base"))
            self.assertEqual(row["mark_iv"], repr(item["mark_iv"]))
            self.assertEqual((row["source_ts"], row["source_ts_kind"]), (item["creation_timestamp"], "summary_time"))
            self.assertEqual((row["oi_delay_status"], row["oi_delay_ms"]), ("delayed", 28_800_000))
            self.assertEqual((row["snapshot_id"], row["snapshot_status"]), ("s1-000001", "complete"))
            self.assertEqual((row["requested_at"], row["received_at"]), (T0, T0 + 5000))
            self.assertEqual(row["listed_in"], ["option_summary"])  # futures and the index are not options

    def test_bybit_rows_state_their_settlement_and_response_time(self):
        rows = decode(PROFILES["bybit-option"], snapshot_line("bybit-option"))
        body = responses("bybit-option")[0]["body"]
        self.assertEqual(len(rows), 6)
        for row in rows:
            self.assertEqual(row["settle_currency"], "USDT")
            self.assertEqual((row["mark_iv_unit"], row["mark_price_unit"], row["open_interest_unit"]),
                             ("fraction", "quote", "base"))
            self.assertEqual((row["source_ts"], row["source_ts_kind"]), (body["time"], "response_time"))

    def test_binance_joins_mark_ticker_open_interest_and_index(self):
        parts = responses("binance-option")
        rows = by_instrument(decode(PROFILES["binance-option"], snapshot_line("binance-option", parts)))
        oi = {i["symbol"]: i for r in parts if r["kind"] == "open_interest" for i in r["body"]}
        index = next(r for r in parts if r["kind"] == "index")["body"]["indexPrice"]
        self.assertEqual(len(rows), 6)
        for name, row in rows.items():
            self.assertEqual(set(row["listed_in"]) >= {"mark", "ticker"}, True)
            self.assertEqual((row["underlying_price"], row["underlying_kind"]), (index, "index"))
            self.assertIsNone(row["source_ts"])  # the mark response states no time
            if name in oi:
                self.assertEqual((row["open_interest"], row["open_interest_value"], row["oi_source_ts"]),
                                 (oi[name]["sumOpenInterest"], oi[name]["sumOpenInterestUsd"], int(oi[name]["timestamp"])))

    def test_okx_keeps_instruments_listed_only_by_the_open_interest(self):
        rows = by_instrument(decode(PROFILES["okx-option"], snapshot_line("okx-option")))
        self.assertEqual(len(rows), 8)
        stale = [r for r in rows.values() if r["listed_in"] == ["open_interest"]]
        self.assertEqual(len(stale), 2)
        self.assertTrue(all(r["mark_price"] is None and r["open_interest"] is not None for r in stale))
        listed = [r for r in rows.values() if "mark_price" in r["listed_in"]]
        self.assertTrue(all(r["underlying_kind"] == "forward" and r["mark_iv_unit"] == "fraction" for r in listed))
        self.assertTrue(all(r["open_interest_value_unit"] == "base" for r in rows.values()))

    def test_a_failed_part_makes_an_incomplete_snapshot_and_a_failed_sample(self):
        parts = responses("binance-option")
        broken = [r if r["kind"] != "open_interest" else responses("binance-option", "oi_error")[0] | {"kind": "open_interest"}
                  for r in parts]
        line = snapshot_line("binance-option", broken)
        self.assertEqual(line["snapshot"]["status"], "incomplete")
        rows = decode(PROFILES["binance-option"], line)
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(r["open_interest"] is None and r["snapshot_status"] == "incomplete" for r in rows))
        sample = failure(PROFILES["binance-option"], line)
        self.assertEqual([(p["kind"], p["status"], p["venue_code"]) for p in sample["failed_parts"]],
                         [("open_interest", 400, "-6010")])
        self.assertIsNone(failure(PROFILES["binance-option"], snapshot_line("binance-option")))

    def test_a_failed_primary_makes_a_failed_snapshot_without_rows(self):
        parts = [r for r in responses("okx-option") if r["kind"] != "mark_price"]
        parts.append({"kind": "mark_price", "url": "u", "requested_at": T0, "received_at": T0, "status": None,
                      "error": "URLError: timed out"})
        line = snapshot_line("okx-option", parts)
        self.assertEqual(line["snapshot"]["status"], "failed")
        self.assertEqual(decode(PROFILES["okx-option"], line), [])
        self.assertEqual(failure(PROFILES["okx-option"], line)["failed_parts"][0]["error"], "URLError: timed out")
        okx_error = responses("okx-option", "oi_error")[0]
        self.assertEqual(failure(PROFILES["okx-option"], snapshot_line(
            "okx-option", [r for r in responses("okx-option") if r["kind"] != "open_interest"] + [okx_error]))
            ["failed_parts"][0]["venue_code"], "51000")


class CollectorTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "observational"

    def tearDown(self):
        self._tmp.cleanup()

    def collect(self, source, *, snapshots, script=None, pressure=lambda: NORMAL):
        clock = Clock()
        store = SourceStore(self.root, "option-chain", source, collector_commit="c0ffee",
                            profile_version=PROFILES[source].profile_version, clock_ms=clock)

        async def go():
            stop = asyncio.Event()
            fetch = FakeFetch(stop, source, snapshots=snapshots, script=script)
            store.open()
            try:
                await asyncio.wait_for(run_snapshot_source(store, PROFILES[source], stop=stop, pressure=pressure,
                                                           fetch=fetch, clock_state=lambda: CLOCK, tuning=FAST,
                                                           clock_ms=clock), timeout=20)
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
    def test_one_snapshot_is_one_raw_line_with_every_response(self):
        store, fetch = self.collect("binance-option", snapshots=2)
        lines = self.raw_lines(store)
        self.assertEqual(len(lines), 2)
        for line in lines:
            kinds = [r["kind"] for r in line["snapshot"]["responses"]]
            self.assertEqual(kinds, ["mark", "ticker", "index", "open_interest"])
            self.assertEqual(line["snapshot"]["status"], "complete")
            self.assertEqual(line["rx"], line["snapshot"]["finished_at"])
            self.assertTrue(all(r["requested_at"] < r["received_at"] for r in line["snapshot"]["responses"]))
        self.assertEqual(len({line["snapshot_id"] for line in lines}), 2)
        self.assertTrue(any("openInterest?" in url for url in fetch.urls))
        end = self.sessions(store)[-1]
        self.assertEqual((end["end_reason"], end["detail"]["snapshots"], end["detail"]["complete"]), ("clean_stop", 2, 2))

    def test_failed_parts_are_kept_and_counted(self):
        store, _ = self.collect("okx-option", snapshots=3, script={
            "public/open-interest": ["transport"], "public/mark-price": ["ok", (502, b"<html>bad gateway</html>", None)]})
        statuses = [line["snapshot"]["status"] for line in self.raw_lines(store)]
        self.assertEqual(statuses, ["incomplete", "failed", "complete"])
        failed = self.raw_lines(store)[1]["snapshot"]["responses"][-1]
        self.assertEqual((failed["status"], failed["text"]), (502, "<html>bad gateway</html>"))
        end = self.sessions(store)[-1]["detail"]
        self.assertEqual((end["complete"], end["incomplete"], end["failed"]), (1, 1, 1))

    def test_critical_pressure_stops_the_option_chain(self):
        calls = []

        def pressure():
            calls.append(1)
            if len(calls) > 2:
                holder[0].set()
            return CRITICAL

        holder = []
        store = SourceStore(self.root, "option-chain", "deribit", collector_commit="c", profile_version="p",
                            clock_ms=Clock())

        async def go():
            stop = asyncio.Event()
            holder.append(stop)
            fetch = FakeFetch(stop, "deribit", snapshots=100)
            store.open()
            try:
                await asyncio.wait_for(run_snapshot_source(store, PROFILES["deribit"], stop=stop, pressure=pressure,
                                                           fetch=fetch, clock_state=lambda: CLOCK, tuning=FAST),
                                       timeout=20)
            finally:
                store.close()
            return fetch

        self.assertEqual(asyncio.run(go()).urls, [])
        self.assertEqual(self.sessions(store), [])

    def test_a_backfill_is_refused(self):
        with self.assertRaises(ValueError):
            asyncio.run(run_family(self.root, "option-chain", collector_commit="c", stop=asyncio.Event(),
                                   pressure=lambda: NORMAL, backfill_from_ms=T0))


class FamilyTests(CollectorTestCase):
    def test_run_family_snapshots_and_normalizes_on_exit(self):
        async def go():
            stop = asyncio.Event()
            await asyncio.wait_for(run_family(self.root, "option-chain", collector_commit="c0ffee", stop=stop,
                                              pressure=lambda: NORMAL, sources=("deribit",),
                                              fetch=FakeFetch(stop, "deribit", snapshots=1),
                                              clock_state=lambda: CLOCK, tuning=FAST), timeout=20)

        asyncio.run(go())
        (written,) = (self.root / "option-chain" / "deribit" / "norm" / option_chain.DECODER_VERSION).rglob("*.parquet")
        table = pq.read_table(written)
        self.assertEqual(table.schema.metadata[b"observation.schema"], b"observation-option-chain-norm-v1")
        self.assertEqual(table.num_rows, 6)

    def test_normalized_rows_equal_the_decoder(self):
        store, _ = self.collect("okx-option", snapshots=1)
        (written,) = normalize_pending(store.base, PROFILES["okx-option"])
        expected = [r for line in self.raw_lines(store) for r in decode(PROFILES["okx-option"], line)]
        rows = pq.read_table(written).to_pylist()
        strip = lambda r: {k: v for k, v in r.items() if k not in {"available_at", "raw_file", "raw_line"}}
        self.assertEqual([strip(r) for r in rows], expected)


class ReadTests(CollectorTestCase):
    def test_query_serves_rows_and_incomplete_snapshots_as_failed_samples(self):
        self.collect("binance-option", snapshots=2, script={"openInterest?": ["transport"]})
        reader = ObservationReader(self.root, clock_ms=lambda: T0 + 7_200_000)
        result = reader.query(family="option-chain", sources=["binance-option"], axis="received_at",
                              start=T0, end=T0 + 3_600_000)
        self.assertEqual(len(result["rows"]), 12)
        self.assertEqual(len({r["snapshot_id"] for r in result["rows"]}), 2)
        (sample,) = result["failed_samples"]
        self.assertEqual((sample["snapshot_status"], sample["failed_parts"][0]["kind"]), ("incomplete", "open_interest"))
        served = {(s["family"], s["source"]): s for s in reader.sources()["sources"]}
        self.assertEqual(served[("option-chain", "deribit")]["kind"], "snapshot")


def synthetic(delay_steps: int, *, snapshots: int = 200, gap_at: int | None = None):
    """Instrument i trades in interval i (mod 10); its OI changes ``delay_steps`` intervals later."""

    series, oi, last = [], {f"I{k}": 0 for k in range(10)}, {f"I{k}": 0 for k in range(10)}
    t = T0
    for n in range(snapshots):
        if n:
            last[f"I{n % 10}"] += 1
            if n - delay_steps >= 1:
                oi[f"I{(n - delay_steps) % 10}"] += 1
        t += 300_000 if n != gap_at else 3_600_000
        series.append((t, {k: (oi[k], last[k], 0) for k in oi}))
    return series


class DelayTests(unittest.TestCase):
    def test_the_scan_finds_a_current_and_a_delayed_oi(self):
        for delay in (0, 3, 96):
            result = oi_lag_scan(synthetic(delay), lag_steps=(0, 1, 2, 3, 4, 96))
            self.assertEqual(result["peak"]["lag_steps"], delay, delay)
            self.assertEqual(result["peak"]["probability"], 1.0)
            self.assertEqual(result["step_ms"], 300_000)

    def test_a_gap_counts_as_neither_trade_nor_change(self):
        result = oi_lag_scan(synthetic(0, gap_at=50), lag_steps=(0,))
        self.assertEqual(result["intervals"], 198)
        self.assertEqual(result["peak"]["probability"], 1.0)

    def test_desktop_cache_runs_decode_like_collected_snapshots(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "options"
            for n, (day, name) in enumerate((("2026-12-13", "220000Z"), ("2026-12-13", "220500Z"))):
                document = {"venue": "deribit", "responses": [
                    {"url": r["url"], "requested_ms": r["requested_at"] + n * 300_000,
                     "received_ms": r["received_at"] + n * 300_000, "status": r["status"], "body": r["body"]}
                    for r in responses("deribit")] + [{"url": "https://example.invalid/other", "status": 200}]}
                path = cache / "deribit" / "BTC" / f"dt={day}" / f"{name}.json.gz"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(gzip.compress(json.dumps(document).encode()))
            line = desktop_snapshot_line(PROFILES["deribit"], json.loads(gzip.decompress(path.read_bytes())),
                                         name="x", number=1)
            self.assertEqual([r["kind"] for r in line["snapshot"]["responses"]],
                             ["option_summary", "future_summary", "index"])
            rows = desktop_rows(cache, "deribit", start_ms=T0 - 3_600_000, end_ms=T0 + 3_600_000)
            self.assertEqual(len(rows), 12)
            self.assertEqual(measure(rows)["snapshots"], 2)
            result = subprocess.run([sys.executable, str(ROOT / "tools" / "observation_oi_delay.py"),
                                     "--desktop-cache", str(cache), "--source", "deribit",
                                     "--from", "2026-12-13T21:00", "--to", "2026-12-13T23:00"],
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["snapshots"], 2)


def status_holds(status_fn) -> bool:
    """A failed part makes the snapshot incomplete; a failed primary makes it failed."""

    profile = PROFILES["binance-option"]
    parts = responses("binance-option")
    broken_oi = parts[:-1] + [responses("binance-option", "oi_error")[0] | {"kind": "open_interest"}]
    broken_primary = [r | {"status": 503} if r["kind"] == "mark" else r for r in parts]
    return (status_fn(profile, parts), status_fn(profile, broken_oi), status_fn(profile, broken_primary)) == \
        ("complete", "incomplete", "failed")


def okx_holds(decode_fn) -> bool:
    """OKX OI is ``oi`` in contracts; ``oiCcy`` is its BTC value, never the OI."""

    rows = by_instrument(decode_fn(PROFILES["okx-option"], snapshot_line("okx-option")))
    stated = {i["instId"]: i for r in responses("okx-option") if r["kind"] == "open_interest" for i in r["body"]["data"]}
    return all(rows[k]["open_interest"] == stated[k]["oi"] and rows[k]["open_interest_unit"] == "contracts"
               and rows[k]["open_interest_value"] == stated[k]["oiCcy"] for k in stated)


class MutationChecks(unittest.TestCase):
    def test_a_status_that_ignores_a_failed_part_or_primary_is_detected(self):
        self.assertTrue(status_holds(snapshot_status))
        self.assertFalse(status_holds(lambda profile, parts: "complete"))
        self.assertFalse(status_holds(lambda profile, parts: "failed" if any(r.get("status") != 200 for r in parts)
                                      else "complete"))

    def test_an_oi_taken_from_the_wrong_field_is_detected(self):
        self.assertTrue(okx_holds(decode))
        swapped = lambda profile, line: [r | {"open_interest": r["open_interest_value"],
                                              "open_interest_value": r["open_interest"]} for r in decode(profile, line)]
        self.assertFalse(okx_holds(swapped))

    def test_a_scan_that_measures_from_the_oi_side_is_detected(self):
        # pairing the OI change with the *later* trade would report the delay as a lead, not a lag
        self.assertEqual(oi_lag_scan(synthetic(3), lag_steps=(0, 1, 2, 3, 4))["peak"]["lag_steps"], 3)
        reversed_series = [(t, {k: (v[1], v[0], 0) for k, v in items.items()}) for t, items in synthetic(3)]
        self.assertNotEqual(oi_lag_scan(reversed_series, lag_steps=(0, 1, 2, 3, 4))["peak"]["lag_steps"], 3)

if __name__ == "__main__":
    result = unittest.main(verbosity=2, exit=False)
    raise SystemExit(0 if result.result.wasSuccessful() else 1)
