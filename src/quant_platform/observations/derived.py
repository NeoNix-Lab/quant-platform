"""Derived views of the observational tier (ADR-0076 section 6.2; atom ``Q08``).

Versioned functions computed server-side over observations read at **one** ``as_of`` through the
read-only :class:`~quant_platform.observations.reader.ObservationReader`. Every result names its view
and version, its parameters (defaults resolved), its inputs (family, sources, decoder versions, rows
read, gaps and failed samples of the window) and whether it is ``complete`` or ``partial`` with the
reasons. A client draws these results; it does not compute them (AGENTS.md).

Views v1:

- ``perp-oi-aggregate``: per 5-minute bucket the venues state, the sum of perp OI over sources of the same
  unit; a bucket a requested source does not state is ``partial``.
- ``depth-bands``: per depth sample, bid and ask quantity within +/-x% of mid; a band the sampled depth does
  not reach is marked (the quantity is then a lower bound); samples of the sources are paired within a
  stated tolerance on the venues' times, else the pair is ``partial``.
- ``option-max-pain``: per expiry, the strike minimising the intrinsic value paid to option holders, over
  the OI of the declared venues converted to BTC; a venue without a usable snapshot makes it ``partial``;
  each venue's OI delay (section 5.4) is carried.
- ``option-skew``: per venue and expiry, put and call mark IV at a declared moneyness around the venue's
  stated reference price, interpolated linearly in strike, never extrapolated.
- ``realized-vol-1m``: realized volatility of the venue's closed 1-minute candles over a trailing window; a
  missing minute makes that point null and ``partial``, never filled.

Values the venues state are summed exactly (decimal text in, decimal text out); IV and volatility are
floats rounded to 6 digits.
"""

from __future__ import annotations

import bisect
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import math
from typing import Any

from .reader import MAX_LIMIT, ObservationReadError, ObservationReader

DERIVED_SCHEMA = "obs-derived-v1"
HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
MAX_POINTS = 2_000

# BTC per contract where a venue states OI in contracts (venue specifications; checked on recorded data:
# Binance sumOpenInterestUsd / sumOpenInterest equals the index, OKX oi / oiCcy equals 100).
CONTRACT_BTC = {"deribit": Decimal("1"), "binance": Decimal("1"), "okx": Decimal("0.01")}


def _refuse(message: str) -> ObservationReadError:
    return ObservationReadError("invalid_params", message)


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _text(number: Decimal) -> str:
    """Decimal text without exponent or trailing zeros."""

    text = format(number.normalize(), "f")
    return "0" if text in {"-0", ""} else text


def _round(value: float | None) -> float | None:
    return None if value is None or not math.isfinite(value) else round(value, 6)


def _day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).date().isoformat()


@dataclass(frozen=True, slots=True)
class View:
    name: str
    version: str
    family: str
    defaults: Mapping[str, Any]
    max_window_ms: int
    compute: Callable[..., dict[str, Any]]


class _Inputs:
    """Rows read at one ``as_of`` and what the reader said about the window."""

    def __init__(self, family: str, sources: list[str], as_of: int, availability: str):
        self.family, self.sources, self.as_of, self.availability = family, sources, as_of, availability
        self.rows_read = 0
        self.decoders: set[str] = set()
        self.failed: list[dict[str, Any]] = []
        self.gaps: list[dict[str, Any]] = []
        self.windows: list[dict[str, Any]] = []

    def read(self, reader: ObservationReader, *, axis: str, start: int, end: int,
             keep: Callable[[dict[str, Any]], dict[str, Any] | None] = lambda row: row) -> list[dict[str, Any]]:
        """Every row of the window at ``as_of``; ``keep`` may drop a row or keep a projection of it."""

        rows: list[dict[str, Any]] = []
        after = None
        while True:
            page = reader.query(family=self.family, sources=self.sources, axis=axis, start=start, end=end,
                                as_of=self.as_of, limit=MAX_LIMIT, include_unsealed=self.availability == "received",
                                after=after)
            for row in page["rows"]:
                self.rows_read += 1
                self.decoders.add(row["decoder_version"])
                kept = keep(row)
                if kept is not None:
                    rows.append(kept)
            if after is None:
                self.gaps.extend(gap | {"read_axis": axis} for gap in page["gaps"])
                self.windows.append({"axis": axis, "start": start, "end": end})
            self.failed.extend(page["failed_samples"])
            if page["complete"]:
                break
            after = page["cursor"]
        return rows

    def summary(self) -> dict[str, Any]:
        failed = {}
        for sample in self.failed:
            failed[sample["source"]] = failed.get(sample["source"], 0) + 1
        return {"family": self.family, "sources": self.sources, "decoder_versions": sorted(self.decoders),
                "windows_read": self.windows, "rows_read": self.rows_read, "gaps": self.gaps,
                "failed_samples_by_source": failed}


def _status(reasons: Sequence[str]) -> str:
    return "partial" if reasons else "complete"


# ---------------------------------------------------------------------------------------------- perp-oi

def _perp_oi_aggregate(reader, inputs: _Inputs, *, start: int, end: int, params: Mapping[str, Any]):
    rows = inputs.read(reader, axis="source_ts", start=start, end=end)
    latest: dict[tuple[str, int], dict[str, Any]] = {}
    units: dict[str, str] = {}
    for row in rows:
        if row["observation"] != "bucket":
            continue
        key = (row["source"], row["source_ts"])
        if key not in latest or row["received_at"] >= latest[key]["received_at"]:
            latest[key] = row
        units[row["source"]] = row["open_interest_unit"]
    reference = units.get(inputs.sources[0]) or next(iter(units.values()), None)
    excluded = sorted(s for s, u in units.items() if u != reference)
    points = []
    for ts in sorted({ts for _, ts in latest}):
        by_source = {}
        for source in inputs.sources:
            row = latest.get((source, ts))
            if row is not None and source not in excluded:
                by_source[source] = {"open_interest": row["open_interest"], "received_at": row["received_at"],
                                     "acquisition": row["acquisition"]}
        missing = [s for s in inputs.sources if s not in by_source]
        total = sum((_decimal(v["open_interest"]) or Decimal(0) for v in by_source.values()), Decimal(0))
        points.append({"source_ts": ts, "open_interest": _text(total), "unit": reference,
                       "sources_included": sorted(by_source), "sources_missing": missing,
                       "by_source": by_source, "status": _status(missing)})
    reasons = []
    if excluded:
        reasons.append("unit_mismatch: " + ", ".join(excluded))
    if any(p["status"] == "partial" for p in points):
        reasons.append("a bucket lacks a requested source")
    if not points:
        reasons.append("no bucket in the window")
    return {"points": points, "reasons": reasons,
            "notes": ["buckets are the venues' stated 5-minute instants (source_ts); the 60-second current "
                      "values are not aggregated",
                      "Bybit and Binance state their buckets at the same instants (checked on recorded data)"]}


# ---------------------------------------------------------------------------------------------- depth

def _bands(row: Mapping[str, Any], pcts: Sequence[Decimal]) -> dict[str, Any] | None:
    bids = [(Decimal(p), Decimal(q)) for p, q in row["bids"]]
    asks = [(Decimal(p), Decimal(q)) for p, q in row["asks"]]
    if not bids or not asks:
        return None
    mid = (bids[0][0] + asks[0][0]) / 2
    full_bids = row["bid_levels"] >= row["depth_requested"]
    full_asks = row["ask_levels"] >= row["depth_requested"]
    bands = []
    for pct in pcts:
        low, high = mid * (1 - pct / 100), mid * (1 + pct / 100)
        bands.append({
            "pct": _text(pct),
            "bid_qty": _text(sum((q for p, q in bids if p >= low), Decimal(0))),
            "ask_qty": _text(sum((q for p, q in asks if p <= high), Decimal(0))),
            # a band reaches beyond the deepest sampled level only if the venue returned the whole book
            "bid_reached": bids[-1][0] < low or not full_bids,
            "ask_reached": asks[-1][0] > high or not full_asks,
        })
    return {"mid": _text(mid), "bands": bands}


def _depth_bands(reader, inputs: _Inputs, *, start: int, end: int, params: Mapping[str, Any]):
    raw_pcts = params["bands_pct"]
    if (not isinstance(raw_pcts, list) or not 1 <= len(raw_pcts) <= 10
            or any(type(x) not in (int, float) or not 0 < x <= 10 for x in raw_pcts)):
        raise _refuse("bands_pct must be 1..10 numbers in (0, 10]")
    tolerance = params["pair_tolerance_ms"]
    if type(tolerance) is not int or not 0 <= tolerance <= 60_000:
        raise _refuse("pair_tolerance_ms must be an integer in 0..60000")
    pcts = [Decimal(repr(x)) for x in raw_pcts]
    rows = inputs.read(reader, axis="received_at", start=start, end=end)
    units = {row["source"]: row["size_unit"] for row in rows}
    samples: dict[str, list[dict[str, Any]]] = {s: [] for s in inputs.sources}
    for row in sorted(rows, key=lambda r: (r["source"], r["received_at"])):
        computed = _bands(row, pcts)
        if computed is None:
            continue
        samples[row["source"]].append({"source_ts": row["source_ts"], "received_at": row["received_at"],
                                       "size_unit": row["size_unit"], **computed})
    anchor, others = inputs.sources[0], inputs.sources[1:]
    timed = {s: sorted((m for m in samples[s] if m["source_ts"] is not None), key=lambda m: m["source_ts"])
             for s in others}
    keys = {s: [m["source_ts"] for m in timed[s]] for s in others}
    pairs = []
    if others:
        for sample in samples[anchor]:
            members = {anchor: sample}
            for other in others:
                best = None
                if sample["source_ts"] is not None:
                    at = bisect.bisect_left(keys[other], sample["source_ts"])
                    for candidate in timed[other][max(0, at - 1):at + 1]:
                        gap = abs(candidate["source_ts"] - sample["source_ts"])
                        if gap <= tolerance and (best is None or gap < best[0]):
                            best = (gap, candidate)
                if best is not None:
                    members[other] = best[1]
            missing = [s for s in inputs.sources if s not in members]
            compatible = len({m["size_unit"] for m in members.values()}) == 1
            bands = []
            for i, pct in enumerate(pcts):
                bands.append({
                    "pct": _text(pct),
                    "bid_qty": _text(sum((Decimal(m["bands"][i]["bid_qty"]) for m in members.values()), Decimal(0))),
                    "ask_qty": _text(sum((Decimal(m["bands"][i]["ask_qty"]) for m in members.values()), Decimal(0))),
                    "bid_reached": all(m["bands"][i]["bid_reached"] for m in members.values()),
                    "ask_reached": all(m["bands"][i]["ask_reached"] for m in members.values()),
                })
            pairs.append({"anchor_source_ts": sample["source_ts"],
                          "members": {s: {"source_ts": m["source_ts"], "received_at": m["received_at"]}
                                      for s, m in members.items()},
                          "spread_ms": (max(m["source_ts"] for m in members.values())
                                        - min(m["source_ts"] for m in members.values())) if not missing else None,
                          "sources_missing": missing, "bands": bands if compatible else None,
                          "status": _status(missing or ([] if compatible else ["unit"]))})
    reasons = []
    if len(set(units.values())) > 1:
        reasons.append("size units differ: pair sums are not computed")
    if any(not samples[s] for s in inputs.sources):
        reasons.append("a requested source has no sample in the window")
    if any(p["status"] == "partial" for p in pairs):
        reasons.append("a pair lacks a source within the tolerance")
    if any(not b["bid_reached"] or not b["ask_reached"] for ss in samples.values() for s in ss for b in s["bands"]):
        reasons.append("a band lies beyond the sampled depth: its quantity is a lower bound")
    return {"points": {"samples": samples, "pairs": pairs}, "reasons": reasons,
            "notes": ["mid = (best bid + best ask) / 2 of each sample; a band includes levels at its edge",
                      "pairs are matched on the venues' stated times (source_ts), nearest within the tolerance"]}


# ---------------------------------------------------------------------------------------------- options

def oi_btc(row: Mapping[str, Any]) -> Decimal | None:
    """The OI of one option row in BTC, from the unit the venue states (``None`` if not convertible)."""

    if row.get("open_interest_value_unit") == "base" and row.get("open_interest_value") is not None:
        return _decimal(row["open_interest_value"])
    value = _decimal(row.get("open_interest"))
    if value is None:
        return None
    if row.get("open_interest_unit") == "base":
        return value
    if row.get("open_interest_unit") == "contracts" and row["venue"] in CONTRACT_BTC:
        return value * CONTRACT_BTC[row["venue"]]
    return None


def _check_option_params(params: Mapping[str, Any]) -> None:
    expiry = params["expiry"]
    if expiry is not None:
        try:
            datetime.strptime(expiry, "%Y-%m-%d")
        except (TypeError, ValueError):
            raise _refuse("expiry must be YYYY-MM-DD or null") from None
    if params["step_ms"] is not None and (type(params["step_ms"]) is not int or params["step_ms"] < 300_000):
        raise _refuse("step_ms must be null or an integer >= 300000")
    if type(params["max_age_ms"]) is not int or not 60_000 <= params["max_age_ms"] <= HOUR_MS:
        raise _refuse("max_age_ms must be an integer in 60000..3600000")


def _instants(start: int, end: int, step: int | None) -> list[int]:
    if step is None:
        return [end]
    points = list(range(start + step, end + 1, step))
    if len(points) > MAX_POINTS:
        raise _refuse(f"at most {MAX_POINTS} evaluation instants")
    return points


_OPTION_FIELDS = ("source", "venue", "snapshot_id", "snapshot_status", "received_at", "oi_delay_status",
                  "oi_delay_ms", "expiry", "strike", "option_type", "open_interest", "open_interest_unit",
                  "open_interest_value", "open_interest_value_unit", "mark_iv", "mark_iv_unit", "underlying_price",
                  "underlying_kind")


def _snapshots_at(reader, inputs: _Inputs, *, start: int, end: int, params: Mapping[str, Any]):
    """For each evaluation instant t, the latest snapshot of each source received in [t - max_age, t)."""

    step, max_age = params["step_ms"], params["max_age_ms"]
    instants = _instants(start, end, step)
    lo = start if step is not None else max(start, end - max_age)
    wanted = params["expiry"]

    def slim(row: dict[str, Any]) -> dict[str, Any] | None:
        if wanted is not None and row["expiry"] != wanted:
            return None
        return {key: row[key] for key in _OPTION_FIELDS}

    rows = inputs.read(reader, axis="received_at", start=lo, end=end, keep=slim)
    snapshots: dict[str, dict[str, dict[str, Any]]] = {}
    for row in rows:
        entry = snapshots.setdefault(row["source"], {}).setdefault(
            row["snapshot_id"], {"snapshot_id": row["snapshot_id"], "received_at": row["received_at"],
                                 "status": row["snapshot_status"], "oi_delay_status": row["oi_delay_status"],
                                 "oi_delay_ms": row["oi_delay_ms"], "rows": []})
        entry["rows"].append(row)
    ordered = {s: sorted(v.values(), key=lambda e: e["received_at"]) for s, v in snapshots.items()}
    for instant in instants:
        chosen = {}
        for source in inputs.sources:
            usable = [e for e in ordered.get(source, ()) if max(lo, instant - max_age) <= e["received_at"] < instant]
            if usable:
                chosen[source] = usable[-1]
        yield instant, chosen


def _expiries(chosen: Mapping[str, Mapping[str, Any]], instant: int, wanted: str | None) -> list[str]:
    today = _day(instant)
    found = {row["expiry"] for e in chosen.values() for row in e["rows"] if row["expiry"] >= today}
    return [wanted] if wanted is not None else sorted(found)


def _snapshot_input(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {"snapshot_id": entry["snapshot_id"], "received_at": entry["received_at"],
            "snapshot_status": entry["status"], "oi_delay_status": entry["oi_delay_status"],
            "oi_delay_ms": entry["oi_delay_ms"]}


def max_pain(positions: Sequence[tuple[Decimal, str, Decimal]]) -> tuple[Decimal | None, list[tuple[Decimal, Decimal]]]:
    """``(strike, side, oi)`` -> the strike minimising the intrinsic value paid at expiry, and the curve.

    Pain(K) = sum over calls of oi * max(0, K - strike) + sum over puts of oi * max(0, strike - K), over the
    listed strikes; ties go to the lowest strike.
    """

    strikes = sorted({strike for strike, _, _ in positions})
    curve = []
    for k in strikes:
        pain = Decimal(0)
        for strike, side, oi in positions:
            if side == "call" and k > strike:
                pain += oi * (k - strike)
            elif side == "put" and strike > k:
                pain += oi * (strike - k)
        curve.append((k, pain))
    if not curve:
        return None, curve
    best = min(curve, key=lambda item: (item[1], item[0]))
    return best[0], curve


def _option_max_pain(reader, inputs: _Inputs, *, start: int, end: int, params: Mapping[str, Any]):
    _check_option_params(params)
    if type(params["exclude_delayed"]) is not bool:
        raise _refuse("exclude_delayed must be a boolean")
    points, reasons = [], set()
    for instant, chosen in _snapshots_at(reader, inputs, start=start, end=end, params=params):
        used = {s: e for s, e in chosen.items()
                if not (params["exclude_delayed"] and e["oi_delay_status"] == "delayed")}
        missing = [s for s in inputs.sources if s not in chosen]
        incomplete = sorted(s for s, e in used.items() if e["status"] != "complete")
        if missing:
            reasons.add("a requested venue has no snapshot within max_age")
        if incomplete:
            reasons.add("a venue snapshot is incomplete")
        expiries = []
        for expiry in _expiries(used, instant, params["expiry"]):
            positions, by_source = [], {}
            for source, entry in used.items():
                calls = puts = Decimal(0)
                unconverted = 0
                for row in entry["rows"]:
                    if row["expiry"] != expiry:
                        continue
                    oi = oi_btc(row)
                    if oi is None:
                        unconverted += row["open_interest"] is not None
                        continue
                    positions.append((Decimal(row["strike"]), row["option_type"], oi))
                    if row["option_type"] == "call":
                        calls += oi
                    else:
                        puts += oi
                by_source[source] = _snapshot_input(entry) | {"call_oi_btc": _text(calls), "put_oi_btc": _text(puts),
                                                              "unconverted_rows": unconverted}
            strike, curve = max_pain(positions) if any(oi > 0 for _, _, oi in positions) else (None, [])
            calls = sum((Decimal(v["call_oi_btc"]) for v in by_source.values()), Decimal(0))
            puts = sum((Decimal(v["put_oi_btc"]) for v in by_source.values()), Decimal(0))
            listing = sorted(s for s in by_source if Decimal(by_source[s]["call_oi_btc"]) + Decimal(by_source[s]["put_oi_btc"]) > 0)
            expiries.append({
                "expiry": expiry, "max_pain_strike": None if strike is None else _text(strike),
                "call_oi_btc": _text(calls), "put_oi_btc": _text(puts),
                "put_call_oi_ratio": None if calls == 0 else _round(float(puts / calls)),
                "sources_with_oi": listing, "by_source": by_source,
                "pain_curve": [[_text(k), _text(p)] for k, p in curve] if params["expiry"] is not None else None,
            })
        delays = {e["oi_delay_ms"] for e in used.values()}
        points.append({"at": instant, "sources_used": sorted(used), "sources_missing": missing,
                       "sources_excluded_delayed": sorted(set(chosen) - set(used)),
                       "oi_times_differ": len(delays) > 1, "expiries": expiries,
                       "status": _status(missing + incomplete)})
    return {"points": points, "reasons": sorted(reasons),
            "notes": ["OI in BTC: Deribit and Binance contracts are 1 BTC, OKX uses oiCcy (BTC), Bybit states BTC",
                      "pain is the intrinsic value paid at expiry, in the strike currency (USD and USDT alike)",
                      "Deribit's public OI lags 8 hours (section 5.4): oi_times_differ says when venues of "
                      "different delay are summed; exclude_delayed leaves them out",
                      "expired instruments (before the instant's UTC date) are not used"]}


def _interpolate(points: Sequence[tuple[float, float]], x: float) -> float | None:
    """Linear interpolation in strike between the bracketing listed strikes; ``None`` outside them."""

    ordered = sorted(points)
    for (x0, y0), (x1, y1) in zip(ordered, ordered[1:]):
        if x0 <= x <= x1:
            return y0 if x1 == x0 else y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    if len(ordered) == 1 and ordered[0][0] == x:
        return ordered[0][1]
    return None


def _iv_fraction(row: Mapping[str, Any]) -> float | None:
    value = _decimal(row.get("mark_iv"))
    if value is None or value <= 0:
        return None
    if row["mark_iv_unit"] == "percent":
        return float(value) / 100
    return float(value) if row["mark_iv_unit"] == "fraction" else None


def _option_skew(reader, inputs: _Inputs, *, start: int, end: int, params: Mapping[str, Any]):
    _check_option_params(params)
    moneyness = params["moneyness"]
    if type(moneyness) not in (int, float) or not 0 < moneyness < 0.5:
        raise _refuse("moneyness must be a number in (0, 0.5)")
    points, reasons = [], set()
    for instant, chosen in _snapshots_at(reader, inputs, start=start, end=end, params=params):
        missing = [s for s in inputs.sources if s not in chosen]
        if missing:
            reasons.add("a requested venue has no snapshot within max_age")
        entries = []
        for expiry in _expiries(chosen, instant, params["expiry"]):
            for source, entry in sorted(chosen.items()):
                rows = [r for r in entry["rows"] if r["expiry"] == expiry]
                if not rows:
                    continue
                refs = sorted(float(r["underlying_price"]) for r in rows if _decimal(r["underlying_price"]))
                reference = refs[len(refs) // 2] if refs else None
                calls = [(float(r["strike"]), iv) for r in rows if r["option_type"] == "call"
                         and (iv := _iv_fraction(r)) is not None]
                puts = [(float(r["strike"]), iv) for r in rows if r["option_type"] == "put"
                        and (iv := _iv_fraction(r)) is not None]
                result = {"expiry": expiry, "source": source, **_snapshot_input(entry),
                          "reference_price": None if reference is None else _round(reference),
                          "reference_kind": rows[0]["underlying_kind"], "put_iv": None, "call_iv": None,
                          "atm_iv": None, "skew": None, "missing": []}
                if reference is None:
                    result["missing"].append("reference_price")
                else:
                    put_iv = _interpolate(puts, reference * (1 - moneyness))
                    call_iv = _interpolate(calls, reference * (1 + moneyness))
                    atm = [v for v in (_interpolate(puts, reference), _interpolate(calls, reference)) if v is not None]
                    result.update(put_iv=_round(put_iv), call_iv=_round(call_iv),
                                  atm_iv=_round(sum(atm) / len(atm)) if atm else None,
                                  skew=_round(put_iv - call_iv) if put_iv is not None and call_iv is not None else None)
                    result["missing"] = [k for k in ("put_iv", "call_iv") if result[k] is None]
                entries.append(result)
        if any(e["missing"] for e in entries):
            reasons.add("a strike lies outside the listed strikes: no extrapolation")
        points.append({"at": instant, "sources_used": sorted(chosen), "sources_missing": missing,
                       "skews": entries, "status": _status(missing)})
    return {"points": points, "reasons": sorted(reasons),
            "notes": ["IV as a fraction; Deribit's percent IV is divided by 100",
                      "reference price per venue and expiry: the median of the price the venue states with the "
                      "rows (Deribit and Bybit underlying, OKX forward, Binance index); reference_kind names it",
                      "put_iv at reference*(1-moneyness), call_iv at reference*(1+moneyness), skew = put_iv - call_iv",
                      "venues are not averaged: each venue's skew is reported alone"]}


# ---------------------------------------------------------------------------------------------- realized vol

MINUTE_MS = 60_000
MINUTES_PER_YEAR = 525_600


def realized_vol(closes: Sequence[Decimal]) -> float:
    """Annualized realized volatility of consecutive 1-minute closes: sqrt(sum r^2 * minutes_per_year / n)."""

    returns = [math.log(float(b) / float(a)) for a, b in zip(closes, closes[1:])]
    return math.sqrt(sum(r * r for r in returns) * MINUTES_PER_YEAR / len(returns))


def _realized_vol_1m(reader, inputs: _Inputs, *, start: int, end: int, params: Mapping[str, Any]):
    window, step = params["window_minutes"], params["step_minutes"]
    if type(window) is not int or not 2 <= window <= 1440:
        raise _refuse("window_minutes must be an integer in 2..1440")
    if type(step) is not int or not 1 <= step <= 1440:
        raise _refuse("step_minutes must be an integer in 1..1440")
    if len(inputs.sources) != 1:
        raise _refuse("realized-vol-1m reads one source")
    first = start - start % MINUTE_MS
    rows = inputs.read(reader, axis="source_ts", start=first - window * MINUTE_MS, end=end)
    closes: dict[int, tuple[int, Decimal]] = {}
    for row in rows:
        if not row["closed_at_response"]:
            continue
        close = _decimal(row["close"])
        if close is None or close <= 0:
            continue
        if row["source_ts"] not in closes or row["received_at"] >= closes[row["source_ts"]][0]:
            closes[row["source_ts"]] = (row["received_at"], close)
    if (end - first) // (step * MINUTE_MS) > MAX_POINTS * 25:
        raise _refuse("too many points: raise step_minutes or narrow the window")
    points = []
    for t in range(first, end, step * MINUTE_MS):
        if t < start:
            continue
        needed = [t - k * MINUTE_MS for k in range(window, -1, -1)]
        missing = [m for m in needed if m not in closes]
        value = None if missing else _round(realized_vol([closes[m][1] for m in needed]))
        points.append({"candle_open": t, "realized_vol": value, "returns": window,
                       "missing_minutes": len(missing), "status": _status(missing)})
    reasons = ["a window lacks a closed candle: its point is null"] if any(p["missing_minutes"] for p in points) else []
    return {"points": points, "reasons": reasons,
            "notes": ["the point at candle_open t uses the closes of t - window .. t (window returns)",
                      "annualized over 525600 minutes (the venue trades 24/7); returns are not demeaned",
                      "only candles the venue's response showed closed are used; the latest observation wins"]}


VIEWS: dict[str, View] = {
    "perp-oi-aggregate": View("perp-oi-aggregate", "perp-oi-aggregate-v1", "perp-oi", {}, 31 * DAY_MS,
                              _perp_oi_aggregate),
    "depth-bands": View("depth-bands", "depth-bands-v1", "depth-sample",
                        {"bands_pct": [0.025, 0.05, 0.1], "pair_tolerance_ms": 2_000}, 6 * HOUR_MS, _depth_bands),
    "option-max-pain": View("option-max-pain", "option-max-pain-v1", "option-chain",
                            {"expiry": None, "step_ms": None, "max_age_ms": 600_000, "exclude_delayed": False},
                            6 * HOUR_MS, _option_max_pain),
    "option-skew": View("option-skew", "option-skew-v1", "option-chain",
                        {"expiry": None, "step_ms": None, "max_age_ms": 600_000, "moneyness": 0.1},
                        6 * HOUR_MS, _option_skew),
    "realized-vol-1m": View("realized-vol-1m", "realized-vol-1m-v1", "kline-1m",
                            {"window_minutes": 60, "step_minutes": 1}, 31 * DAY_MS, _realized_vol_1m),
}


def derive(reader: ObservationReader, *, view: str, sources: Sequence[str] | None, start: int, end: int,
           as_of: int | None = None, include_unsealed: bool = False,
           params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Compute one derived view over ``[start, end)`` at one ``as_of``."""

    if view not in VIEWS:
        raise ObservationReadError("unknown_view", "the view is not an ADR-0076 derived view")
    spec = VIEWS[view]
    if type(start) is not int or type(end) is not int or start >= end:
        raise ObservationReadError("invalid_window", "the window must be [start, end) with start < end, in ms")
    if end - start > spec.max_window_ms:
        raise ObservationReadError("window_too_large", f"{view} reads at most {spec.max_window_ms} ms")
    if type(include_unsealed) is not bool:
        raise ObservationReadError("invalid_request", "include_unsealed must be a boolean")
    if params is None:
        params = {}
    if not isinstance(params, Mapping) or set(params) - set(spec.defaults):
        raise _refuse("params must be an object with keys among " + ", ".join(sorted(spec.defaults)))
    resolved = dict(spec.defaults) | dict(params)
    # the reader resolves and checks as_of and the sources once; every later page uses the same as_of
    probe = reader.query(family=spec.family, sources=sources, axis="received_at", start=start, end=start + 1,
                         as_of=as_of, limit=1, include_unsealed=include_unsealed)
    inputs = _Inputs(spec.family, probe["sources"], probe["as_of"], probe["availability"])
    computed = spec.compute(reader, inputs, start=start, end=end, params=resolved)
    reasons = list(computed["reasons"])
    # On the received axis a collection gap is missing data; on the venue's time axis (buckets, candles,
    # possibly backfilled) completeness is judged by the values present, and the gaps are only listed.
    if any(gap["read_axis"] == "received_at" for gap in inputs.gaps):
        reasons.append("the window contains collection gaps")
    return {
        "derived_schema": DERIVED_SCHEMA, "view": view, "view_version": spec.version,
        "start": start, "end": end, "as_of": inputs.as_of, "availability": inputs.availability,
        "params": resolved, "inputs": inputs.summary(), "status": _status(reasons), "partial_reasons": reasons,
        "notes": computed["notes"], "points": computed["points"],
    }


__all__ = [
    "CONTRACT_BTC",
    "DERIVED_SCHEMA",
    "VIEWS",
    "View",
    "derive",
    "max_pain",
    "oi_btc",
    "realized_vol",
]
