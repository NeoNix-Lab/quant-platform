#!/usr/bin/env python3
"""Q02 liquidation family: profiles, classification, decoder, collector and normalized hours (ADR-0076 section 5.1)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import gzip
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import pyarrow.parquet as pq

from quant_platform.application.observation_collector import CollectorTuning, run_family, run_stream_source
from quant_platform.application.observation_normalize import normalize_pending
from quant_platform.observations import ObservationStoreError, PressureReading, SourceStore
from quant_platform.observations import liquidation
from quant_platform.observations.liquidation import CONTROL, DATA, DISCARD, KEEPALIVE, PROFILES, VENUE_ERROR, classify, decode

FIXTURE = ROOT / "tests" / "fixtures" / "observations" / "liquidation_frames_v1.jsonl"
FRAMES = [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines()]
NORMAL = PressureReading("NORMAL", "d-normal")
FAST = CollectorTuning(keepalive_seconds=3600, poll_seconds=0.01, pressure_check_seconds=3600,
                       backoff_initial_seconds=0, backoff_max_seconds=0, pressure_retry_seconds=0)
CLOCK = {"synchronized": True}


def frames(source: str) -> list[str]:
    return [f["frame"] for f in FRAMES if f["source"] == source]


def decoded(source: str, frame: str) -> list[dict]:
    kind, payload = classify(PROFILES[source], frame)
    if payload is None:
        return []
    return decode(PROFILES[source], {"rx": 1797040900000, "session": "s1", "seq": 1} | payload)


class Closed(OSError):
    """Stands for a dropped connection."""


class FakeSocket:
    def __init__(self, script, stop):
        self.script, self.stop, self.sent, self.pings = list(script), stop, [], 0

    async def send(self, text):
        self.sent.append(text)

    async def ping(self):
        self.pings += 1

    async def recv(self):
        if not self.script:
            await asyncio.sleep(3600)
        item = self.script.pop(0)
        if item == "STOP":
            self.stop.set()
            await asyncio.sleep(3600)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeConnect:
    """Each call takes the next script; an exception script fails the connection itself."""

    def __init__(self, scripts, stop):
        self.scripts, self.stop, self.urls, self.sockets = list(scripts), stop, [], []

    def __call__(self, url):
        self.urls.append(url)
        script = self.scripts.pop(0) if self.scripts else ["STOP"]
        outer = self

        class _Context:
            async def __aenter__(self):
                if isinstance(script, BaseException):
                    raise script
                socket = FakeSocket(script, outer.stop)
                outer.sockets.append(socket)
                return socket

            async def __aexit__(self, *exc):
                return False

        return _Context()


def sealed_lines(base: Path) -> list[dict]:
    lines = []
    for gz in sorted((base / "raw").rglob("*.jsonl.gz")):
        lines.extend(json.loads(raw) for raw in gzip.decompress(gz.read_bytes()).splitlines())
    return lines


def session_records(base: Path) -> list[dict]:
    records = []
    for path in sorted((base / "sessions").glob("dt=*.jsonl")):
        records.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines())
    return records


EXPECTED_UNITS = {"bybit-linear": "base", "bybit-inverse": "quote", "binance-usdm": "base",
                  "binance-coinm": "contracts", "okx-swap": "contracts"}
EXPECTED_INSTRUMENTS = {"bybit-linear": {"BTCUSDT"}, "bybit-inverse": {"BTCUSD"}, "binance-usdm": {"BTCUSDT"},
                        "binance-coinm": {"BTCUSD_PERP"}, "okx-swap": {"BTC-USDT-SWAP", "BTC-USD-SWAP", "BTC-USDC-SWAP"}}


def profiles_hold(profiles) -> bool:
    """The units and the kept instruments of ADR-0076 section 5.1, as each venue states them."""

    return all(
        profiles[s].size_unit == EXPECTED_UNITS[s] and set(profiles[s].instruments) == EXPECTED_INSTRUMENTS[s]
        for s in EXPECTED_UNITS
    ) and {s for s, p in profiles.items() if p.sampled} == {"binance-usdm", "binance-coinm"}


def filter_holds(decoder, classifier) -> bool:
    """No row of a foreign instrument is decoded or kept."""

    eth = [f for f in FRAMES if "ETH-USDT-SWAP" in f["frame"]][0]["frame"]
    sqd = [f for f in FRAMES if "SQDUSDT" in f["frame"]][0]["frame"]
    mixed = [f for f in FRAMES if "XRP-USDT-SWAP" in f["frame"]][0]["frame"]
    line = lambda frame: {"rx": 1, "session": "s", "seq": 1, "msg": json.loads(frame)}
    return (
        decoder(PROFILES["okx-swap"], line(eth)) == []
        and decoder(PROFILES["binance-usdm"], line(sqd)) == []
        and {r["instrument"] for r in decoder(PROFILES["okx-swap"], line(mixed))} == {"BTC-USD-SWAP"}
        and classifier(PROFILES["okx-swap"], eth)[0] == DISCARD
        and classifier(PROFILES["binance-usdm"], sqd)[0] == DISCARD
    )


class ProfileTests(unittest.TestCase):
    def test_profiles_state_units_instruments_and_the_binance_sample(self):
        self.assertEqual(set(PROFILES), set(EXPECTED_UNITS))
        self.assertTrue(profiles_hold(PROFILES))
        self.assertEqual(PROFILES["binance-usdm"].url, "wss://fstream.binance.com/market/ws/!forceOrder@arr")
        for profile in PROFILES.values():
            if profile.subscribe is not None:
                json.loads(profile.subscribe)  # the literal text is valid JSON

    def test_classification_of_recorded_and_documented_frames(self):
        kinds = [(f["source"], classify(PROFILES[f["source"]], f["frame"])[0]) for f in FRAMES]
        self.assertEqual(kinds, [
            ("bybit-linear", CONTROL), ("bybit-linear", DATA), ("bybit-linear", KEEPALIVE), ("bybit-linear", VENUE_ERROR),
            ("bybit-inverse", DATA), ("binance-usdm", DISCARD), ("binance-usdm", DATA), ("binance-coinm", DATA),
            ("okx-swap", CONTROL), ("okx-swap", DATA), ("okx-swap", DISCARD), ("okx-swap", DATA),
            ("okx-swap", VENUE_ERROR), ("okx-swap", KEEPALIVE),
        ])
        self.assertEqual(classify(PROFILES["okx-swap"], "not json"), (CONTROL, {"text": "not json"}))


class DecoderTests(unittest.TestCase):
    def test_bybit_rows_keep_the_venue_values_and_event_time(self):
        rows = decoded("bybit-linear", frames("bybit-linear")[1])
        self.assertEqual([(r["instrument"], r["side_as_stated"], r["price"], r["size"], r["size_unit"], r["source_ts"]) for r in rows],
                         [("BTCUSDT", "Sell", "47716.30", "0.076", "base", 1797040819970),
                          ("BTCUSDT", "Sell", "47707.90", "0.004", "base", 1797040820081)])
        self.assertEqual({(r["received_at"], r["session_id"], r["seq"], r["sampled"]) for r in rows},
                         {(1797040900000, "s1", 1, False)})
        self.assertEqual(decoded("bybit-inverse", frames("bybit-inverse")[0])[0]["size_unit"], "quote")

    def test_binance_rows_are_marked_sampled_and_carry_the_order_detail(self):
        row, = decoded("binance-coinm", frames("binance-coinm")[0])
        self.assertEqual((row["instrument"], row["side_as_stated"], row["price"], row["size"], row["size_unit"]),
                         ("BTCUSD_PERP", "BUY", "47810.5", "75", "contracts"))
        self.assertTrue(row["sampled"])
        self.assertEqual(row["source_ts"], 1797050723159)
        self.assertEqual(row["venue_detail"]["ap"], "47647.5")
        self.assertEqual(decoded("binance-usdm", frames("binance-usdm")[0]), [])

    def test_okx_expands_details_and_keeps_only_btc_instruments(self):
        rows = decoded("okx-swap", frames("okx-swap")[3])
        self.assertEqual([(r["instrument"], r["size"], r["source_ts"], r["venue_detail"]["bkLoss"]) for r in rows],
                         [("BTC-USD-SWAP", "3", 1797040870000, "0"), ("BTC-USD-SWAP", "2", 1797040870100, "1.5")])
        self.assertTrue(filter_holds(decode, classify))

    def test_control_and_error_lines_decode_to_nothing(self):
        for source, index in (("bybit-linear", 0), ("bybit-linear", 3), ("okx-swap", 0), ("okx-swap", 4)):
            self.assertEqual(decoded(source, frames(source)[index]), [])


class CollectorTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "observational"

    def tearDown(self):
        self._tmp.cleanup()

    def collect(self, source, scripts, *, pressure=lambda: NORMAL, tuning=FAST):
        store = SourceStore(self.root, "liquidation", source, collector_commit="c0ffee",
                            profile_version=PROFILES[source].profile_version)

        async def go():
            stop = asyncio.Event()
            connect = FakeConnect(scripts, stop)
            store.open()
            try:
                await asyncio.wait_for(run_stream_source(
                    store, PROFILES[source], stop=stop, pressure=pressure,
                    connect=connect, clock_state=lambda: CLOCK, tuning=tuning), timeout=20)
            finally:
                store.close()
            return connect

        return store, asyncio.run(go())


class CollectorTests(CollectorTestCase):
    def test_a_drop_ends_the_session_disconnect_and_the_next_session_continues(self):
        usdm = frames("binance-usdm")
        store, connect = self.collect("binance-usdm", [[usdm[0], usdm[1], Closed("reset")], [usdm[1], "STOP"]])
        self.assertEqual(connect.urls, [PROFILES["binance-usdm"].url] * 2)
        self.assertEqual([s.sent for s in connect.sockets], [[], []])  # no subscription for a stream URL
        lines = sealed_lines(store.base)
        self.assertEqual(len(lines), 2)  # the SQDUSDT frame was discarded, not stored
        self.assertEqual(len({line["session"] for line in lines}), 2)
        self.assertTrue(all(line["msg"]["o"]["s"] == "BTCUSDT" for line in lines))
        ends = [r for r in session_records(store.base) if r["event"] == "end"]
        self.assertEqual([r["end_reason"] for r in ends], ["disconnect", "clean_stop"])
        self.assertEqual({k: ends[0]["detail"][k] for k in ("received", "kept", "discarded")},
                         {"received": 2, "kept": 1, "discarded": 1})
        self.assertIn("Closed: reset", ends[0]["detail"]["error"])
        starts = [r for r in session_records(store.base) if r["event"] == "start"]
        self.assertEqual(starts[0]["clock"], CLOCK)
        self.assertEqual(starts[0]["detail"]["url"], PROFILES["binance-usdm"].url)

    def test_the_subscription_is_sent_and_control_frames_are_stored_keepalives_are_not(self):
        bybit = frames("bybit-linear")
        store, connect = self.collect("bybit-linear", [[bybit[0], bybit[2], bybit[1], "STOP"]])
        self.assertEqual(connect.sockets[0].sent, [PROFILES["bybit-linear"].subscribe])
        lines = sealed_lines(store.base)
        self.assertEqual([line["msg"].get("op") or line["msg"].get("topic") for line in lines],
                         ["subscribe", "allLiquidation.BTCUSDT"])
        end = [r for r in session_records(store.base) if r["event"] == "end"][0]
        self.assertEqual((end["detail"]["keepalive"], end["detail"]["kept"]), (1, 2))

    def test_a_venue_error_is_stored_and_ends_the_session_source_refused(self):
        okx = frames("okx-swap")
        store, _ = self.collect("okx-swap", [[okx[4]], ["STOP"]])
        lines = sealed_lines(store.base)
        self.assertEqual(lines[0]["msg"]["event"], "error")
        self.assertEqual([r["end_reason"] for r in session_records(store.base) if r["event"] == "end"],
                         ["source_refused", "clean_stop"])

    def test_a_failed_connection_is_a_disconnect_and_is_retried(self):
        store, connect = self.collect("bybit-inverse", [Closed("dns"), ["STOP"]])
        self.assertEqual(len(connect.urls), 2)
        self.assertEqual([r["end_reason"] for r in session_records(store.base) if r["event"] == "end"],
                         ["disconnect", "clean_stop"])

    def test_keepalives_follow_each_venue(self):
        tuning = replace(FAST, keepalive_seconds=0)
        for source, expected in (("bybit-linear", '{"op":"ping"}'), ("okx-swap", "ping")):
            _, connect = self.collect(source, [["STOP"]], tuning=tuning)
            self.assertIn(expected, connect.sockets[0].sent)
        _, connect = self.collect("binance-coinm", [["STOP"]], tuning=tuning)
        self.assertGreaterEqual(connect.sockets[0].pings, 1)

    def test_exhausted_pressure_starts_no_session_and_opens_no_connection(self):
        calls = []

        def pressure_after(stop):
            def reading():
                calls.append(1)
                if len(calls) >= 3:
                    stop.set()
                return PressureReading("EXHAUSTED", "d-full")
            return reading

        store = SourceStore(self.root, "liquidation", "bybit-linear", collector_commit="c0ffee",
                            profile_version="bybit-linear-liquidation-v1")

        async def go():
            stop = asyncio.Event()
            connect = FakeConnect([], stop)
            with store:
                await run_stream_source(store, PROFILES["bybit-linear"], stop=stop, pressure=pressure_after(stop),
                                        connect=connect, clock_state=lambda: CLOCK, tuning=FAST)
            return connect

        connect = asyncio.run(go())
        self.assertEqual(connect.urls, [])
        self.assertEqual(session_records(store.base), [])

    def test_pressure_reaching_exhausted_during_a_session_ends_it_pressure(self):
        readings = iter([NORMAL] + [PressureReading("EXHAUSTED", "d-full")] * 3)
        state = {}

        def pressure():
            try:
                return next(readings)
            except StopIteration:
                state["stop"].set()
                return PressureReading("EXHAUSTED", "d-full")

        store = SourceStore(self.root, "liquidation", "okx-swap", collector_commit="c0ffee",
                            profile_version="okx-swap-liquidation-v1")

        async def go():
            stop = asyncio.Event()
            state["stop"] = stop
            with store:
                await run_stream_source(store, PROFILES["okx-swap"], stop=stop, pressure=pressure,
                                        connect=FakeConnect([[frames("okx-swap")[1]]], stop), clock_state=lambda: CLOCK,
                                        tuning=replace(FAST, pressure_check_seconds=0))

        asyncio.run(go())
        ends = [r for r in session_records(store.base) if r["event"] == "end"]
        self.assertEqual(ends[0]["end_reason"], "pressure")
        self.assertEqual(ends[0]["detail"]["pressure"]["state"], "EXHAUSTED")


class NormalizeTests(CollectorTestCase):
    def test_sealed_hours_become_parquet_rows_equal_to_the_decoder_once(self):
        okx = frames("okx-swap")
        store, _ = self.collect("okx-swap", [[okx[0], okx[1], okx[2], okx[3], "STOP"]])
        written = normalize_pending(store.base, PROFILES["okx-swap"])
        self.assertEqual(len(written), 1)
        table = pq.read_table(written[0])
        rows = table.to_pylist()
        self.assertEqual([(r["instrument"], r["size"]) for r in rows],
                         [("BTC-USDT-SWAP", "11.52"), ("BTC-USD-SWAP", "3"), ("BTC-USD-SWAP", "2")])
        manifest_path = next((store.base / "raw").rglob("*.manifest.json"))
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual({r["available_at"] for r in rows}, {manifest["sealed_at"]})
        self.assertEqual([r["raw_line"] for r in rows], [2, 3, 3])  # line 1 is the subscription ack
        self.assertEqual(table.schema.metadata[b"observation.sealed_sha256"].decode(), manifest["sealed_sha256"])
        self.assertEqual(json.loads(rows[1]["venue_detail"]), {"bkLoss": "0", "ccy": "", "posSide": "long"})
        self.assertEqual(normalize_pending(store.base, PROFILES["okx-swap"]), [])

    def test_an_hour_without_observations_still_gets_an_empty_file_and_a_tampered_seal_is_refused(self):
        okx = frames("okx-swap")
        store, _ = self.collect("okx-swap", [[okx[0], "STOP"]])
        written = normalize_pending(store.base, PROFILES["okx-swap"])
        self.assertEqual(pq.read_table(written[0]).num_rows, 0)
        written[0].unlink()
        gz = next((store.base / "raw").rglob("*.jsonl.gz"))
        data = gz.read_bytes()
        gz.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        with self.assertRaises(ObservationStoreError):
            normalize_pending(store.base, PROFILES["okx-swap"])

    def test_run_family_closes_every_store_and_normalizes_on_exit(self):
        async def go():
            stop = asyncio.Event()
            connect = FakeConnect([[frames("okx-swap")[1], "STOP"]], stop)
            await asyncio.wait_for(run_family(self.root, "liquidation", collector_commit="c0ffee", stop=stop,
                                              pressure=lambda: NORMAL, sources=("okx-swap",), connect=connect,
                                              clock_state=lambda: CLOCK, tuning=FAST), timeout=20)

        asyncio.run(go())
        base = self.root / "liquidation" / "okx-swap"
        self.assertEqual(len(list((base / "norm" / liquidation.DECODER_VERSION).rglob("*.parquet"))), 1)
        self.assertFalse((base / "sessions" / "open.json").exists())
        with self.assertRaises(ValueError):
            asyncio.run(run_family(self.root, "liquidation", collector_commit="c", stop=asyncio.Event(), pressure=lambda: NORMAL, sources=("okx-swap", "nope")))

    def test_the_cli_parses(self):
        result = subprocess.run([sys.executable, str(ROOT / "tools" / "observation_collector.py"), "--help"],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--collector-commit", result.stdout)


class MutationChecks(unittest.TestCase):
    def test_a_mutated_unit_or_instrument_set_is_detected(self):
        mutants = (
            PROFILES | {"bybit-inverse": replace(PROFILES["bybit-inverse"], size_unit="base")},
            PROFILES | {"binance-coinm": replace(PROFILES["binance-coinm"], size_unit="base")},
            PROFILES | {"okx-swap": replace(PROFILES["okx-swap"], instruments=frozenset({"BTC-USDT-SWAP", "ETH-USDT-SWAP"}))},
            PROFILES | {"binance-usdm": replace(PROFILES["binance-usdm"], sampled=False)},
        )
        for mutant in mutants:
            self.assertFalse(profiles_hold(mutant))

    def test_a_filter_that_keeps_foreign_instruments_is_detected(self):
        wide = {s: replace(p, instruments=p.instruments | {"ETH-USDT-SWAP", "SQDUSDT", "XRP-USDT-SWAP"}) for s, p in PROFILES.items()}
        with patch.object(liquidation, "PROFILES", wide):
            self.assertFalse(filter_holds(lambda profile, line: decode(wide[profile.source], line),
                                          lambda profile, frame: classify(wide[profile.source], frame)))


if __name__ == "__main__":
    result = unittest.main(verbosity=2, exit=False)
    raise SystemExit(0 if result.result.wasSuccessful() else 1)
