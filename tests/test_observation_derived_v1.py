"""ADR-0076 Q08: derived views (perp-oi-aggregate, depth-bands, option-max-pain, option-skew, realized-vol-1m).

No network. Venue payloads are the recorded ones (``tests/fixtures/observations``) or built in the
recorded shapes with chosen values, so each quantity has a hand-computed expected value. They are
written through the Q01 store and read back through the reader, at one ``as_of``.
"""

from __future__ import annotations

import copy
from decimal import Decimal
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from quant_platform.application.market_data import ConsumerApiError  # noqa: E402
from quant_platform.application.observation_read_transport import (  # noqa: E402
    OPERATIONS, decode_obs_read_request, execute_obs_read,
)
from quant_platform.observations import SourceStore  # noqa: E402
from quant_platform.observations import depth_sample, kline_1m, option_chain, perp_oi  # noqa: E402
from quant_platform.observations.derived import VIEWS, derive, max_pain, oi_btc, realized_vol  # noqa: E402
from quant_platform.observations.reader import ObservationReadError, ObservationReader  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "observations"
CLOCK = {"synchronized": True}
T0 = 1798156800000  # 2026-12-25T00:00:00Z
T_REC = 1797197200000  # 2026-12-13T21:26:40Z, when the option-chain responses were recorded
HOUR = 3_600_000
MIN = 60_000
MODULES = {"perp-oi": perp_oi, "depth-sample": depth_sample, "kline-1m": kline_1m, "option-chain": option_chain}


def recorded(name: str) -> list[dict]:
    return [json.loads(line) for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines()]


class Clock:
    def __init__(self, now: int):
        self.now = now

    def __call__(self) -> int:
        return self.now


class Tier:
    """An observational root written through the Q01 store, all families, one shared clock."""

    def __init__(self, root: Path):
        self.root, self.clock, self.stores = root, Clock(T0), {}
        self.session_start = T0  # every session covers the windows the tests read: no collection gap

    def store(self, family: str, source: str) -> SourceStore:
        if (family, source) not in self.stores:
            profile = MODULES[family].PROFILES[source]
            store = SourceStore(self.root, family, source, collector_commit="c0ffee",
                                profile_version=profile.profile_version, clock_ms=self.clock)
            now, self.clock.now = self.clock.now, self.session_start
            store.open()
            store.start_session(CLOCK)
            self.clock.now = now
            self.stores[(family, source)] = store
        return self.stores[(family, source)]

    def at(self, ms: int) -> "Tier":
        self.clock.now = ms
        for store in self.stores.values():
            store.seal_due()
        return self

    def append(self, family: str, source: str, ms: int, payload: dict) -> None:
        self.at(ms).store(family, source).append(payload)

    def poll(self, family: str, source: str, ms: int, body, *, kind: str = "history", status: int = 200) -> None:
        self.append(family, source, ms, {"request": {"kind": kind, "acquisition": kind, "url": "https://example.invalid/",
                                                     "requested_at": ms - 100, "window": None},
                                         "status": status, "body": body})

    def snapshot(self, source: str, ms: int, responses: list[dict], snapshot_id: str) -> None:
        profile = option_chain.PROFILES[source]
        self.append("option-chain", source, ms, {"snapshot_id": snapshot_id, "snapshot": {
            "started_at": ms - 500, "finished_at": ms, "status": option_chain.snapshot_status(profile, responses),
            "requests": len(responses), "error": None, "responses": responses}})

    def close(self) -> None:
        for store in self.stores.values():
            store.close()


def bybit_buckets(*items: tuple[int, str]) -> dict:
    return {"retCode": 0, "retMsg": "OK", "result": {"symbol": "BTCUSDT", "category": "linear",
                                                     "list": [{"openInterest": oi, "timestamp": str(ts)} for ts, oi in items]},
            "time": items[0][0] + 1000}


def binance_buckets(*items: tuple[int, str]) -> list:
    return [{"symbol": "BTCUSDT", "sumOpenInterest": oi, "sumOpenInterestValue": "1", "timestamp": ts} for ts, oi in items]


def deribit_option(name: str, oi: float, iv: float, underlying: float = 100000.0) -> dict:
    return {"instrument_name": name, "open_interest": oi, "mark_iv": iv, "mark_price": 0.01,
            "underlying_price": underlying, "underlying_index": "BTC-25DEC26", "creation_timestamp": T0,
            "last": None, "volume": 0.0}


def response(kind: str, body, status: int = 200) -> dict:
    return {"kind": kind, "url": "https://example.invalid/" + kind, "requested_at": T0, "received_at": T0 + 50,
            "status": status, "body": body}


def recorded_snapshot(source: str, note: str = "ok") -> list[dict]:
    entry = next(r for r in recorded("option_chain_responses_v1.jsonl") if r["source"] == source and r["note"] == note)
    return [{"kind": r["kind"], "url": r["url"], "requested_at": T0, "received_at": T0 + 50, "status": r["status"],
             "body": json.loads(r["body_text"])} for r in entry["responses"]]


def kline_body(response_time: int, candles: list[tuple[int, str]]) -> dict:
    rows = [[str(t), c, c, c, c, "1", "1"] for t, c in sorted(candles, reverse=True)]
    return {"retCode": 0, "retMsg": "OK", "result": {"symbol": "BTCUSDT", "category": "linear", "list": rows},
            "time": response_time}


class DerivedTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tier = Tier(Path(self._tmp.name) / "observational")

    def tearDown(self):
        self.tier.close()
        self._tmp.cleanup()

    def derive(self, view, start, end, *, now=None, **kwargs):
        self.tier.at(now if now is not None else max(self.tier.clock.now, end + 1000))
        reader = ObservationReader(self.tier.root, clock_ms=self.tier.clock)
        kwargs.setdefault("sources", None)
        kwargs.setdefault("include_unsealed", True)
        return derive(reader, view=view, start=start, end=end, **kwargs)


class PerpOiAggregateTests(DerivedTestCase):
    def build(self):
        b1, b2 = T0 + 5 * MIN, T0 + 10 * MIN
        self.tier.poll("perp-oi", "bybit-linear", T0 + 11 * MIN, bybit_buckets((b2, "70.5"), (b1, "70.25")))
        self.tier.poll("perp-oi", "binance-usdm", T0 + 11 * MIN, binance_buckets((b1, "100.125")))
        self.tier.poll("perp-oi", "bybit-linear", T0 + 12 * MIN, bybit_buckets((b1, "70.3")))  # a later fetch
        return b1, b2

    def test_buckets_sum_exactly_and_a_missing_source_is_partial(self):
        b1, b2 = self.build()
        result = self.derive("perp-oi-aggregate", T0, T0 + HOUR)
        points = {p["source_ts"]: p for p in result["points"]}
        self.assertEqual(("170.425", "base", "complete"), (points[b1]["open_interest"], points[b1]["unit"], points[b1]["status"]))
        self.assertEqual(points[b1]["by_source"]["bybit-linear"]["open_interest"], "70.3")  # the latest fetch wins
        self.assertEqual(("70.5", ["binance-usdm"], "partial"),
                         (points[b2]["open_interest"], points[b2]["sources_missing"], points[b2]["status"]))
        self.assertEqual("partial", result["status"])
        self.assertEqual(("perp-oi-aggregate", "perp-oi-aggregate-v1"), (result["view"], result["view_version"]))
        self.assertEqual(["perp-oi-decoder-v1"], result["inputs"]["decoder_versions"])

    def test_as_of_excludes_a_later_observation(self):
        b1, _ = self.build()
        result = self.derive("perp-oi-aggregate", T0, T0 + HOUR, as_of=T0 + 11 * MIN + 500, now=T0 + 13 * MIN)
        point = {p["source_ts"]: p for p in result["points"]}[b1]
        self.assertEqual("70.25", point["by_source"]["bybit-linear"]["open_interest"])
        self.assertEqual(T0 + 11 * MIN + 500, result["as_of"])


class DepthBandsTests(DerivedTestCase):
    def bodies(self):
        bodies = {r["source"]: json.loads(r["body_text"]) for r in recorded("depth_sample_responses_v1.jsonl")
                  if r["note"] == "ok"}
        bybit, binance = copy.deepcopy(bodies["bybit-linear"]), copy.deepcopy(bodies["binance-usdm"])
        bybit["result"]["ts"], binance["T"] = T0 + 10_000, T0 + 10_400  # 400 ms apart
        return bybit, binance

    @staticmethod
    def oracle(bids, asks, pct):
        mid = (Decimal(bids[0][0]) + Decimal(asks[0][0])) / 2
        low, high = mid * (1 - Decimal(pct) / 100), mid * (1 + Decimal(pct) / 100)
        return (sum(Decimal(q) for p, q in bids if Decimal(p) >= low), sum(Decimal(q) for p, q in asks if Decimal(p) <= high))

    def test_bands_of_recorded_books_and_a_pair_within_the_tolerance(self):
        bybit, binance = self.bodies()
        self.tier.poll("depth-sample", "bybit-linear", T0 + 11_000, bybit, kind="live")
        self.tier.poll("depth-sample", "binance-usdm", T0 + 11_000, binance, kind="live")
        result = self.derive("depth-bands", T0, T0 + MIN, params={"bands_pct": [0.05], "pair_tolerance_ms": 1000},
                             sources=["bybit-linear", "binance-usdm"])
        (sample,) = result["points"]["samples"]["bybit-linear"]
        bid, ask = self.oracle(bybit["result"]["b"], bybit["result"]["a"], "0.05")
        self.assertEqual((Decimal(sample["bands"][0]["bid_qty"]), Decimal(sample["bands"][0]["ask_qty"])), (bid, ask))
        (pair,) = result["points"]["pairs"]
        other_bid, other_ask = self.oracle(binance["bids"], binance["asks"], "0.05")
        self.assertEqual((pair["status"], pair["spread_ms"]), ("complete", 400))
        self.assertEqual(Decimal(pair["bands"][0]["bid_qty"]), bid + other_bid)
        self.assertEqual("complete", result["status"])

    def test_a_pair_outside_the_tolerance_is_partial_and_a_band_beyond_the_depth_is_marked(self):
        bybit, binance = self.bodies()
        self.tier.poll("depth-sample", "bybit-linear", T0 + 11_000, bybit, kind="live")
        self.tier.poll("depth-sample", "binance-usdm", T0 + 11_000, binance, kind="live")
        result = self.derive("depth-bands", T0, T0 + MIN, params={"bands_pct": [5], "pair_tolerance_ms": 100},
                             sources=["bybit-linear", "binance-usdm"])
        (pair,) = result["points"]["pairs"]  # the anchor is the first source in the reader's order
        self.assertEqual((pair["status"], pair["sources_missing"]), ("partial", ["bybit-linear"]))
        band = result["points"]["samples"]["bybit-linear"][0]["bands"][0]
        self.assertEqual((band["bid_reached"], band["ask_reached"]), (False, False))  # 500 levels do not reach 5%
        self.assertEqual("partial", result["status"])

    def test_parameters_are_checked(self):
        for params in ({"bands_pct": []}, {"bands_pct": [50]}, {"pair_tolerance_ms": -1}, {"nope": 1}):
            with self.subTest(params=params), self.assertRaises(ObservationReadError) as raised:
                self.derive("depth-bands", T0, T0 + MIN, params=params)
            self.assertEqual("invalid_params", raised.exception.reason)


class OptionTestCase(DerivedTestCase):
    def deribit_chain(self, ms: int, snapshot_id: str, *, ois=(1.0, 2.0)):
        """Expiry 2026-12-25: a 1 BTC call at 100000 and 2 BTC put at 120000; listed strikes 100000..120000."""

        options = [deribit_option("BTC-25DEC26-100000-C", ois[0], 55.0), deribit_option("BTC-25DEC26-110000-C", 0.0, 52.0),
                   deribit_option("BTC-25DEC26-120000-C", 0.0, 50.0), deribit_option("BTC-25DEC26-80000-P", 0.0, 70.0),
                   deribit_option("BTC-25DEC26-90000-P", 0.0, 65.0), deribit_option("BTC-25DEC26-100000-P", 0.0, 60.0),
                   deribit_option("BTC-25DEC26-120000-P", ois[1], 58.0)]
        self.tier.snapshot("deribit", ms, [response("option_summary", {"result": options})], snapshot_id)


class MaxPainTests(OptionTestCase):
    def test_the_minimum_of_the_intrinsic_payout(self):
        # pain(100k) = 2*20k = 40k; pain(110k) = 1*10k + 2*10k = 30k; pain(120k) = 1*20k = 20k
        strike, curve = max_pain([(Decimal(100000), "call", Decimal(1)), (Decimal(110000), "call", Decimal(0)),
                                  (Decimal(120000), "put", Decimal(2))])
        self.assertEqual(strike, Decimal(120000))
        self.assertEqual(curve, [(Decimal(100000), Decimal(40000)), (Decimal(110000), Decimal(30000)),
                                 (Decimal(120000), Decimal(20000))])
        self.assertEqual(max_pain([(Decimal(1), "call", Decimal(1)), (Decimal(3), "put", Decimal(1))])[0], Decimal(1))  # tie

    def test_the_view_over_a_snapshot_names_its_inputs(self):
        self.deribit_chain(T0 + MIN, "d-1")
        result = self.derive("option-max-pain", T0, T0 + 5 * MIN, sources=["deribit"], params={"expiry": "2026-12-25"})
        (point,) = result["points"]
        (expiry,) = point["expiries"]
        self.assertEqual(("120000", "1", "2", 2.0), (expiry["max_pain_strike"], expiry["call_oi_btc"],
                                                       expiry["put_oi_btc"], expiry["put_call_oi_ratio"]))
        self.assertEqual(["80000", "80000"], expiry["pain_curve"][0])  # 2 BTC of 120k puts, 40k in the money
        source = expiry["by_source"]["deribit"]
        self.assertEqual(("d-1", "delayed", 28_800_000), (source["snapshot_id"], source["oi_delay_status"], source["oi_delay_ms"]))
        self.assertEqual("complete", result["status"])

    def test_a_missing_venue_makes_the_sum_partial_and_delays_are_declared(self):
        self.deribit_chain(T0 + MIN, "d-1")
        self.tier.snapshot("bybit-option", T0 + MIN, recorded_snapshot("bybit-option"), "b-1")
        result = self.derive("option-max-pain", T0, T0 + 5 * MIN, sources=["deribit", "bybit-option", "okx-option"])
        (point,) = result["points"]
        self.assertEqual((point["sources_missing"], point["status"], point["oi_times_differ"]),
                         (["okx-option"], "partial", True))
        excluded = self.derive("option-max-pain", T0, T0 + 5 * MIN, sources=["deribit", "bybit-option"],
                               params={"exclude_delayed": True})["points"][0]
        self.assertEqual((excluded["sources_used"], excluded["sources_excluded_delayed"]), (["bybit-option"], ["deribit"]))

    def test_a_snapshot_older_than_max_age_is_not_used_and_steps_evaluate_each_instant(self):
        self.deribit_chain(T0 + MIN, "d-1")
        self.deribit_chain(T0 + 6 * MIN, "d-2", ois=(5.0, 0.0))
        result = self.derive("option-max-pain", T0, T0 + 30 * MIN, sources=["deribit"],
                             params={"expiry": "2026-12-25", "step_ms": 300_000, "max_age_ms": 600_000})
        by_at = {p["at"]: p for p in result["points"]}
        self.assertEqual(6, len(by_at))
        self.assertEqual("d-1", by_at[T0 + 5 * MIN]["expiries"][0]["by_source"]["deribit"]["snapshot_id"])
        self.assertEqual("d-2", by_at[T0 + 10 * MIN]["expiries"][0]["by_source"]["deribit"]["snapshot_id"])
        self.assertEqual("80000", by_at[T0 + 10 * MIN]["expiries"][0]["max_pain_strike"])  # calls only: no pain up to 100k, lowest wins
        self.assertEqual(([], ["deribit"]), (by_at[T0 + 20 * MIN]["sources_used"], by_at[T0 + 20 * MIN]["sources_missing"]))

    def test_an_incomplete_snapshot_is_partial(self):
        parts = recorded_snapshot("binance-option")
        parts = [p for p in parts if p["kind"] != "open_interest"] + [recorded_snapshot("binance-option", "oi_error")[0]
                                                                     | {"kind": "open_interest"}]
        self.tier.snapshot("binance-option", T0 + MIN, parts, "n-1")
        result = self.derive("option-max-pain", T0, T0 + 5 * MIN, sources=["binance-option"])
        self.assertEqual(("partial", ["a venue snapshot is incomplete"]), (result["status"], result["partial_reasons"]))

    def test_recorded_venues_convert_their_oi_to_btc(self):
        for source in ("deribit", "bybit-option", "binance-option", "okx-option"):
            self.tier.snapshot(source, T0 + MIN, recorded_snapshot(source), source + "-1")
        self.tier.at(T0 + 2 * MIN)
        rows = ObservationReader(self.tier.root, clock_ms=self.tier.clock).query(
            family="option-chain", sources=None, axis="received_at", start=T0, end=T0 + HOUR,
            include_unsealed=True, limit=10_000)["rows"]
        for row in rows:
            with self.subTest(instrument=row["instrument"]):
                if row["open_interest"] is None:
                    continue
                expected = {"deribit": Decimal(row["open_interest"]), "bybit": Decimal(row["open_interest"]),
                            "binance": Decimal(row["open_interest"]),
                            "okx": Decimal(row["open_interest_value"] or "NaN")}[row["venue"]]
                self.assertEqual(oi_btc(row), expected)
        okx = [r for r in rows if r["venue"] == "okx" and r["open_interest"] not in (None, "0")]
        self.assertTrue(okx and all(Decimal(r["open_interest"]) / 100 == oi_btc(r) for r in okx))  # 0.01 BTC contracts


class SkewTests(OptionTestCase):
    def test_interpolated_put_and_call_iv_at_the_declared_moneyness(self):
        self.deribit_chain(T0 + MIN, "d-1")
        result = self.derive("option-skew", T0, T0 + 5 * MIN, sources=["deribit"], params={"expiry": "2026-12-25"})
        (entry,) = result["points"][0]["skews"]
        # put at 90000 = 0.65; call at 110000 = 0.52; ATM: put 0.60 and call 0.55
        self.assertEqual((entry["put_iv"], entry["call_iv"], entry["skew"], entry["atm_iv"]), (0.65, 0.52, 0.13, 0.575))
        self.assertEqual((entry["reference_price"], entry["reference_kind"]), (100000.0, "underlying"))
        wider = self.derive("option-skew", T0, T0 + 5 * MIN, sources=["deribit"],
                            params={"expiry": "2026-12-25", "moneyness": 0.25})
        (entry,) = wider["points"][0]["skews"]
        self.assertEqual((entry["put_iv"], entry["call_iv"], entry["skew"]), (None, None, None))  # no extrapolation
        self.assertEqual(entry["missing"], ["put_iv", "call_iv"])
        self.assertEqual("partial", wider["status"])

    def test_recorded_venues_give_a_fraction_iv_each(self):
        self.tier.session_start = self.tier.clock.now = T_REC
        for source in ("deribit", "bybit-option", "binance-option", "okx-option"):
            self.tier.snapshot(source, T_REC + MIN, recorded_snapshot(source), source + "-1")
        result = self.derive("option-skew", T_REC, T_REC + 5 * MIN, params={"moneyness": 0.05})
        kinds = {e["source"]: e["reference_kind"] for e in result["points"][0]["skews"]}
        self.assertEqual(kinds, {"deribit": "underlying", "bybit-option": "underlying", "binance-option": "index",
                                 "okx-option": "forward"})
        for entry in result["points"][0]["skews"]:
            for value in (entry["put_iv"], entry["call_iv"], entry["atm_iv"]):
                self.assertTrue(value is None or 0 < value < 5, entry)


class RealizedVolTests(DerivedTestCase):
    def build(self, *, missing=None):
        closes = {T0 + k * MIN: ("100" if k % 2 == 0 else "101") for k in range(0, 8) if k != missing}
        candles = sorted(closes.items())
        self.tier.poll("kline-1m", "bybit-linear", T0 + 8 * MIN + 5000, kline_body(T0 + 8 * MIN + 1000, candles))

    def test_trailing_window_of_closed_candles(self):
        self.build()
        result = self.derive("realized-vol-1m", T0 + 4 * MIN, T0 + 8 * MIN, params={"window_minutes": 4})
        values = {p["candle_open"]: p["realized_vol"] for p in result["points"]}
        r = math.log(101 / 100)
        self.assertAlmostEqual(values[T0 + 4 * MIN], math.sqrt(4 * r * r * 525_600 / 4), places=5)
        self.assertEqual("complete", result["status"])
        self.assertEqual(realized_vol([Decimal(100), Decimal(101), Decimal(100)]), math.sqrt(2 * r * r * 525_600 / 2))

    def test_a_missing_minute_is_a_null_point_never_filled(self):
        self.build(missing=5)
        result = self.derive("realized-vol-1m", T0 + 4 * MIN, T0 + 8 * MIN, params={"window_minutes": 2})
        by_open = {p["candle_open"]: p for p in result["points"]}
        self.assertEqual((by_open[T0 + 4 * MIN]["status"], by_open[T0 + 5 * MIN]["realized_vol"]), ("complete", None))
        self.assertEqual((by_open[T0 + 6 * MIN]["missing_minutes"], by_open[T0 + 7 * MIN]["missing_minutes"]), (1, 1))
        self.assertEqual("partial", result["status"])

    def test_an_open_candle_is_not_used(self):
        closes = [(T0 + k * MIN, "100") for k in range(0, 3)]
        self.tier.poll("kline-1m", "bybit-linear", T0 + 3 * MIN, kline_body(T0 + 2 * MIN + 30_000, closes))  # last still open
        result = self.derive("realized-vol-1m", T0 + 2 * MIN, T0 + 3 * MIN, params={"window_minutes": 2})
        self.assertEqual(result["points"][0]["missing_minutes"], 1)


class RequestTests(DerivedTestCase):
    def test_refusals_carry_a_stable_reason(self):
        cases = ((dict(view="nope"), "unknown_view"), (dict(start=T0, end=T0), "invalid_window"),
                 (dict(end=T0 + 7 * HOUR), "window_too_large"), (dict(sources=["okx-swap"]), "unknown_source"),
                 (dict(params={"expiry": "25DEC26"}), "invalid_params"), (dict(params={"step_ms": 1}), "invalid_params"),
                 (dict(include_unsealed="yes"), "invalid_request"))
        for overrides, reason in cases:
            request = dict(view="option-max-pain", start=T0, end=T0 + HOUR) | overrides
            with self.subTest(reason=reason), self.assertRaises(ObservationReadError) as raised:
                self.derive(**request)
            self.assertEqual(reason, raised.exception.reason)

    def test_every_view_is_versioned_and_reads_one_family(self):
        self.assertEqual(set(VIEWS), {"perp-oi-aggregate", "depth-bands", "option-max-pain", "option-skew",
                                      "realized-vol-1m"})
        for name, view in VIEWS.items():
            self.assertEqual(view.version, name + "-v1")
            self.assertIn(view.family, MODULES)

    def test_derive_is_an_obs_read_operation_with_a_closed_body(self):
        self.assertIn("derive", OPERATIONS)
        with self.assertRaises(ConsumerApiError):
            decode_obs_read_request("derive", {"view": "option-skew"})
        self.deribit_chain_for_transport()
        self.tier.at(T0 + 10 * MIN)
        reader = ObservationReader(self.tier.root, clock_ms=self.tier.clock)
        body = {"view": "option-max-pain", "sources": ["deribit"], "start": T0, "end": T0 + 5 * MIN, "as_of": None,
                "include_unsealed": True, "params": {"expiry": "2026-12-25"}}
        reply = execute_obs_read(reader, decode_obs_read_request("derive", body))
        self.assertEqual(("inline", "derive", "120000"),
                         (reply["delivery"], reply["data"]["operation"], reply["data"]["points"][0]["expiries"][0]["max_pain_strike"]))
        with self.assertRaises(ConsumerApiError) as raised:
            execute_obs_read(reader, ("derive", body | {"view": "nope"}))
        self.assertEqual("invalid_request", raised.exception.code.value)

    def deribit_chain_for_transport(self):
        OptionTestCase.deribit_chain(self, T0 + MIN, "d-1")


def pain_holds(pain_fn) -> bool:
    strike, _ = pain_fn([(Decimal(100000), "call", Decimal(1)), (Decimal(110000), "call", Decimal(0)),
                         (Decimal(120000), "put", Decimal(2))])
    return strike == Decimal(120000)


def okx_conversion_holds(convert) -> bool:
    row = {"venue": "okx", "open_interest": "746", "open_interest_unit": "contracts",
           "open_interest_value": "7.46", "open_interest_value_unit": "base"}
    return convert(row) == Decimal("7.46")


class MutationChecks(unittest.TestCase):
    def test_max_pain_maximising_or_with_swapped_sides_is_detected(self):
        self.assertTrue(pain_holds(max_pain))

        def maximise(positions):
            _, curve = max_pain(positions)
            return max(curve, key=lambda item: item[1])[0], curve

        def swapped(positions):
            return max_pain([(k, "put" if side == "call" else "call", oi) for k, side, oi in positions])

        self.assertFalse(pain_holds(maximise))
        self.assertFalse(pain_holds(swapped))

    def test_okx_contracts_read_as_btc_are_detected(self):
        self.assertTrue(okx_conversion_holds(oi_btc))
        self.assertFalse(okx_conversion_holds(lambda row: Decimal(row["open_interest"])))

    def test_a_demeaned_or_unannualized_volatility_is_detected(self):
        closes = [Decimal(100), Decimal(101), Decimal(102)]
        r = [math.log(101 / 100), math.log(102 / 101)]
        expected = math.sqrt(sum(x * x for x in r) * 525_600 / 2)
        self.assertAlmostEqual(realized_vol(closes), expected)
        mean = sum(r) / 2
        self.assertNotAlmostEqual(math.sqrt(sum((x - mean) ** 2 for x in r) * 525_600 / 2), expected)
        self.assertNotAlmostEqual(math.sqrt(sum(x * x for x in r) / 2), expected)


if __name__ == "__main__":
    result = unittest.main(verbosity=2, exit=False)
    raise SystemExit(0 if result.result.wasSuccessful() else 1)
