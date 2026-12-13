#!/usr/bin/env python3
"""Q07 ``obs-read-v1``: the read-only seam, the family codec and the WSS/mTLS path (ADR-0076 section 6)."""

from __future__ import annotations

import asyncio
import gzip
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "clients" / "observations"))
sys.path.insert(0, str(ROOT / "tests"))

import obs_read_client as client_module  # noqa: E402
from obs_read_client import ObsReadClient, RemoteConsumerApiError, RemoteSecurityFailure  # noqa: E402
from quant_platform.application import api_transport_server as transport  # noqa: E402
from quant_platform.application.framed_result_transport import FramedResultTransferStore  # noqa: E402
from quant_platform.application.market_data import ConsumerApiError  # noqa: E402
from quant_platform.application.observation_read_transport import (  # noqa: E402
    OBS_READ_FAMILY, OBS_READ_REQUEST_VERSION, OBS_READ_SCOPE, decode_obs_read_request, execute_obs_read,
    obs_read_family_handlers,
)
from quant_platform.observations import SourceStore, liquidation  # noqa: E402
from quant_platform.observations.reader import FAMILY_READERS, ObservationReadError, ObservationReader  # noqa: E402
from test_api_transport_families_v1 import _FamilyMtlsFixture  # noqa: E402

FRAMES = [json.loads(line) for line in
          (ROOT / "tests/fixtures/observations/liquidation_frames_v1.jsonl").read_text(encoding="utf-8").splitlines()]
T0 = 1_797_040_800_000  # an hour boundary
HOUR = 3_600_000
CLOCK = {"synchronized": True}
H0, H1, H2 = (f"dt=2026-12-12/{hour:02d}" for hour in (2, 3, 4))  # T0 is 02:00 UTC


def frame(source: str, index: int) -> dict:
    text = [f["frame"] for f in FRAMES if f["source"] == source][index]
    return liquidation.classify(liquidation.PROFILES[source], text)[1]


class Clock:
    def __init__(self, now: int):
        self.now = now

    def __call__(self) -> int:
        return self.now


class Tier:
    """A small observational root written through the Q01 store, with a shared clock."""

    def __init__(self, root: Path):
        self.root, self.clock, self.stores = root, Clock(T0), {}

    def store(self, source: str) -> SourceStore:
        if source not in self.stores:
            store = SourceStore(self.root, "liquidation", source, collector_commit="c0ffee",
                                profile_version=liquidation.PROFILES[source].profile_version, clock_ms=self.clock)
            store.open()
            self.stores[source] = store
        return self.stores[source]

    def at(self, ms: int) -> "Tier":
        self.clock.now = ms
        for store in self.stores.values():
            store.seal_due()
        return self

    def start(self, source: str, ms: int) -> None:
        self.at(ms).store(source).start_session(CLOCK)

    def append(self, source: str, ms: int, payload: dict) -> None:
        self.at(ms).store(source).append(payload)

    def end(self, source: str, ms: int, reason: str = "disconnect") -> None:
        self.at(ms).store(source).end_session(reason)

    def close(self) -> None:
        for store in self.stores.values():
            store.close()


def build(tier: Tier) -> None:
    """bybit-linear: session 1 [T0+1s, T0+30s], gap, session 2 from T0+60s; hour 0 sealed at T0+1h+5s.

    okx-swap: one session; a BTC line in hour 0 and, in hour 1 (still open), a line whose venue time
    is in hour 0 (OKX states event times well before the push).
    """

    tier.start("bybit-linear", T0 + 1_000)
    tier.append("bybit-linear", T0 + 10_000, frame("bybit-linear", 0))  # subscription ack: no row
    tier.append("bybit-linear", T0 + 20_000, frame("bybit-linear", 1))  # two rows
    tier.end("bybit-linear", T0 + 30_000)
    tier.start("bybit-linear", T0 + 60_000)
    tier.append("bybit-linear", T0 + 70_000, frame("bybit-linear", 1))
    tier.start("okx-swap", T0 + 2_000)
    tier.append("okx-swap", T0 + 80_000, frame("okx-swap", 1))  # BTC-USDT-SWAP, ts 1797040860304
    tier.at(T0 + HOUR + 5_000)  # seals hour 0 of both sources
    tier.append("bybit-linear", T0 + HOUR + 10_000, frame("bybit-linear", 1))
    tier.append("okx-swap", T0 + HOUR + 20_000, frame("okx-swap", 3))  # BTC-USD-SWAP x2, ts in hour 0


def ids(rows):
    return [(r["source"], r["raw_file"], r["raw_line"], r["source_ts"]) for r in rows]


class ReaderTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "observational"
        self.tier = Tier(self.root)
        build(self.tier)
        self.tier.at(T0 + HOUR + 30_000)
        self.reader = ObservationReader(self.root, clock_ms=self.tier.clock)

    def tearDown(self):
        self.tier.close()
        self._tmp.cleanup()

    def everything(self, **overrides):
        request = dict(family="liquidation", sources=None, axis="received_at", start=T0, end=T0 + 2 * HOUR,
                       include_unsealed=True, limit=100)
        request.update(overrides)
        return self.reader.query(**request)


class QueryTests(ReaderTestCase):
    def test_the_sealed_path_returns_sealed_hours_only_with_their_seal_time(self):
        result = self.everything(include_unsealed=False)
        self.assertEqual("sealed", result["availability"])
        self.assertEqual(5, len(result["rows"]))  # bybit 2+2, okx 1
        self.assertTrue(all(r["sealed"] and r["available_at"] == T0 + HOUR + 5_000 for r in result["rows"]))
        self.assertEqual({H0}, {r["raw_file"] for r in result["rows"]})
        self.assertTrue(result["complete"])

    def test_the_received_path_adds_the_open_hour_as_unsealed_with_its_receive_time(self):
        result = self.everything()
        open_rows = [r for r in result["rows"] if not r["sealed"]]
        self.assertEqual([("bybit-linear", T0 + HOUR + 10_000)] * 2 + [("okx-swap", T0 + HOUR + 20_000)] * 2,
                         [(r["source"], r["available_at"]) for r in open_rows])
        self.assertEqual([r["received_at"] for r in result["rows"]], sorted(r["received_at"] for r in result["rows"]))

    def test_gaps_and_sessions_cover_the_window_explicitly(self):
        result = self.everything(sources=["bybit-linear"], end=T0 + HOUR)
        self.assertEqual([
            {"source": "bybit-linear", "axis": "received_at", "start": T0, "end": T0 + 1_000},
            {"source": "bybit-linear", "axis": "received_at", "start": T0 + 30_000, "end": T0 + 60_000},
        ], result["gaps"])
        self.assertEqual([("disconnect", T0 + 30_000), (None, None)],
                         [(s["end_reason"], s["ended_rx"]) for s in result["sessions"]])
        self.assertEqual([], result["failed_samples"])

    def test_as_of_excludes_what_was_not_available_and_the_cursor_does_not_pass_it(self):
        before_seal = self.everything(include_unsealed=False, as_of=T0 + HOUR)
        self.assertEqual([], before_seal["rows"])
        self.assertEqual(dict.fromkeys(liquidation.PROFILES), before_seal["cursor"]["positions"])
        later = self.everything(include_unsealed=False, after=before_seal["cursor"])
        self.assertEqual(5, len(later["rows"]))
        at_rx = self.everything(as_of=T0 + 20_000)  # received path: available from its receive time
        self.assertEqual([T0 + 20_000] * 2, [r["available_at"] for r in at_rx["rows"]])

    def test_pages_join_to_the_whole_result_without_duplicates(self):
        whole = self.everything()["rows"]
        pages, cursor, complete = [], None, False
        while not complete:
            page = self.everything(limit=1, after=cursor)
            pages.extend(page["rows"])
            cursor, complete = page["cursor"], page["complete"]
        self.assertEqual(ids(whole), ids(pages))

    def test_a_source_ts_window_finds_late_pushed_events_within_the_stated_bound(self):
        result = self.everything(axis="source_ts", start=1797040870000, end=1797040871000)
        self.assertEqual([("okx-swap", H1, 1, 1797040870000),
                          ("okx-swap", H1, 1, 1797040870100)], ids(result["rows"]))
        self.assertEqual(1797040871000 + 3_600_000, result["scan"]["received_to"])

    def test_a_query_stops_at_its_window_end_so_follow_continues_from_there(self):
        first_hour = self.everything(end=T0 + HOUR)
        self.assertEqual({H0}, {r["raw_file"] for r in first_hour["rows"]})
        rest = self.reader.follow(cursor=first_hour["cursor"])
        self.assertEqual({H1}, {r["raw_file"] for r in rest["rows"]})

    def test_no_server_path_reaches_a_result(self):
        text = json.dumps([self.everything(), self.reader.sources()])
        self.assertNotIn(str(self.root), text)
        self.assertNotIn(str(self.root).replace("\\", "\\\\"), text)
        self.assertNotIn(".jsonl", text)

    def test_invalid_requests_are_refused_with_a_stable_reason(self):
        cases = (
            (dict(axis="exchange_ts"), "invalid_axis"), (dict(start=T0, end=T0), "invalid_window"),
            (dict(limit=0), "invalid_limit"), (dict(limit=10_001), "invalid_limit"),
            (dict(sources=["bybit-spot"]), "unknown_source"),
            (dict(family="trades"), "unknown_family"), (dict(after={"cursor_version": "x"}), "invalid_cursor"),
            (dict(as_of="now"), "invalid_as_of"), (dict(sources=["okx-swap", "okx-swap"]), "invalid_sources"),
        )
        for overrides, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(ObservationReadError) as raised:
                    self.everything(**overrides)
                self.assertEqual(reason, raised.exception.reason)
        cursor = self.everything(sources=["okx-swap"])["cursor"]
        with self.assertRaises(ObservationReadError) as raised:
            self.everything(after=cursor)  # a cursor of another query (other sources)
        self.assertEqual("invalid_cursor", raised.exception.reason)
        # every ADR-0076 family is served since Q04: a reader composed with fewer refuses the others
        narrow = ObservationReader(self.root, clock_ms=self.tier.clock,
                                   families={"liquidation": FAMILY_READERS["liquidation"]})
        with self.assertRaises(ObservationReadError) as raised:
            narrow.query(family="option-chain", sources=None, axis="received_at", start=T0, end=T0 + HOUR)
        self.assertEqual("family_not_served", raised.exception.reason)


class FollowTests(ReaderTestCase):
    def test_follow_returns_only_what_came_after_and_sealing_creates_no_duplicate(self):
        cursor = self.everything()["cursor"]
        self.assertEqual([], self.reader.follow(cursor=cursor)["rows"])
        self.tier.append("bybit-linear", T0 + HOUR + 40_000, frame("bybit-linear", 1))
        self.reader._clock_ms = lambda: T0 + HOUR + 40_000
        step = self.reader.follow(cursor=cursor)
        self.assertEqual([(T0 + HOUR + 40_000, False)] * 2, [(r["received_at"], r["sealed"]) for r in step["rows"]])
        cursor = step["cursor"]
        self.tier.at(T0 + 2 * HOUR + 1_000)  # the open hour is sealed now
        self.reader._clock_ms = lambda: T0 + 2 * HOUR + 1_000
        self.assertEqual([], self.reader.follow(cursor=cursor)["rows"])
        self.tier.append("bybit-linear", T0 + 2 * HOUR + 5_000, frame("bybit-linear", 1))
        self.reader._clock_ms = lambda: T0 + 2 * HOUR + 6_000
        self.assertEqual([H2] * 2, [r["raw_file"] for r in self.reader.follow(cursor=cursor)["rows"]])

    def test_a_cursor_whose_line_changed_is_refused_not_continued(self):
        cursor = self.everything(sources=["bybit-linear"])["cursor"]
        self.tier.close()
        plain = next((self.root / "liquidation" / "bybit-linear" / "raw").rglob("03.jsonl.gz"))
        lines = gzip.decompress(plain.read_bytes()).splitlines()
        # Stand-in for an unclean stop that lost the unsynced tail: the hour is shorter now.
        manifest_path = plain.with_name("03.manifest.json")
        for path in (plain, manifest_path):
            path.unlink()
        (plain.parent / "03.jsonl").write_bytes(b"\n".join(lines[:-1]) + b"\n" if lines[:-1] else b"")
        with self.assertRaises(ObservationReadError) as raised:
            self.reader.follow(cursor=cursor)
        self.assertEqual("cursor_stale", raised.exception.reason)

    def test_a_tampered_sealed_hour_is_an_integrity_failure(self):
        gz = next((self.root / "liquidation" / "okx-swap" / "raw").rglob("02.jsonl.gz"))
        data = gz.read_bytes()
        gz.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        with self.assertRaises(ObservationReadError) as raised:
            self.everything()
        self.assertEqual("integrity_failure", raised.exception.reason)

    def test_follow_needs_a_cursor_of_the_received_path(self):
        cursor = self.everything(include_unsealed=False)["cursor"]
        with self.assertRaises(ObservationReadError) as raised:
            self.reader.follow(cursor=cursor)
        self.assertEqual("invalid_cursor", raised.exception.reason)

    def test_sources_reports_versions_receive_span_and_the_last_session(self):
        listing = {(s["family"], s["source"]): s for s in self.reader.sources()["sources"]}
        bybit = listing[("liquidation", "bybit-linear")]
        self.assertEqual(("bybit-linear-liquidation-v1", "liquidation-decoder-v1", 1),
                         (bybit["profile_version"], bybit["decoder_version"], bybit["sealed_hours"]))
        self.assertEqual((T0 + 10_000, T0 + HOUR + 10_000), (bybit["first_received_at"], bybit["last_received_at"]))
        self.assertIsNone(bybit["last_session"]["end_reason"])
        self.assertIsNone(listing[("liquidation", "binance-usdm")]["first_received_at"])


class CodecTests(ReaderTestCase):
    def test_request_shapes_are_closed_and_reader_refusals_are_consumer_errors(self):
        for operation, body in (("sources", {"x": 1}), ("query", {}), ("follow", {"cursor": {}})):
            with self.assertRaises(ConsumerApiError):
                decode_obs_read_request(operation, body)
        with self.assertRaises(ConsumerApiError) as raised:
            execute_obs_read(self.reader, ("follow", {"cursor": {}, "limit": None, "as_of": None}))
        self.assertEqual("invalid_request", raised.exception.code.value)

    def test_a_large_result_is_retained_as_one_j14_transfer_owned_by_the_scope(self):
        store = FramedResultTransferStore()
        request = ("query", {"family": "liquidation", "sources": None, "axis": "received_at", "start": T0,
                             "end": T0 + 2 * HOUR, "as_of": None, "limit": None, "include_unsealed": True,
                             "after": None})
        inline = execute_obs_read(self.reader, request, transfers=store)
        self.assertEqual("inline", inline["delivery"])
        framed = execute_obs_read(self.reader, request, transfers=store, inline_bytes=100)
        self.assertEqual("framed", framed["delivery"])
        self.assertEqual((OBS_READ_SCOPE,), store.retained_owner(framed["transfer"]["transfer_id"]))
        self.assertEqual(len(inline["data"]["rows"]), framed["summary"]["row_count"])
        with self.assertRaises(ConsumerApiError) as raised:
            execute_obs_read(self.reader, request, transfers=None, inline_bytes=100)
        self.assertEqual("result_too_large", raised.exception.code.value)


class ObsReadWssTests(_FamilyMtlsFixture):
    """The reference client against the real server composition over loopback WSS/mTLS."""

    def setUp(self):
        self._data = tempfile.TemporaryDirectory()
        self.root = Path(self._data.name) / "observational"
        self.tier = Tier(self.root)
        build(self.tier)
        self.tier.at(T0 + HOUR + 30_000)
        self.reader = ObservationReader(self.root, clock_ms=self.tier.clock)

    def tearDown(self):
        self.tier.close()
        self._data.cleanup()

    def client_context(self):
        return self._client_ssl()  # TLS 1.3, server verified (IP SAN), client certificate presented

    async def serve(self, scopes, session, *, inline_bytes=1024 * 1024):
        transfers = FramedResultTransferStore()
        handlers = obs_read_family_handlers(self.reader, transfers=transfers, inline_bytes=inline_bytes)
        stop, ready, captured = asyncio.Event(), asyncio.Event(), {}
        real_serve = transport.websockets.serve

        class Listener:
            def __init__(self, handler, host, kwargs):
                self.context = real_serve(handler, host, 0, **kwargs)

            async def __aenter__(self):
                server = await self.context.__aenter__()
                captured["port"] = server.sockets[0].getsockname()[1]
                ready.set()
                return server

            async def __aexit__(self, *args):
                return await self.context.__aexit__(*args)

        configuration = self._security(scopes)
        with patch.object(transport.websockets, "serve", lambda handler, host, _port, **kw: Listener(handler, host, kw)):
            task = asyncio.create_task(transport.run_api_transport_server(
                transport.ApiTransportServerConfig(remote_security=configuration),
                stop_event=stop, execute=MagicMock(), family_handlers=handlers,
                framed_transfers=transfers, framed_resume_scopes=frozenset({OBS_READ_SCOPE}),
            ))
            try:
                await asyncio.wait_for(ready.wait(), 10)
                await session(f"wss://127.0.0.1:{captured['port']}")
            finally:
                stop.set()
                await task
        return configuration

    async def test_query_then_reconnect_and_follow_with_the_cursor_without_duplicates(self):
        seen = []

        async def session(url):
            async with ObsReadClient(url, self.client_context()) as client:
                listing = await client.sources()
                self.assertEqual(14, len(listing["sources"]))  # liquidation 5, perp-oi 2, depth-sample 2, kline-1m 1, option-chain 4
                page = await client.query(family="liquidation", axis="received_at", start=T0, end=T0 + 2 * HOUR,
                                          include_unsealed=True, limit=1)
                seen.extend(page["rows"])
                cursor = page["cursor"]
            self.tier.append("okx-swap", T0 + HOUR + 50_000, frame("okx-swap", 1))
            self.reader._clock_ms = lambda: T0 + HOUR + 60_000
            async with ObsReadClient(url, self.client_context()) as client:  # a new connection
                while True:
                    step = await client.follow(cursor, limit=1)
                    seen.extend(step["rows"])
                    cursor = step["cursor"]
                    if step["complete"]:
                        break

        configuration = await self.serve(frozenset({OBS_READ_SCOPE}), session)
        keys = [(r["source"], r["raw_file"], r["raw_line"], r["source_ts"]) for r in seen]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(10, len(keys))  # 9 at the query + 1 appended between the connections
        self.assertTrue(all(e.requested_scope == OBS_READ_SCOPE and e.decision == "allow"
                            for e in configuration.evidence_log.events))

    async def test_a_large_result_travels_as_verified_j14_frames(self):
        results = {}

        async def session(url):
            async with ObsReadClient(url, self.client_context()) as client:
                results["framed"] = await client.query(family="liquidation", axis="received_at", start=T0,
                                                       end=T0 + 2 * HOUR, include_unsealed=True)

        await self.serve(frozenset({OBS_READ_SCOPE}), session, inline_bytes=200)
        expected = self.reader.query(family="liquidation", sources=None, axis="received_at", start=T0,
                                     end=T0 + 2 * HOUR, include_unsealed=True)
        self.assertEqual(expected["rows"], results["framed"]["rows"])

    async def test_a_principal_without_the_scope_is_denied_before_decoding(self):
        outcome = {}

        async def session(url):
            async with ObsReadClient(url, self.client_context()) as client:
                try:
                    await client.sources()
                except RemoteSecurityFailure:
                    outcome["denied"] = True

        configuration = await self.serve(frozenset({"j02.strategy.compose"}), session)
        self.assertTrue(outcome.get("denied"))
        self.assertEqual(("deny", OBS_READ_SCOPE),
                         (configuration.evidence_log.events[-1].decision, configuration.evidence_log.events[-1].requested_scope))

    async def test_the_observations_scope_reaches_no_other_family(self):
        closed = {}

        async def session(url):
            import websockets

            async with websockets.connect(url, ssl=self.client_context()) as socket:
                await socket.send(json.dumps({"message_family": "j02-strategy-v1", "schema_version":
                                              "j02-strategy-v1-request-v1", "operation": "compose",
                                              "request_id": "r", "request": {}}))
                try:
                    await asyncio.wait_for(socket.recv(), 10)
                except websockets.ConnectionClosed as error:
                    closed["code"] = error.rcvd.code if error.rcvd else None

        await self.serve(frozenset({OBS_READ_SCOPE}), session)
        self.assertEqual(1008, closed.get("code"))

    async def test_a_derived_view_is_computed_by_the_server_under_the_same_scope(self):
        results = {}

        async def session(url):
            async with ObsReadClient(url, self.client_context()) as client:
                results["view"] = await client.derive(view="option-max-pain", start=T0, end=T0 + HOUR,
                                                      sources=["deribit"], include_unsealed=True)
                try:
                    await client.derive(view="nope", start=T0, end=T0 + HOUR)
                except RemoteConsumerApiError as error:
                    results["refused"] = error.reason

        await self.serve(frozenset({OBS_READ_SCOPE}), session)
        view = results["view"]
        self.assertEqual(("obs-read-v1-result", "derive", "option-max-pain-v1", "partial"),
                         (view["schema"], view["operation"], view["view_version"], view["status"]))
        self.assertEqual(["deribit"], view["points"][0]["sources_missing"])  # nothing collected: never zeros
        self.assertEqual("unknown_view", results["refused"])

    async def test_a_reader_refusal_reaches_the_client_as_a_typed_error(self):
        errors = []

        async def session(url):
            async with ObsReadClient(url, self.client_context()) as client:
                try:
                    await client.query(family="liquidation", axis="received_at", start=T0, end=T0)
                except RemoteConsumerApiError as error:
                    errors.append(error)

        await self.serve(frozenset({OBS_READ_SCOPE}), session)
        self.assertEqual([("invalid_request", "invalid_window")], [(e.code, e.reason) for e in errors])


class MutationChecks(ReaderTestCase):
    def test_without_the_cursor_line_check_a_changed_line_would_be_continued_silently(self):
        cursor = self.everything(sources=["bybit-linear"])["cursor"]
        self.tier.close()
        sealed = next((self.root / "liquidation" / "bybit-linear" / "raw").rglob("03.jsonl.gz"))
        sealed.unlink()
        sealed.with_name("03.manifest.json").unlink()
        sealed.with_name("03.jsonl").write_bytes(b"")
        with patch.object(ObservationReader, "_position", lambda self, family, source, value: value):
            self.reader.follow(cursor=cursor)  # no refusal: the check is what detects it
        with self.assertRaises(ObservationReadError):
            self.reader.follow(cursor=cursor)

    def test_without_the_availability_stop_the_cursor_would_pass_unavailable_lines(self):
        original = ObservationReader._scan

        def no_stop(self, family, sources, positions, availability, as_of, limit, **kw):
            return original(self, family, sources, positions, availability, 10**15, limit, **kw)

        with patch.object(ObservationReader, "_scan", no_stop):
            mutated = self.everything(include_unsealed=False, as_of=T0 + HOUR)
        self.assertNotEqual(dict.fromkeys(liquidation.PROFILES), mutated["cursor"]["positions"])
        self.assertEqual(dict.fromkeys(liquidation.PROFILES),
                         self.everything(include_unsealed=False, as_of=T0 + HOUR)["cursor"]["positions"])


class ClientBoundaryTests(unittest.TestCase):
    def test_the_reference_client_names_the_family_it_speaks(self):
        self.assertEqual((OBS_READ_FAMILY, OBS_READ_REQUEST_VERSION),
                         (client_module.FAMILY, client_module.REQUEST_VERSION))
        source = (ROOT / "clients/observations/obs_read_client.py").read_text(encoding="utf-8")
        self.assertNotIn("quant_platform", source.replace("never imports ``quant_platform``", ""))
        with self.assertRaises(ValueError):
            ObsReadClient("ws://127.0.0.1:1", MagicMock())


if __name__ == "__main__":
    result = unittest.main(verbosity=2, exit=False)
    raise SystemExit(0 if result.result.wasSuccessful() else 1)
