#!/usr/bin/env python3
"""Reference client of ``obs-read-v1`` (ADR-0076 section 6.4; atom ``Q07``).

It speaks one J02 message family over WSS with mutual TLS, with a credential
whose principal holds ``j02.observations.read`` and nothing else, plus the J14
``resume`` of a framed result. It never imports ``quant_platform``, never reads
a server file or database and never computes a quantity from the observations:
it returns what the server sent, verified.

Use::

    async with ObsReadClient(url, build_client_ssl_context(ca, cert, key)) as client:
        page = await client.query(family="liquidation", axis="received_at", start=t0, end=t1,
                                  include_unsealed=True)
        while not page["complete"]:
            page = await client.query(..., after=page["cursor"])
        update = await client.follow(page["cursor"])
        pain = await client.derive(view="option-max-pain", start=t0, end=t1, params={"expiry": "2026-12-25"})

A cursor is the client's to keep (for example in a local cache keyed by it);
reconnecting with it returns no line twice. A ``cursor_stale`` error means the
server no longer holds the line the cursor names: query again.

Typed failures: :class:`RemoteSecurityFailure` (TLS, mTLS or scope denial,
close ``1008``), :class:`RemoteConsumerApiError` (a ``status: "error"`` reply),
:class:`WireIncompatible` (an unexpected family, version or request id) and
:class:`FramedResultIntegrityFailure` (a framed result that does not verify).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import ssl
from typing import Any
import uuid

import websockets
from websockets.exceptions import ConnectionClosed

FAMILY = "obs-read-v1"
REQUEST_VERSION = FAMILY + "-request-v1"
RESPONSE_VERSION = FAMILY + "-response-v1"
J14_FAMILY = "j14-framed-result-v1"
MAX_WIRE_MESSAGE_BYTES = 16 * 1024 * 1024


class WireIncompatible(Exception):
    """The server answered with another family, version or request id."""


class RemoteSecurityFailure(Exception):
    """TLS, mTLS or scope denial before any application result existed."""


class FramedResultIntegrityFailure(Exception):
    """A framed result did not verify (chunk digest, order, payload digest or transfer id)."""


@dataclass(frozen=True, slots=True)
class RemoteConsumerApiError(Exception):
    code: str
    message: str
    context: Mapping[str, Any] = field(default_factory=dict)

    @property
    def reason(self) -> str | None:
        return self.context.get("reason") if isinstance(self.context, Mapping) else None

    def __str__(self) -> str:
        return f"{self.code}: {self.message}" + (f" ({self.reason})" if self.reason else "")


def build_client_ssl_context(ca_file: str, certificate_file: str, private_key_file: str) -> ssl.SSLContext:
    """TLS 1.3, server verified against ``ca_file``, the client's own certificate presented."""

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.verify_mode = ssl.CERT_REQUIRED
    context.check_hostname = True
    context.load_verify_locations(cafile=ca_file)
    context.load_cert_chain(certificate_file, private_key_file)
    return context


def _transfer_id(logical_result_identity: str, payload_sha256: str) -> str:
    # RFC 8785 of an object of ASCII strings is sorted, compact JSON.
    document = json.dumps({
        "logical_result_identity": logical_result_identity, "message_family": J14_FAMILY,
        "payload_sha256": payload_sha256, "schema_version": J14_FAMILY,
    }, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(document.encode("utf-8")).hexdigest()


class ObsReadClient:
    def __init__(self, url: str, ssl_context: ssl.SSLContext, *, timeout_seconds: float = 30.0):
        if not url.startswith("wss://"):
            raise ValueError("obs-read-v1 is served only over wss:// with mutual TLS")
        if not isinstance(ssl_context, ssl.SSLContext) or ssl_context.verify_mode != ssl.CERT_REQUIRED:
            raise ValueError("a verifying TLS client context is required")
        self._url, self._ssl, self._timeout = url, ssl_context, timeout_seconds
        self._socket: Any = None

    async def __aenter__(self) -> "ObsReadClient":
        try:
            self._socket = await websockets.connect(self._url, ssl=self._ssl, max_size=MAX_WIRE_MESSAGE_BYTES)
        except (ssl.SSLError, OSError) as error:
            raise RemoteSecurityFailure(str(error)) from error
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._socket is not None:
            await self._socket.close()
            self._socket = None

    async def _recv(self) -> dict[str, Any]:
        try:
            text = await asyncio.wait_for(self._socket.recv(), self._timeout)
        except ConnectionClosed as error:
            if error.rcvd is not None and error.rcvd.code == 1008:
                raise RemoteSecurityFailure("policy denied") from error
            raise
        return json.loads(text)

    async def _call(self, operation: str, request: Mapping[str, Any]) -> dict[str, Any]:
        request_id = str(uuid.uuid4())
        await self._socket.send(json.dumps({
            "message_family": FAMILY, "schema_version": REQUEST_VERSION, "operation": operation,
            "request_id": request_id, "request": dict(request),
        }, separators=(",", ":")))
        response = await self._recv()
        if (response.get("message_family") != FAMILY or response.get("schema_version") != RESPONSE_VERSION
                or response.get("request_id") != request_id):
            raise WireIncompatible("unexpected family, version or request id")
        if response.get("status") == "error":
            error = response.get("error") or {}
            raise RemoteConsumerApiError(str(error.get("code")), str(error.get("message")), error.get("context") or {})
        result = response.get("result")
        if not isinstance(result, dict) or result.get("delivery") not in ("inline", "framed"):
            raise WireIncompatible("unexpected result shape")
        if result["delivery"] == "inline":
            return result["data"]
        return await self._fetch(result["transfer"])

    async def _fetch(self, transfer: Mapping[str, Any]) -> dict[str, Any]:
        if _transfer_id(transfer["logical_result_identity"], transfer["payload_sha256"]) != transfer["transfer_id"]:
            raise FramedResultIntegrityFailure("transfer id does not derive from its identity and digest")
        await self._socket.send(json.dumps({
            "message_family": J14_FAMILY, "schema_version": J14_FAMILY, "message_type": "resume",
            "transfer_id": transfer["transfer_id"], "next_verified_chunk_index": 0,
        }, separators=(",", ":")))
        chunks: list[bytes] = []
        while len(chunks) < transfer["chunk_count"]:
            frame = await self._recv()
            if frame.get("message_family") != J14_FAMILY:
                raise WireIncompatible("expected a J14 frame")
            if frame.get("message_type") == "outcome":
                raise RemoteConsumerApiError("transfer_" + str(frame.get("outcome")), "framed result not served",
                                             {"reason": frame.get("outcome")})
            try:
                chunk = base64.b64decode(frame["chunk_base64"], validate=True)
            except (KeyError, binascii.Error) as error:
                raise FramedResultIntegrityFailure("malformed frame") from error
            if (frame.get("transfer_id") != transfer["transfer_id"] or frame.get("chunk_index") != len(chunks)
                    or frame.get("chunk_count") != transfer["chunk_count"]
                    or frame.get("payload_sha256") != transfer["payload_sha256"]
                    or hashlib.sha256(chunk).hexdigest() != frame.get("chunk_sha256")):
                raise FramedResultIntegrityFailure("frame does not verify")
            chunks.append(chunk)
        payload = b"".join(chunks)
        if hashlib.sha256(payload).hexdigest() != transfer["payload_sha256"]:
            raise FramedResultIntegrityFailure("payload digest mismatch")
        return json.loads(payload)

    async def sources(self) -> dict[str, Any]:
        return await self._call("sources", {})

    async def query(self, *, family: str, axis: str, start: int, end: int, sources: Sequence[str] | None = None,
                    as_of: int | None = None, limit: int | None = None, include_unsealed: bool = False,
                    after: Mapping[str, Any] | None = None, origin: str | None = None) -> dict[str, Any]:
        """Rows of the server's observations, or of the desktop import ``origin`` names (``sources()["imports"]``).

        An import query serves only what no server session covers, and says so in ``overlap``.
        """

        body = {
            "family": family, "sources": None if sources is None else list(sources), "axis": axis,
            "start": start, "end": end, "as_of": as_of, "limit": limit,
            "include_unsealed": include_unsealed, "after": None if after is None else dict(after),
        }
        if origin is not None:
            body["origin"] = origin
        return await self._call("query", body)

    async def follow(self, cursor: Mapping[str, Any], *, limit: int | None = None,
                     as_of: int | None = None) -> dict[str, Any]:
        return await self._call("follow", {"cursor": dict(cursor), "limit": limit, "as_of": as_of})

    async def derive(self, *, view: str, start: int, end: int, sources: Sequence[str] | None = None,
                     as_of: int | None = None, include_unsealed: bool = False,
                     params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """A derived view (ADR-0076 section 6.2), computed by the server: the client only draws it."""

        return await self._call("derive", {
            "view": view, "sources": None if sources is None else list(sources), "start": start, "end": end,
            "as_of": as_of, "include_unsealed": include_unsealed, "params": None if params is None else dict(params),
        })


__all__ = [
    "FramedResultIntegrityFailure",
    "ObsReadClient",
    "RemoteConsumerApiError",
    "RemoteSecurityFailure",
    "WireIncompatible",
    "build_client_ssl_context",
]
