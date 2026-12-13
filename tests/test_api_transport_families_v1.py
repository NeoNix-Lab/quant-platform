"""P05a dispatch proof using only a test-owned family, not a concrete seam codec."""

from __future__ import annotations

import asyncio
from decimal import Decimal
import json
from pathlib import Path
import shutil
import ssl
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import websockets

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import quant_platform.application.api_transport_server as transport  # noqa: E402
from quant_platform.application import execute_market_data_query  # noqa: E402
from test_api_transport_server_v1 import batches, request_payload  # noqa: E402
from test_application_market_data_result_v1 import covered_gateway, query  # noqa: E402
from test_omega_remote_client_acceptance_v1 import (  # noqa: E402
    _certificate_fingerprint, _generate_ec_key, _self_signed_ca, _signed_certificate,
)
from test_remote_j02_security_v1 import (  # noqa: E402
    CERTIFICATE_DER, _Socket, security,
)


FAMILY = "test-only-family-v1"
VERSION = FAMILY + "-request-v1"
RESPONSE_VERSION = FAMILY + "-response-v1"
SCOPE = "j02.strategy.compose"
SCOPES = frozenset({
    "j02.market_data.read", "j02.strategy.compose", "j02.validation.evaluate",
    "j02.training.evaluate", "j02.training.register", "j02.jobs.submit",
    "j02.jobs.read", "j02.admitted_input.read", "j02.result.submit",
    "j02.observations.read",
})


def envelope(**overrides):
    payload = {
        "message_family": FAMILY,
        "schema_version": VERSION,
        "operation": "echo",
        "request_id": "opaque-request-id",
        "request": {"price": "0.000000000123", "identity": "unaltered"},
    }
    payload.update(overrides)
    return payload


def route(scope=SCOPE):
    decoder = MagicMock(side_effect=lambda body: dict(body))
    executor = MagicMock(side_effect=lambda request: request)
    handler = transport.J02FamilyHandler(scope, RESPONSE_VERSION, decoder, executor)
    return {(FAMILY, VERSION, "echo"): handler}, decoder, executor


class Socket(_Socket):
    def __init__(self, messages, *, on_message=None):
        super().__init__(CERTIFICATE_DER)
        self.messages = iter(messages)
        self.responses = []
        self.wire_responses = []
        self.on_message = on_message

    async def __anext__(self):
        try:
            message = next(self.messages)
        except StopIteration:
            raise StopAsyncIteration from None
        if self.on_message is not None:
            self.on_message()
        return message

    async def send(self, message):
        self.wire_responses.append(message)
        self.responses.append(json.loads(message))


class FamilyAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    async def exchange(self, scopes, payload, handlers=None, *, on_message=None):
        configuration = security(principal=transport.RemoteJ02Principal("family-peer", scopes))
        socket = Socket([json.dumps(payload)], on_message=on_message)
        legacy = MagicMock()
        await transport.handle_api_transport_connection(
            socket, execute=legacy, remote_security=configuration, family_handlers=handlers,
        )
        return socket, configuration, legacy

    async def test_registered_scopes_never_imply_another_scope_before_body_decode(self):
        self.assertEqual(SCOPES, transport.J02_REMOTE_SCOPES)
        for granted in SCOPES:
            for required in SCOPES:
                if required == granted:
                    continue
                with self.subTest(granted=granted, required=required):
                    handlers, decoder, executor = route(required)
                    # Even an invalid semantic body must be denied before decoding.
                    socket, configuration, legacy = await self.exchange(
                        frozenset({granted}), envelope(request=["not a request"]), handlers,
                    )
                    self.assertEqual([(1008, "policy denied")], socket.close_calls)
                    self.assertEqual([], socket.responses)
                    decoder.assert_not_called()
                    executor.assert_not_called()
                    legacy.assert_not_called()
                    evidence = configuration.evidence_log.events[-1]
                    self.assertEqual(required, evidence.requested_scope)
                    self.assertEqual("deny", evidence.decision)

    async def test_family_only_principal_can_route_without_market_data_scope(self):
        handlers, decoder, executor = route()
        socket, configuration, legacy = await self.exchange(frozenset({SCOPE}), envelope(), handlers)
        self.assertEqual([], socket.close_calls)
        self.assertEqual([{
            "message_family": FAMILY, "schema_version": RESPONSE_VERSION,
            "request_id": "opaque-request-id", "status": "ok", "result": envelope()["request"],
        }], socket.responses)
        decoder.assert_called_once_with(envelope()["request"])
        executor.assert_called_once_with(envelope()["request"])
        legacy.assert_not_called()
        self.assertEqual(SCOPE, configuration.evidence_log.events[-1].requested_scope)

    async def test_valid_body_decoder_is_never_called_without_family_scope(self):
        handlers, decoder, executor = route()
        socket, _, legacy = await self.exchange(
            frozenset({"j02.market_data.read"}), envelope(), handlers,
        )
        self.assertEqual([(1008, "policy denied")], socket.close_calls)
        self.assertEqual([], socket.responses)
        decoder.assert_not_called()
        executor.assert_not_called()
        legacy.assert_not_called()

    async def test_family_only_scope_cannot_decode_a_legacy_query(self):
        with patch.object(transport, "decode_transport_query") as decoder:
            socket, _, legacy = await self.exchange(frozenset({SCOPE}), request_payload())
        self.assertEqual([(1008, "policy denied")], socket.close_calls)
        decoder.assert_not_called()
        legacy.assert_not_called()

    async def test_unknown_header_never_falls_back_or_decodes_request(self):
        handlers, decoder, executor = route()
        cases = (
            {"message_family": "unknown-family"}, {"schema_version": "unknown-version"},
            {"operation": "unknown-operation"}, {"message_family": None},
            {"message_family": []}, {"schema_version": 1}, {"operation": {}},
        )
        for header in cases:
            with self.subTest(header=header), patch.object(transport, "decode_transport_query") as legacy_decode:
                socket, _, legacy = await self.exchange(
                    SCOPES, envelope(query=request_payload()["query"], **header), handlers,
                )
                self.assertEqual([], socket.close_calls)
                response = socket.responses[0]
                self.assertEqual("error", response["status"])
                self.assertEqual("invalid_request", response["error"]["code"])
                self.assertIn("unsupported", response["error"]["message"])
                self.assertNotEqual(transport.J02_RESPONSE_SCHEMA_VERSION, response["schema_version"])
                decoder.assert_not_called()
                executor.assert_not_called()
                legacy_decode.assert_not_called()
                legacy.assert_not_called()

    async def test_concrete_families_are_not_routable_by_default(self):
        for family, operation in (
            ("j02-strategy-v1", "compose"), ("j02-validation-v1", "build_folds"),
            ("j02-training-v1", "train_evaluate"), ("j02-job-v1", "submit"),
            ("j02-admitted-input-v2", "admit"), ("j02-result-import-v1", "submit"),
        ):
            with self.subTest(family=family):
                socket, _, legacy = await self.exchange(SCOPES, envelope(
                    message_family=family, schema_version=family + "-request-v1", operation=operation,
                ))
                self.assertEqual("error", socket.responses[0]["status"])
                self.assertIn("unsupported", socket.responses[0]["error"]["message"])
                legacy.assert_not_called()

    async def test_declared_family_scope_is_enforced_even_without_a_codec(self):
        cases = (
            ("j02-strategy-v1", "compose", "j02.strategy.compose"),
            ("j02-validation-v1", "evaluate_pbo", "j02.validation.evaluate"),
            ("j02-training-v1", "train_evaluate", "j02.training.evaluate"),
            ("j02-job-v1", "submit", "j02.jobs.submit"),
            ("j02-job-v1", "cancel", "j02.jobs.submit"),
            ("j02-job-v1", "status", "j02.jobs.read"),
            ("j02-job-v1", "result", "j02.jobs.read"),
            ("j02-admitted-input-v2", "deliver", "j02.admitted_input.read"),
            ("j02-result-import-v1", "submit", "j02.result.submit"),
        )
        for family, operation, required in cases:
            with self.subTest(family=family, operation=operation):
                socket, configuration, legacy = await self.exchange(
                    SCOPES - {required}, envelope(
                        message_family=family, schema_version=family + "-request-v1",
                        operation=operation,
                    ),
                )
                self.assertEqual([(1008, "policy denied")], socket.close_calls)
                self.assertEqual([], socket.responses)
                self.assertEqual(required, configuration.evidence_log.events[-1].requested_scope)
                legacy.assert_not_called()

    async def test_composition_cannot_reassign_a_declared_family_to_market_data_scope(self):
        handlers, _, _ = route("j02.market_data.read")
        route_handler = next(iter(handlers.values()))
        with self.assertRaisesRegex(ValueError, "declared header scope"):
            await self.exchange(SCOPES, envelope(), {
                ("j02-strategy-v1", "j02-strategy-v1-request-v1", "compose"): route_handler,
            })

    async def test_scope_removal_on_active_connection_denies_before_decoder(self):
        handlers, decoder, executor = route()
        configuration = security(principal=transport.RemoteJ02Principal("family-peer", frozenset({SCOPE})))
        fingerprint = transport.certificate_fingerprint(CERTIFICATE_DER)
        socket = Socket([json.dumps(envelope())], on_message=lambda: configuration.principals_by_fingerprint.__setitem__(
            fingerprint, transport.RemoteJ02Principal("family-peer", frozenset({"j02.jobs.read"})),
        ))
        await transport.handle_api_transport_connection(
            socket, execute=MagicMock(), remote_security=configuration, family_handlers=handlers,
        )
        self.assertEqual([(1008, "policy denied")], socket.close_calls)
        decoder.assert_not_called()
        executor.assert_not_called()

    async def test_authorized_error_carries_frozen_consumer_error_fields(self):
        handlers, decoder, executor = route()
        for code in transport.ConsumerErrorCode:
            with self.subTest(code=code):
                executor.side_effect = transport.ConsumerApiError(
                    code, "canonical error", context={"reason": "unchanged"}, request_identity="identity",
                )
                socket, _, _ = await self.exchange(frozenset({SCOPE}), envelope(), handlers)
                self.assertEqual({
                    "code": code.value, "message": "canonical error",
                    "context": {"reason": "unchanged"}, "request_identity": "identity",
                }, socket.responses[0]["error"])


class FamilyDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_header_parser_preserves_v1_invalid_request_for_excessive_json_nesting(self):
        socket = Socket(["[" * 2000 + "]" * 2000])
        execute = MagicMock()
        await transport.handle_api_transport_connection(socket, execute=execute)
        self.assertEqual("invalid_request", socket.responses[0]["error"]["code"])
        self.assertEqual(transport.J02_RESPONSE_SCHEMA_VERSION, socket.responses[0]["schema_version"])
        execute.assert_not_called()

    def test_direct_legacy_entrypoint_cannot_coerce_family_into_valid_query(self):
        execute = MagicMock(return_value=None)
        response = json.loads(transport.handle_api_transport_message(
            json.dumps(envelope(
                query=request_payload()["query"], schema_version=transport.J02_REQUEST_SCHEMA_VERSION,
            )), execute=execute,
        ))
        self.assertIn("unsupported", response["error"]["message"])
        execute.assert_not_called()


class FamilyFailedBodyTests(unittest.IsolatedAsyncioTestCase):
    """Raw body failures must never select a different authorization family."""

    def wire(self, *, body, header_last=False, **overrides):
        header = {
            "message_family": "j02-strategy-v1",
            "schema_version": "j02-strategy-v1-request-v1",
            "operation": "compose", "request_id": "r",
        }
        header.update(overrides)
        fields = json.dumps(header)[1:-1]
        request = '"request":' + body
        return "{" + (request + "," + fields if header_last else fields + "," + request) + "}"

    def bad_bodies(self):
        return (
            '{"value":' + "9" * 5000 + "}",
            '{"value":}',  # A JSON syntax failure as well as conversion failure.
        )

    async def exchange(self, wire, scopes):
        decoder, executor, legacy = MagicMock(), MagicMock(), MagicMock()
        handler = transport.J02FamilyHandler(
            SCOPE, "j02-strategy-v1-response-v1", decoder, executor,
        )
        configuration = security(principal=transport.RemoteJ02Principal("peer", scopes))
        configuration.evidence_log._max_events = 16
        socket = Socket([wire])
        await transport.handle_api_transport_connection(
            socket, execute=legacy, remote_security=configuration,
            family_handlers={
                ("j02-strategy-v1", "j02-strategy-v1-request-v1", "compose"): handler,
            },
        )
        decoder.assert_not_called()
        executor.assert_not_called()
        legacy.assert_not_called()
        return socket, configuration

    def test_reviewer_integer_probe_is_valid_json_below_the_wire_bound(self):
        wire = self.wire(body=self.bad_bodies()[0])
        self.assertLess(len(wire.encode()), transport.J02_MAX_WIRE_MESSAGE_BYTES)
        self.assertEqual("9" * 5000, json.loads(wire, parse_int=str)["request"]["value"])

    def exhausted_wires(self, *, header_last, family="j02-strategy-v1"):
        header = json.dumps({
            "message_family": family, "schema_version": family + "-request-v1",
            "operation": "compose", "request_id": "r",
        })[1:-1]
        # Literal sizes reproduce both reviewer probes without raising limits.
        members = '"request":{"value":' + "9" * 5000 + "}," + ",".join(
            '"p%d":0' % index for index in range(64)
        )
        tokens = '"request":{"value":' + json.dumps(["a"] * 60_000) + " x}"
        return tuple(
            "{" + (body + "," + header if header_last else header + "," + body) + "}"
            for body in (members, tokens)
        )

    async def test_exhausted_recovery_without_header_never_authorizes_legacy(self):
        for family in ("j02-strategy-v1", "unknown-family-v1"):
            for wire in self.exhausted_wires(header_last=True, family=family):
                self.assertLess(len(wire.encode()), transport.J02_MAX_WIRE_MESSAGE_BYTES)
                for scopes in (frozenset({"j02.market_data.read"}), frozenset({SCOPE}), SCOPES):
                    with self.subTest(family=family, size=len(wire), scopes=scopes):
                        with patch.object(transport, "decode_transport_query") as legacy_decode:
                            socket, config = await self.exchange(wire, scopes)
                        legacy_decode.assert_not_called()
                        self.assertEqual([], socket.close_calls)
                        response = socket.responses[0]
                        self.assertEqual("invalid_request", response["error"]["code"])
                        self.assertIn("unsupported", response["error"]["message"])
                        self.assertIsNone(response["message_family"])
                        self.assertIsNone(response["schema_version"])
                        evidence = config.evidence_log.events[-1]
                        self.assertEqual(transport.J02_EVIDENCE_NO_OPERATION_SCOPE, evidence.requested_scope)
                        self.assertEqual(transport.J02_EVIDENCE_UNSUPPORTED_HEADER_REASON, evidence.terminal_close_reason)
                        self.assertEqual(
                            2 if "j02.market_data.read" in scopes else 1,
                            len(config.evidence_log.events),
                        )
                        # Admission evidence may precede this, but no message
                        # operation grant may be invented from a partial scan.
                        self.assertNotIn(SCOPE, [event.requested_scope for event in config.evidence_log.events])
                for message in (wire, wire.encode()):
                    with self.subTest(entry="direct", family=family, size=len(wire)):
                        execute = MagicMock()
                        with patch.object(transport, "decode_transport_query") as legacy_decode:
                            response = json.loads(transport.handle_api_transport_message(message, execute=execute))
                        self.assertIsNone(response["schema_version"])
                        self.assertEqual("invalid_request", response["error"]["code"])
                        execute.assert_not_called()
                        legacy_decode.assert_not_called()
                with self.subTest(entry="loopback", family=family, size=len(wire)):
                    socket = Socket([wire])
                    with patch.object(transport, "decode_transport_query") as legacy_decode:
                        execute = MagicMock()
                        await transport.handle_api_transport_connection(socket, execute=execute)
                    self.assertIsNone(socket.responses[0]["schema_version"])
                    execute.assert_not_called()
                    legacy_decode.assert_not_called()

    async def test_exhausted_recovery_retains_known_scope_before_body_failure(self):
        for wire in self.exhausted_wires(header_last=False):
            with self.subTest(size=len(wire), peer="market-only"):
                socket, config = await self.exchange(wire, frozenset({"j02.market_data.read"}))
                self.assertEqual([(1008, "policy denied")], socket.close_calls)
                self.assertEqual([], socket.responses)
                self.assertEqual(SCOPE, config.evidence_log.events[-1].requested_scope)
            with self.subTest(size=len(wire), peer="strategy-only"):
                socket, config = await self.exchange(wire, frozenset({SCOPE}))
                self.assertEqual([], socket.close_calls)
                self.assertEqual("j02-strategy-v1-response-v1", socket.responses[0]["schema_version"])
                self.assertEqual("invalid_request", socket.responses[0]["error"]["code"])
                self.assertEqual([SCOPE], [event.requested_scope for event in config.evidence_log.events])

    async def test_bad_family_body_denies_wrong_scope_before_any_decoder(self):
        for body in self.bad_bodies():
            for header_last in (False, True):
                with self.subTest(body_size=len(body), header_last=header_last):
                    socket, config = await self.exchange(
                        self.wire(body=body, header_last=header_last),
                        frozenset({"j02.market_data.read"}),
                    )
                    self.assertEqual([(1008, "policy denied")], socket.close_calls)
                    self.assertEqual([], socket.responses)
                    self.assertEqual(SCOPE, config.evidence_log.events[-1].requested_scope)

    async def test_bad_family_body_keeps_authorized_family_and_request_id(self):
        for body in self.bad_bodies():
            for header_last in (False, True):
                with self.subTest(body_size=len(body), header_last=header_last):
                    socket, config = await self.exchange(
                        self.wire(body=body, header_last=header_last), frozenset({SCOPE}),
                    )
                    self.assertEqual([], socket.close_calls)
                    response = socket.responses[0]
                    self.assertEqual("j02-strategy-v1", response["message_family"])
                    self.assertEqual("j02-strategy-v1-response-v1", response["schema_version"])
                    self.assertEqual("r", response["request_id"])
                    self.assertEqual("invalid_request", response["error"]["code"])
                    self.assertEqual([SCOPE], [event.requested_scope for event in config.evidence_log.events])

    async def test_bad_body_unknown_or_invalid_header_never_falls_back(self):
        for header in (
            {"message_family": "unknown-family-v1"}, {"schema_version": "unknown"},
            {"message_family": None},
        ):
            for body in self.bad_bodies():
                with self.subTest(header=header, body_size=len(body)):
                    socket, _ = await self.exchange(self.wire(body=body, header_last=True, **header), SCOPES)
                    self.assertEqual([], socket.close_calls)
                    self.assertNotEqual(transport.J02_RESPONSE_SCHEMA_VERSION, socket.responses[0]["schema_version"])
                    self.assertIn("unsupported", socket.responses[0]["error"]["message"])

    def test_header_recovery_boundaries_match_the_reference_scan(self):
        # N1: well-formed values are now skipped by the C decoder instead of a
        # per-character scan. These expectations were produced by the previous
        # character scanner (96eb102 / b97ee29), so the two must agree,
        # including where a value is only partly well-formed.
        long_int = "9" * 5000
        cases = (
            ('{"message_family":"a","pad":1 2,"operation":"o"}',
             {"message_family": "a", "operation": "o"}),
            ('{"pad":01,"message_family":"x","request_id":"r"}',
             {"message_family": "x", "request_id": "r"}),
            ('{"pad":NaN,"message_family":"x"}', {"message_family": "x"}),
            ('{"pad": [1, 2 , {"a": "}"} ] ,\n "message_family" : "f" , "schema_version":"v"}',
             {"message_family": "f", "schema_version": "v"}),
            ('{"pad":1]"message_family":"x"}', None),
            ('{"message_family":"f","pad":"unterminated}', {"message_family": "f"}),
            ('{"message_family":"f" "operation":"o"}', {"message_family": None}),
            ('{"message_family":"f","operation":["o"],"request_id":7}',
             {"message_family": "f", "operation": None, "request_id": None}),
            ('{"pad":%s,"message_family":"f","schema_version":"s"}' % long_int,
             {"message_family": "f", "schema_version": "s"}),
        )
        for text, expected in cases:
            with self.subTest(text=text[:60]):
                recovered = transport._recover_family_header(text)
                self.assertEqual(expected or {}, recovered.header)

    def test_header_recovery_work_is_bounded_on_hostile_input(self):
        # Literal sizes on purpose: a bound that is removed or widened must fail
        # here, not silently re-derive the test data from the new constant.
        within = ",".join('"m%d":1' % index for index in range(63))
        beyond = ",".join('"m%d":1' % index for index in range(100))
        self.assertEqual(
            {"message_family": "f"},
            transport._recover_family_header('{%s,"message_family":"f"}' % within).header,
        )
        recovered = transport._recover_family_header('{%s,"message_family":"f"}' % beyond)
        self.assertEqual({}, recovered.header)
        self.assertFalse(recovered.complete)
        # A malformed value larger than the token budget abandons the scan:
        # what precedes it is kept, nothing after its unknown boundary is read.
        hostile = '{"message_family":"f","pad":[%s] x,"schema_version":"s"}' % ",".join(
            ['"a"'] * 60_000
        )
        recovered = transport._recover_family_header(hostile)
        self.assertEqual({"message_family": "f"}, recovered.header)
        self.assertFalse(recovered.complete)

    def test_recovery_distinguishes_absent_header_from_incomplete_scan(self):
        for text in (
            '{}', '{"pad":"message_family"}',
            '{"pad":{"message_family":"nested"}}',
        ):
            with self.subTest(text=text):
                recovered = transport._recover_family_header(text)
                self.assertTrue(recovered.complete)
                self.assertNotIn("message_family", recovered.header)
        # An unparseable key or missing member separator stops recovery just
        # like a budget; neither stop is evidence that a later header is absent.
        for wire in (
            '{"pad" x,"message_family":"j02-strategy-v1"}',
            '{"pad":1]"message_family":"j02-strategy-v1"}',
            '{"pad":"\\',
        ):
            with self.subTest(wire=wire):
                parsed = transport._parse_message(wire)
                self.assertTrue(parsed.failed)
                self.assertFalse(parsed.classification_complete)
                self.assertFalse(parsed.family)
                self.assertFalse(parsed.legacy)

    def test_direct_handler_cannot_invent_family_for_incomplete_recovery(self):
        for wire in self.exhausted_wires(header_last=True):
            with self.subTest(size=len(wire)):
                handlers, decoder, executor = route()
                legacy = MagicMock()
                response = json.loads(transport.handle_api_transport_message(
                    wire, execute=legacy, family_handler=next(iter(handlers.values())),
                ))
                self.assertIsNone(response["message_family"])
                self.assertIsNone(response["schema_version"])
                self.assertEqual("invalid_request", response["error"]["code"])
                decoder.assert_not_called()
                executor.assert_not_called()
                legacy.assert_not_called()

    async def test_failed_non_family_text_is_not_scanned(self):
        # No header name and no backslash: a header key cannot be present.
        with patch.object(
            transport, "_recover_family_header", wraps=transport._recover_family_header,
        ) as recover:
            transport._parse_message("{not json")
            transport._parse_message('{"a":' + "9" * 5000 + "}")
            recover.assert_not_called()
            transport._parse_message('{"message_family":"f","n":' + "9" * 5000 + "}")
            transport._parse_message('{"message\\u005ffamily":"f","n":' + "9" * 5000 + "}")
            self.assertEqual(2, recover.call_count)
        parsed = transport._parse_message('{"message\\u005ffamily":"f","n":' + "9" * 5000 + "}")
        self.assertTrue(parsed.failed)
        self.assertTrue(parsed.family)

    def swallowing_wires(self, *, header_last, family="j02-strategy-v1"):
        """Malformed bodies whose delimiters end or skip the scan early.

        ``]`` closing an object and a stray ``}`` end the body at an inner
        brace; an unbalanced quote shifts string parity so that the following
        header members read as string contents. Each wire is syntax-invalid.
        """
        header = json.dumps({
            "message_family": family, "schema_version": family + "-request-v1",
            "operation": "compose", "request_id": "r",
        })[1:-1]
        bodies = ('{"a":1]}', "}", '"', '"abc', '{"a":"x\\"y}')
        wires = tuple(
            "{" + (
                '"request":' + body + "," + header if header_last
                else header + ',"request":' + body
            ) + "}"
            for body in bodies
        )
        if not header_last:
            return wires
        # The unbalanced quote is balanced again by a stray one just before the
        # closing brace, so the scan reaches that brace with the whole header
        # inside the malformed value: only the unproven-region rule sees it.
        return wires + ('{"request":",' + header + '"}',)

    def test_swallowed_header_is_never_classified_legacy(self):
        for family in ("j02-strategy-v1", "unknown-family-v1"):
            for wire in self.swallowing_wires(header_last=True, family=family):
                with self.subTest(family=family, wire=wire):
                    with self.assertRaises(ValueError):
                        json.loads(wire)  # The fixture really is malformed.
                    parsed = transport._parse_message(wire)
                    self.assertTrue(parsed.failed)
                    self.assertFalse(parsed.legacy)

    async def test_swallowed_header_is_refused_without_a_legacy_grant(self):
        legacy_scope = "j02.market_data.read"
        for family in ("j02-strategy-v1", "unknown-family-v1"):
            for wire in self.swallowing_wires(header_last=True, family=family):
                for scopes in (frozenset({legacy_scope}), frozenset({SCOPE}), SCOPES):
                    with self.subTest(family=family, wire=wire, scopes=scopes):
                        # ``exchange`` also asserts decoder/executor/legacy uncalled.
                        socket, config = await self.exchange(wire, scopes)
                        self.assertEqual([], socket.close_calls)
                        response = socket.responses[0]
                        self.assertEqual("invalid_request", response["error"]["code"])
                        self.assertIsNone(response["schema_version"])
                        self.assertIsNone(response["message_family"])
                        evidence = config.evidence_log.events
                        # Admission may record the legacy scope for a market-data
                        # peer; the message itself records no operation grant.
                        self.assertEqual(
                            transport.J02_EVIDENCE_NO_OPERATION_SCOPE, evidence[-1].requested_scope,
                        )
                        self.assertEqual(2 if legacy_scope in scopes else 1, len(evidence))
                for message in (wire, wire.encode()):
                    with self.subTest(entry="direct", family=family, wire=wire):
                        execute = MagicMock()
                        response = json.loads(
                            transport.handle_api_transport_message(message, execute=execute)
                        )
                        self.assertIsNone(response["schema_version"])
                        self.assertEqual("invalid_request", response["error"]["code"])
                        execute.assert_not_called()
                with self.subTest(entry="loopback", family=family, wire=wire):
                    socket = Socket([wire])
                    execute = MagicMock()
                    await transport.handle_api_transport_connection(socket, execute=execute)
                    self.assertIsNone(socket.responses[0]["schema_version"])
                    execute.assert_not_called()

    async def test_header_first_is_still_authorized_by_its_declared_scope(self):
        # The same members with the header first are classified exactly, so the
        # two orders may differ in strength of knowledge, never in grant.
        for wire in self.swallowing_wires(header_last=False):
            with self.subTest(wire=wire, peer="market-only"):
                socket, config = await self.exchange(wire, frozenset({"j02.market_data.read"}))
                self.assertEqual([(1008, "policy denied")], socket.close_calls)
                self.assertEqual(SCOPE, config.evidence_log.events[-1].requested_scope)
            with self.subTest(wire=wire, peer="strategy-only"):
                socket, config = await self.exchange(wire, frozenset({SCOPE}))
                self.assertEqual([], socket.close_calls)
                self.assertEqual("j02-strategy-v1-response-v1", socket.responses[0]["schema_version"])
                self.assertEqual("invalid_request", socket.responses[0]["error"]["code"])

    def test_recovery_is_incomplete_when_an_unproven_region_may_hide_a_header(self):
        header = '"message_family":"j02-strategy-v1","operation":"compose"'
        incomplete = (
            '{"request":{"a":1]},' + header + "}",         # mismatched inner closer
            '{"request":},' + header + "}",                 # empty value, stray closer
            '{"request":",' + header + "}",                # unbalanced quote
            '﻿{' + header + "}",                      # prefix before the object
            '{"request":{"a":1]}}\n' + header,             # header-like text after the end
        )
        for text in incomplete:
            with self.subTest(text=text[:50]):
                self.assertFalse(transport._recover_family_header(text).complete)
        # A mismatch that does not end the body is read through to the header.
        recovered = transport._parse_message('{"request":{"a":{"b":2]},' + header + "}")
        self.assertTrue(recovered.failed)
        self.assertTrue(recovered.family)
        self.assertEqual("j02-strategy-v1", recovered.payload["message_family"])
        # Absence is still proved where nothing unread or unproven can spell it.
        complete = (
            '{"request":{"a":1]},"b":2}',
            '{"query":"a\\nb","request":{"a":1]},"b":2}',  # backslash only in a proven value
            '{"request":' + "9" * 5000 + ',"b":2}',
            '{"pad":"message_family","b":{"message_family":"nested"}}',
        )
        for text in complete:
            with self.subTest(text=text[:50]):
                recovered = transport._recover_family_header(text)
                self.assertTrue(recovered.complete)
                self.assertNotIn("message_family", recovered.header)

    def test_header_position_never_yields_legacy_for_random_malformed_bodies(self):
        # Property: a text that carries the header as a top-level member is
        # never classified legacy, whatever malformed body sits beside it and
        # wherever the header is. Seeded and size-bounded for reproducibility.
        import random

        rng = random.Random(336)
        header = (
            '"message_family":"j02-strategy-v1","schema_version":"j02-strategy-v1-request-v1",'
            '"operation":"compose","request_id":"r"'
        )
        atoms = (
            "{", "}", "[", "]", '"', ",", ":", "1", '"a"', "\\", '\\"', "x", " ", "true",
            "9" * 5000, '"message_family"', '"k":', ",,",
        )
        counts = {"family": 0, "incomplete": 0}
        for _ in range(3000):
            body = "".join(rng.choice(atoms) for _ in range(rng.randint(0, 12)))
            for wire in (
                "{" + header + ',"request":' + body + "}",
                "{" + '"request":' + body + "," + header + "}",
                "{" + '"pad":1,"request":' + body + ',"tail":2,' + header + "}",
            ):
                parsed = transport._parse_message(wire)
                self.assertFalse(parsed.legacy, wire[:160])
                counts["family" if parsed.family else "incomplete"] += 1
        self.assertGreater(counts["family"], 0)
        self.assertGreater(counts["incomplete"], 0)

    async def test_bad_body_with_only_nested_or_quoted_family_stays_legacy(self):
        for body in (
            '{"message_family":"j02-strategy-v1","value":' + "9" * 5000 + "}",
            '{"quoted":"\\\"message_family\\\":\\\"j02-strategy-v1\\\"","value":' + "9" * 5000 + "}",
        ):
            with self.subTest(body_size=len(body)):
                wire = '{"schema_version":"j02-request-v1","request_id":"r","request":' + body + "}"
                socket, _ = await self.exchange(wire, frozenset({"j02.market_data.read"}))
                self.assertEqual(transport.J02_RESPONSE_SCHEMA_VERSION, socket.responses[0]["schema_version"])
                self.assertIsNone(socket.responses[0]["request_id"])

    async def test_header_recovery_handles_escaped_keys_and_quoted_body_delimiters(self):
        body = '{"quoted":"\\\",}\\\"message_family\\\":\\\"unknown\\\"","value":' + "9" * 5000 + "}"
        wire = self.wire(body=body, header_last=True).replace('"message_family"', '"message_\\u0066amily"')
        socket, config = await self.exchange(wire, frozenset({SCOPE}))
        self.assertEqual("j02-strategy-v1", socket.responses[0]["message_family"])
        self.assertEqual("r", socket.responses[0]["request_id"])
        self.assertEqual([SCOPE], [event.requested_scope for event in config.evidence_log.events])


class FamilyResponseAndBodyTests(unittest.IsolatedAsyncioTestCase):
    """Review findings on the response path, the lossless body and the scope interface."""

    async def exchange_text(self, text, handlers, scopes=frozenset({SCOPE})):
        configuration = security(principal=transport.RemoteJ02Principal("family-peer", scopes))
        socket = Socket([text])
        await transport.handle_api_transport_connection(
            socket, execute=MagicMock(), remote_security=configuration, family_handlers=handlers,
        )
        return socket, configuration

    async def exchange(self, handlers, **overrides):
        return await self.exchange_text(json.dumps(envelope(**overrides)), handlers)

    async def test_non_finite_result_and_error_context_are_typed_integrity_failures(self):
        def reject_constant(value):
            raise ValueError(f"non-JSON constant: {value}")

        for value in (float("nan"), float("inf"), -float("inf")):
            for location in ("result", "executor error", "decoder error"):
                with self.subTest(value=value, location=location):
                    handlers, decoder, executor = route()
                    if location == "result":
                        executor.side_effect = lambda request: {"nested": [{"value": value}]}
                    else:
                        error = transport.ConsumerApiError(
                            transport.ConsumerErrorCode.INVALID_REQUEST, "error",
                            context={"nested": [{"value": value}]},
                        )
                        (decoder if location == "decoder error" else executor).side_effect = error
                    socket, _ = await self.exchange(handlers)
                    response = json.loads(socket.wire_responses[0], parse_constant=reject_constant)
                    self.assertEqual("integrity_failure", response["error"]["code"])
                    self.assertEqual("opaque-request-id", response["request_id"])

    async def test_reflected_unknown_family_cannot_exceed_the_wire_bound(self):
        payload = envelope(message_family="x" * (transport.J02_MAX_WIRE_MESSAGE_BYTES // 2 + 1))
        text = json.dumps(payload)
        self.assertLess(len(text.encode("utf-8")), transport.J02_MAX_WIRE_MESSAGE_BYTES)
        socket, _ = await self.exchange_text(text, {})
        self.assertLessEqual(
            len(socket.wire_responses[0].encode("utf-8")), transport.J02_MAX_WIRE_MESSAGE_BYTES,
        )
        self.assertEqual("result_too_large", socket.responses[0]["error"]["code"])

    async def test_oversized_failure_envelope_is_also_bounded(self):
        handlers, _, executor = route()
        executor.side_effect = lambda request: {"blob": "x" * transport.J02_MAX_WIRE_MESSAGE_BYTES}
        # UTF-8 input fits, but ASCII canonical escaping expands the echoed ID.
        text = json.dumps(envelope(request_id="é" * (transport.J02_MAX_WIRE_MESSAGE_BYTES // 3)), ensure_ascii=False)
        self.assertLess(len(text.encode("utf-8")), transport.J02_MAX_WIRE_MESSAGE_BYTES)
        socket, _ = await self.exchange_text(text, handlers)
        self.assertLessEqual(
            len(socket.wire_responses[0].encode("utf-8")), transport.J02_MAX_WIRE_MESSAGE_BYTES,
        )
        self.assertEqual("result_too_large", socket.responses[0]["error"]["code"])
        self.assertEqual(FAMILY, socket.responses[0]["message_family"])
        self.assertEqual(RESPONSE_VERSION, socket.responses[0]["schema_version"])
        self.assertIsNone(socket.responses[0]["request_id"])

    async def test_unsupported_headers_have_bounded_payload_free_security_evidence(self):
        configuration = security(principal=transport.RemoteJ02Principal("peer", frozenset({SCOPE})))
        configuration.evidence_log._max_events = 2
        handlers, decoder, executor = route()
        messages = [json.dumps(envelope(**header)) for header in (
            {"message_family": "secret-unknown"}, {"schema_version": "secret-version"},
            {"operation": []},
        )]
        socket = Socket(messages)
        await transport.handle_api_transport_connection(
            socket, execute=MagicMock(), remote_security=configuration, family_handlers=handlers,
        )
        self.assertEqual(3, len(socket.responses))
        self.assertEqual(2, len(configuration.evidence_log.events))
        for event in configuration.evidence_log.events:
            self.assertEqual("authenticated_connection", event.requested_scope)
            self.assertEqual("unsupported_message_header", event.terminal_close_reason)
            self.assertEqual(transport.J02_EVIDENCE_NO_OPERATION_SCOPE, event.requested_scope)
            self.assertEqual(
                transport.J02_EVIDENCE_UNSUPPORTED_HEADER_REASON, event.terminal_close_reason,
            )
            self.assertEqual("allow", event.decision)
            self.assertNotIn("secret", repr(event))
        decoder.assert_not_called()
        executor.assert_not_called()

    def test_audit_markers_are_never_grantable_scopes(self):
        # N4: the evidence vocabulary must not be mistaken for, or configurable
        # as, a scope. Authorization only ever consults J02_REMOTE_SCOPES.
        self.assertIn("J02_EVIDENCE_NO_OPERATION_SCOPE", transport.__all__)
        self.assertIn("J02_EVIDENCE_UNSUPPORTED_HEADER_REASON", transport.__all__)
        for marker in (
            transport.J02_EVIDENCE_NO_OPERATION_SCOPE,
            transport.J02_EVIDENCE_UNSUPPORTED_HEADER_REASON,
        ):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, transport.J02_REMOTE_SCOPES)
                with self.assertRaises(ValueError):
                    transport.J02FamilyHandler(marker, "x-response-v1", dict, dict)

    async def test_training_registration_requires_both_grants_with_the_hook(self):
        family = "j02-training-v1"
        handlers, decoder, executor, hook = self.additional_route()
        handler = next(iter(handlers.values()))
        handler = transport.J02FamilyHandler(
            "j02.training.evaluate", family + "-response-v1", decoder, executor,
            additional_scopes=hook,
        )
        handlers = {(family, family + "-request-v1", "train_evaluate"): handler}
        text = json.dumps(envelope(
            message_family=family, schema_version=family + "-request-v1",
            operation="train_evaluate", request={"register": True},
        ))
        socket, _ = await self.exchange_text(text, handlers, frozenset({"j02.training.evaluate"}))
        self.assertEqual([(1008, "policy denied")], socket.close_calls)
        executor.assert_not_called()
        socket, _ = await self.exchange_text(
            text, handlers, frozenset({"j02.training.evaluate", "j02.training.register"}),
        )
        self.assertEqual("ok", socket.responses[0]["status"])
        executor.assert_called_once()

    # -- P2: nothing escapes after the handler ---------------------------------

    async def test_unserializable_result_is_a_typed_integrity_failure_with_request_id(self):
        handlers, _, executor = route()
        for bad in (Decimal("1.5"), b"bytes", object()):
            with self.subTest(bad=type(bad).__name__):
                executor.side_effect = lambda _request, bad=bad: {"value": bad}
                socket, _ = await self.exchange(handlers)
                response = socket.responses[0]
                self.assertEqual("error", response["status"])
                self.assertEqual("integrity_failure", response["error"]["code"])
                self.assertEqual("opaque-request-id", response["request_id"])
                self.assertEqual(FAMILY, response["message_family"])
                self.assertEqual(RESPONSE_VERSION, response["schema_version"])

    async def test_executor_fault_is_integrity_failure_without_raw_exception_text(self):
        handlers, _, executor = route()
        executor.side_effect = RuntimeError("db down: password=hunter2")
        socket, _ = await self.exchange(handlers)
        error = socket.responses[0]["error"]
        self.assertEqual("integrity_failure", error["code"])
        self.assertNotIn("db down", json.dumps(socket.responses[0]))
        self.assertEqual("opaque-request-id", socket.responses[0]["request_id"])

    async def test_decoder_fault_stays_a_client_invalid_request(self):
        handlers, decoder, executor = route()
        decoder.side_effect = KeyError("missing")
        socket, _ = await self.exchange(handlers)
        self.assertEqual("invalid_request", socket.responses[0]["error"]["code"])
        executor.assert_not_called()

    async def test_oversized_result_is_a_typed_result_too_large_not_a_1009_close(self):
        handlers, _, executor = route()
        executor.side_effect = lambda _request: {"blob": "x" * transport.J02_MAX_WIRE_MESSAGE_BYTES}
        socket, _ = await self.exchange(handlers)
        response = socket.responses[0]
        self.assertEqual("result_too_large", response["error"]["code"])
        self.assertEqual("opaque-request-id", response["request_id"])
        self.assertLess(len(json.dumps(response)), 1024)

    def test_integrity_message_matches_the_consumer_api_vocabulary(self):
        from quant_platform.application import market_data
        self.assertEqual(
            market_data._MESSAGES[transport.ConsumerErrorCode.INTEGRITY_FAILURE],
            transport._INTEGRITY_FAILURE_MESSAGE,
        )

    # -- P2: the family body is lossless ----------------------------------------

    async def test_family_body_rejects_floats_nan_and_duplicate_keys_before_decode(self):
        prefix = (
            '{"message_family":"%s","schema_version":"%s","operation":"echo",'
            '"request_id":"opaque-request-id","request":' % (FAMILY, VERSION)
        )
        cases = {
            "float": prefix + '{"price":0.1000000000000000055511151231257827}}',
            "exponent": prefix + '{"price":1e2}}',
            "nan": prefix + '{"price":NaN}}',
            "infinity": prefix + '{"price":-Infinity}}',
            "duplicate": prefix + '{"price":"1","price":"2"}}',
            "nested duplicate": prefix + '{"a":{"b":1,"b":2}}}',
        }
        for name, text in cases.items():
            with self.subTest(case=name):
                handlers, decoder, executor = route()
                socket, _ = await self.exchange_text(text, handlers)
                self.assertEqual("invalid_request", socket.responses[0]["error"]["code"])
                self.assertEqual("opaque-request-id", socket.responses[0]["request_id"])
                decoder.assert_not_called()
                executor.assert_not_called()

    async def test_family_body_preserves_large_integers_and_decimal_strings_exactly(self):
        handlers, decoder, _ = route()
        text = (
            '{"message_family":"%s","schema_version":"%s","operation":"echo",'
            '"request_id":"r","request":{"n":12345678901234567890,'
            '"price":"12345678901234567890.123456789"}}' % (FAMILY, VERSION)
        )
        socket, _ = await self.exchange_text(text, handlers)
        self.assertEqual("ok", socket.responses[0]["status"])
        decoder.assert_called_once_with({
            "n": 12345678901234567890, "price": "12345678901234567890.123456789",
        })

    async def test_legacy_v1_body_keeps_existing_json_semantics(self):
        # The lossless/duplicate-key restriction is a family-only rule (ADR-0069
        # section 1; issue #336). A legacy v1 body keeps ``json.loads`` semantics:
        # the duplicate ``venue`` key is accepted, the last value wins, and the
        # legacy executor runs with it. Asserting only the response schema would
        # also pass for a v1 invalid-request error, so the executor call, the
        # value it received and the success payload are all pinned.
        wire = json.dumps(request_payload()).replace('"venue"', '"venue":"x","venue"', 1)
        self.assertEqual(2, wire.count('"venue"'))
        self.assertLess(wire.index('"venue":"x"'), wire.rindex('"venue"'))
        expected = request_payload()["query"]["venue"]
        direct = execute_market_data_query(query(), gateway=covered_gateway(batches()))

        async def through_connection(configuration):
            socket = Socket([wire])
            execute = MagicMock(return_value=direct)
            await transport.handle_api_transport_connection(
                socket, execute=execute, remote_security=configuration,
            )
            return socket.responses, execute

        async def through_direct_entry():
            execute = MagicMock(return_value=direct)
            response = transport.handle_api_transport_message(wire, execute=execute)
            return [json.loads(response)], execute

        market_data = transport.RemoteJ02Principal(
            "legacy-peer", frozenset({transport.J02_MARKET_DATA_READ_SCOPE}),
        )
        cases = {
            "loopback connection": lambda: through_connection(None),
            "authorized remote connection": lambda: through_connection(
                security(principal=market_data)
            ),
            "direct entry point": through_direct_entry,
        }
        for label, run in cases.items():
            with self.subTest(label):
                responses, execute = await run()
                execute.assert_called_once()
                self.assertEqual(expected, execute.call_args.args[0].venue)
                self.assertEqual([{
                    "schema_version": transport.J02_RESPONSE_SCHEMA_VERSION,
                    "request_id": request_payload()["request_id"],
                    "status": "ok",
                    "result": transport.encode_consumer_result(direct),
                }], responses)

    async def test_each_message_is_parsed_exactly_once(self):
        handlers, _, _ = route()
        with patch.object(transport, "_parse_message", wraps=transport._parse_message) as parse:
            await self.exchange(handlers)
            self.assertEqual(1, parse.call_count)
            parse.reset_mock()
            socket = Socket([json.dumps(request_payload())])
            await transport.handle_api_transport_connection(
                socket, execute=MagicMock(return_value=None),
            )
            self.assertEqual(1, parse.call_count)

    # -- P2: body-dependent second scope (ADR-0069 section 3) -------------------

    def additional_route(self, extra=("j02.training.register",)):
        decoder = MagicMock(side_effect=lambda body: dict(body))
        executor = MagicMock(side_effect=lambda request: request)
        hook = MagicMock(side_effect=lambda decoded: extra if decoded.get("register") else ())
        handler = transport.J02FamilyHandler(
            SCOPE, RESPONSE_VERSION, decoder, executor, additional_scopes=hook,
        )
        return {(FAMILY, VERSION, "echo"): handler}, decoder, executor, hook

    async def test_additional_scope_is_denied_after_decode_and_before_execute(self):
        handlers, decoder, executor, hook = self.additional_route()
        socket, configuration = await self.exchange(
            handlers, request={"register": True},
        )
        self.assertEqual([(1008, "policy denied")], socket.close_calls)
        self.assertEqual([], socket.responses)
        decoder.assert_called_once()
        hook.assert_called_once()
        executor.assert_not_called()
        evidence = configuration.evidence_log.events[-1]
        self.assertEqual(("j02.training.register", "deny"), (evidence.requested_scope, evidence.decision))

    async def test_additional_scope_granted_runs_executor_and_records_each_scope(self):
        handlers, _, executor, _ = self.additional_route()
        configuration = security(principal=transport.RemoteJ02Principal(
            "family-peer", frozenset({SCOPE, "j02.training.register"}),
        ))
        configuration.evidence_log._max_events = 8
        socket = Socket([json.dumps(envelope(request={"register": True}))])
        await transport.handle_api_transport_connection(
            socket, execute=MagicMock(), remote_security=configuration, family_handlers=handlers,
        )
        self.assertEqual("ok", socket.responses[0]["status"])
        executor.assert_called_once()
        self.assertEqual(
            [SCOPE, "j02.training.register"],
            [event.requested_scope for event in configuration.evidence_log.events],
        )

    async def test_request_without_the_flag_needs_no_additional_scope(self):
        handlers, _, executor, hook = self.additional_route()
        socket, _ = await self.exchange(handlers, request={"register": False})
        self.assertEqual("ok", socket.responses[0]["status"])
        hook.assert_called_once()
        executor.assert_called_once()

    # -- a grant named by the raw body is authorized before the decoder (#339) -----

    def pre_decode_route(self, *, pre=None, extra=True):
        decoder = MagicMock(side_effect=lambda body: dict(body))
        executor = MagicMock(side_effect=lambda request: request)
        scope = "j02.training.register"
        pre_hook = MagicMock(side_effect=pre or (lambda body: (scope,) if body.get("register") is True else ()))
        hook = MagicMock(side_effect=lambda decoded: (scope,) if decoded.get("register") else ())
        handler = transport.J02FamilyHandler(
            SCOPE, RESPONSE_VERSION, decoder, executor,
            additional_scopes=hook if extra else None, pre_decode_scopes=pre_hook,
        )
        return {(FAMILY, VERSION, "echo"): handler}, decoder, executor, pre_hook, hook

    async def test_a_pre_decode_grant_is_denied_before_the_decoder_runs(self):
        handlers, decoder, executor, pre_hook, _ = self.pre_decode_route()
        socket, configuration = await self.exchange(handlers, request={"register": True})
        self.assertEqual([(1008, "policy denied")], socket.close_calls)
        self.assertEqual([], socket.responses)
        pre_hook.assert_called_once()
        decoder.assert_not_called()
        executor.assert_not_called()
        evidence = configuration.evidence_log.events[-1]
        self.assertEqual(("j02.training.register", "deny"), (evidence.requested_scope, evidence.decision))

    async def test_a_pre_decode_grant_that_is_held_is_recorded_once_and_the_request_runs(self):
        handlers, decoder, executor, _, hook = self.pre_decode_route()
        configuration = security(principal=transport.RemoteJ02Principal(
            "family-peer", frozenset({SCOPE, "j02.training.register"}),
        ))
        configuration.evidence_log._max_events = 8
        socket = Socket([json.dumps(envelope(request={"register": True}))])
        await transport.handle_api_transport_connection(
            socket, execute=MagicMock(), remote_security=configuration, family_handlers=handlers,
        )
        self.assertEqual("ok", socket.responses[0]["status"])
        decoder.assert_called_once()
        hook.assert_called_once()
        executor.assert_called_once()
        self.assertEqual(  # the same grant is not authorized (and logged) a second time
            [SCOPE, "j02.training.register"],
            [event.requested_scope for event in configuration.evidence_log.events],
        )

    async def test_a_request_that_names_no_pre_decode_grant_needs_none(self):
        handlers, decoder, executor, pre_hook, _ = self.pre_decode_route()
        for body in ({"register": False}, {}):
            with self.subTest(body=body):
                decoder.reset_mock()
                socket, _ = await self.exchange(handlers, request=body)
                self.assertEqual([], socket.close_calls)
                self.assertEqual("ok", socket.responses[0]["status"])
                decoder.assert_called_once()

    async def test_a_broken_pre_decode_hook_is_a_platform_fault_and_nothing_is_decoded(self):
        for label, pre in (
            ("raises", MagicMock(side_effect=RuntimeError("secret"))),
            ("unregistered scope", MagicMock(return_value=("j02.not.a.scope",))),
        ):
            with self.subTest(label):
                handlers, decoder, executor, _, _ = self.pre_decode_route(pre=pre.side_effect or (lambda body: pre.return_value))
                socket, _ = await self.exchange(handlers, request={"register": True})
                self.assertEqual("integrity_failure", socket.responses[0]["error"]["code"])
                self.assertEqual("opaque-request-id", socket.responses[0]["request_id"])
                self.assertNotIn("secret", json.dumps(socket.responses[0]))
                decoder.assert_not_called()
                executor.assert_not_called()

    def test_the_direct_entry_point_cannot_authorize_a_pre_decode_grant(self):
        handlers, decoder, executor, _, _ = self.pre_decode_route()
        handler = next(iter(handlers.values()))
        text = json.dumps(envelope(request={"register": True}))
        response = json.loads(transport.handle_api_transport_message(
            text, execute=MagicMock(), family_handler=handler,
        ))
        self.assertEqual("error", response["status"])
        decoder.assert_not_called()
        executor.assert_not_called()
        plain = json.loads(transport.handle_api_transport_message(
            json.dumps(envelope(request={"register": False})), execute=MagicMock(),
            family_handler=handler,
        ))
        self.assertEqual("ok", plain["status"])

    def test_pre_decode_scopes_must_be_callable(self):
        with self.assertRaises(TypeError):
            transport.J02FamilyHandler(SCOPE, RESPONSE_VERSION, dict, dict, pre_decode_scopes="register")

    async def test_unregistered_or_faulty_additional_scope_hook_is_integrity_failure(self):
        for extra in (("j02.not.registered",), None):
            with self.subTest(extra=extra):
                handlers, _, executor, hook = self.additional_route(extra)
                if extra is None:
                    hook.side_effect = RuntimeError("hook fault")
                socket, _ = await self.exchange(handlers, request={"register": True})
                self.assertEqual("integrity_failure", socket.responses[0]["error"]["code"])
                executor.assert_not_called()

    def test_direct_entry_cannot_authorize_additional_scopes_and_fails_closed(self):
        handlers, _, executor, _ = self.additional_route()
        response = json.loads(transport.handle_api_transport_message(
            json.dumps(envelope(request={"register": True})), execute=MagicMock(),
            family_handler=next(iter(handlers.values())),
        ))
        self.assertEqual("error", response["status"])
        executor.assert_not_called()

    def test_additional_scopes_must_be_callable(self):
        with self.assertRaises(TypeError):
            transport.J02FamilyHandler(
                SCOPE, RESPONSE_VERSION, MagicMock(), MagicMock(), additional_scopes="x",
            )

    # -- P3: evidence ------------------------------------------------------------

    async def test_family_only_session_records_one_real_scope_row_and_no_empty_scope(self):
        handlers, _, _ = route()
        configuration = security(principal=transport.RemoteJ02Principal(
            "family-peer", frozenset({SCOPE}),
        ))
        configuration.evidence_log._max_events = 16
        socket = Socket([json.dumps(envelope()), json.dumps(envelope(request_id="second"))])
        await transport.handle_api_transport_connection(
            socket, execute=MagicMock(), remote_security=configuration, family_handlers=handlers,
        )
        self.assertEqual(2, len(socket.responses))
        self.assertEqual(
            [SCOPE, SCOPE], [event.requested_scope for event in configuration.evidence_log.events],
        )
        self.assertNotIn("", [event.requested_scope for event in configuration.evidence_log.events])

    async def test_revoked_family_only_principal_is_denied_with_a_non_empty_label(self):
        handlers, _, _ = route()
        configuration = security(principal=transport.RemoteJ02Principal(
            "family-peer", frozenset({SCOPE}), revoked=True,
        ))
        socket = Socket([json.dumps(envelope())])
        await transport.handle_api_transport_connection(
            socket, execute=MagicMock(), remote_security=configuration, family_handlers=handlers,
        )
        self.assertEqual([(1008, "policy denied")], socket.close_calls)
        self.assertTrue(configuration.evidence_log.events[-1].requested_scope)


class FamilyCompositionTests(unittest.IsolatedAsyncioTestCase):
    """P1 and the startup-time composition findings."""

    async def test_training_route_without_additional_scope_hook_fails_closed(self):
        family = "j02-training-v1"
        decoder = MagicMock(side_effect=lambda body: dict(body))
        executor = MagicMock(side_effect=lambda request: request)
        handler = transport.J02FamilyHandler(
            "j02.training.evaluate", family + "-response-v1", decoder, executor,
        )
        handlers = {(family, family + "-request-v1", "train_evaluate"): handler}
        configuration = security(principal=transport.RemoteJ02Principal(
            "peer", frozenset({"j02.training.evaluate"}),
        ))
        socket = Socket([json.dumps(envelope(
            message_family=family, schema_version=family + "-request-v1",
            operation="train_evaluate", request={"register": True},
        ))])
        with self.assertRaisesRegex(ValueError, "additional_scopes"):
            await transport.handle_api_transport_connection(
                socket, execute=MagicMock(), remote_security=configuration, family_handlers=handlers,
            )
        with patch.object(transport.websockets, "serve") as serve:
            with self.assertRaisesRegex(ValueError, "additional_scopes"):
                await transport.run_api_transport_server(
                    transport.ApiTransportServerConfig(remote_security=configuration),
                    execute=MagicMock(), family_handlers=handlers,
                )
            serve.assert_not_called()
        decoder.assert_not_called()
        executor.assert_not_called()

    async def test_family_routes_are_refused_without_remote_security(self):
        handlers, decoder, executor = route()
        with self.assertRaisesRegex(ValueError, "remote_security"):
            await transport.handle_api_transport_connection(
                Socket([json.dumps(envelope())]), execute=MagicMock(), family_handlers=handlers,
            )
        decoder.assert_not_called()
        executor.assert_not_called()

    async def test_server_refuses_to_start_family_routes_on_the_loopback_listener(self):
        handlers, _, _ = route()
        with patch.object(transport.websockets, "serve") as serve:
            with self.assertRaisesRegex(ValueError, "remote_security"):
                await transport.run_api_transport_server(
                    transport.ApiTransportServerConfig(), execute=MagicMock(),
                    family_handlers=handlers,
                )
        serve.assert_not_called()

    async def test_invalid_composition_fails_at_startup_before_any_listener_exists(self):
        decoder, executor = MagicMock(), MagicMock()
        cases = {
            "scope reassigned": {
                ("j02-strategy-v1", "j02-strategy-v1-request-v1", "compose"): transport.J02FamilyHandler(
                    "j02.market_data.read", "j02-strategy-v1-response-v1", decoder, executor,
                ),
            },
            "response version": {
                ("j02-strategy-v1", "j02-strategy-v1-request-v1", "compose"): transport.J02FamilyHandler(
                    SCOPE, "whatever-v9", decoder, executor,
                ),
            },
            "key shape": {("j02-strategy-v1", "compose"): transport.J02FamilyHandler(
                SCOPE, "j02-strategy-v1-response-v1", decoder, executor,
            )},
        }
        configuration = security()
        for name, handlers in cases.items():
            with self.subTest(case=name), patch.object(transport.websockets, "serve") as serve:
                config = transport.ApiTransportServerConfig(remote_security=configuration)
                with self.assertRaises(ValueError):
                    await transport.run_api_transport_server(
                        config, execute=MagicMock(), family_handlers=handlers,
                    )
                serve.assert_not_called()

    async def test_response_schema_version_is_validated_per_family(self):
        decoder, executor = MagicMock(), MagicMock()
        handler = transport.J02FamilyHandler(SCOPE, "whatever-v9", decoder, executor)
        configuration = security(principal=transport.RemoteJ02Principal("p", frozenset({SCOPE})))
        with self.assertRaisesRegex(ValueError, "response_schema_version"):
            await transport.handle_api_transport_connection(
                Socket([]), execute=MagicMock(), remote_security=configuration,
                family_handlers={(FAMILY, VERSION, "echo"): handler},
            )


@unittest.skipUnless(shutil.which("openssl"), "openssl binary is required to generate a real mTLS fixture")
class _FamilyMtlsFixture(unittest.IsolatedAsyncioTestCase):
    """Shared real TLS 1.3 / mTLS server fixture for concrete family proofs."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="p05a_mtls_")
        cls.addClassCleanup(cls._tmp.cleanup)
        cwd = Path(cls._tmp.name)
        cls.cwd = cwd
        _generate_ec_key(cwd, "ca.key")
        _self_signed_ca(cwd, key="ca.key", out="ca.crt", cn="P05a Test CA")
        _generate_ec_key(cwd, "server.key")
        (cwd / "server_ext.cnf").write_text("subjectAltName=IP:127.0.0.1\n", encoding="utf-8")
        _signed_certificate(
            cwd, key="server.key", csr="server.csr", cn="127.0.0.1",
            ca_cert="ca.crt", ca_key="ca.key", out="server.crt", extfile="server_ext.cnf",
        )
        _generate_ec_key(cwd, "client.key")
        _signed_certificate(
            cwd, key="client.key", csr="client.csr", cn="p05a-client",
            ca_cert="ca.crt", ca_key="ca.key", out="client.crt",
        )
        cls.fingerprint = _certificate_fingerprint(cwd, "client.crt")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def _security(self, scopes):
        return transport.RemoteJ02SecurityConfig(
            server_certificate_path=str(self.cwd / "server.crt"),
            server_private_key_path=str(self.cwd / "server.key"),
            client_trust_anchor_path=str(self.cwd / "ca.crt"),
            server_trust_bundle_version="p05a-bundle-v1",
            authorization_policy_version="p05a-policy-v1",
            principals_by_fingerprint={
                self.fingerprint: transport.RemoteJ02Principal("p05a-peer", scopes),
            },
            evidence_log=transport.RemoteJ02SecurityEvidenceLog(max_events=64),
        )

    def _client_ssl(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_verify_locations(cafile=str(self.cwd / "ca.crt"))
        context.load_cert_chain(str(self.cwd / "client.crt"), str(self.cwd / "client.key"))
        return context

    async def _run(self, scopes, handlers, session):
        """Start the real server composition on an ephemeral TLS port and run ``session(url)``."""
        stop = asyncio.Event()
        ready = asyncio.Event()
        captured = {}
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

        def listener(handler, host, _port, **kwargs):
            return Listener(handler, host, kwargs)

        configuration = self._security(scopes)
        with patch.object(transport.websockets, "serve", listener):
            task = asyncio.create_task(transport.run_api_transport_server(
                transport.ApiTransportServerConfig(remote_security=configuration),
                stop_event=stop, execute=MagicMock(), family_handlers=handlers,
            ))
            try:
                await asyncio.wait_for(ready.wait(), 10)
                await session(f"wss://127.0.0.1:{captured['port']}")
            finally:
                stop.set()
                await task
        return configuration


class FamilyRealMtlsTests(_FamilyMtlsFixture):
    async def test_family_only_principal_exchanges_over_real_wss_mtls(self):
        handlers, decoder, executor = route()
        responses = []

        async def session(url):
            async with websockets.connect(url, ssl=self._client_ssl()) as socket:
                for request_id in ("first", "second"):
                    await socket.send(json.dumps(envelope(request_id=request_id)))
                    responses.append(json.loads(await asyncio.wait_for(socket.recv(), 10)))

        configuration = await self._run(frozenset({SCOPE}), handlers, session)
        self.assertEqual(["first", "second"], [item["request_id"] for item in responses])
        self.assertEqual([envelope()["request"]] * 2, [item["result"] for item in responses])
        self.assertEqual(2, decoder.call_count)
        self.assertEqual(2, executor.call_count)
        events = configuration.evidence_log.events
        self.assertEqual([SCOPE, SCOPE], [event.requested_scope for event in events])
        self.assertTrue(all(event.tls_version == "TLSv1.3" for event in events))

    async def test_missing_family_scope_is_policy_closed_over_real_wss_mtls(self):
        handlers, decoder, executor = route()
        outcome = {}

        async def session(url):
            async with websockets.connect(url, ssl=self._client_ssl()) as socket:
                await socket.send(json.dumps(envelope(request=["not a request"])))
                try:
                    await asyncio.wait_for(socket.recv(), 10)
                except websockets.ConnectionClosed as closed:
                    outcome["code"] = closed.rcvd.code

        configuration = await self._run(frozenset({"j02.jobs.read"}), handlers, session)
        self.assertEqual(1008, outcome["code"])
        decoder.assert_not_called()
        executor.assert_not_called()
        self.assertEqual(SCOPE, configuration.evidence_log.events[-1].requested_scope)
        self.assertEqual("deny", configuration.evidence_log.events[-1].decision)


if __name__ == "__main__":
    unittest.main()
