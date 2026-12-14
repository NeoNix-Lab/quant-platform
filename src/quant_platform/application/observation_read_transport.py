"""``obs-read-v1``: authenticated read of the observational tier (ADR-0076 section 6; atom ``Q07``).

One message family on the existing API listener, under the ADR-0063 security
shape unchanged; the scope ``j02.observations.read`` grants it and nothing else.
Operations (request bodies are closed objects; every key is required, ``null``
where optional):

- ``sources``: ``{}``.
- ``query``: ``{"family", "sources", "axis", "start", "end", "as_of", "limit",
  "include_unsealed", "after"}``; times are UTC epoch milliseconds. ``Q09`` adds one
  optional key, ``origin``: the id of a desktop import (listed by ``sources``) to
  read instead of the server's observations; without it the request is unchanged.
- ``follow``: ``{"cursor", "limit", "as_of"}``.
- ``derive`` (``Q08``): ``{"view", "sources", "start", "end", "as_of",
  "include_unsealed", "params"}``; a derived view of section 6.2
  (:mod:`quant_platform.observations.derived`), computed at one ``as_of``.

The handler reads through :class:`quant_platform.observations.reader.ObservationReader`
only: no catalog connection, no path on the wire. A result whose canonical
encoding exceeds :data:`OBS_READ_INLINE_BYTES` is retained as one
``j14-framed-result-v1`` transfer owned by this scope, and the response carries
its descriptor instead (``"delivery": "framed"``); the client fetches it with J14
``resume``.
"""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
from typing import Any

from quant_platform.canonical import canonical_bytes
from quant_platform.observations.derived import derive
from quant_platform.observations.reader import ObservationReadError, ObservationReader

from .api_transport_server import J02FamilyHandler
from .framed_result_transport import FramedResultTransferStore, FramedResultTransportError
from .market_data import ConsumerApiError, ConsumerErrorCode

OBS_READ_FAMILY = "obs-read-v1"
OBS_READ_REQUEST_VERSION = OBS_READ_FAMILY + "-request-v1"
OBS_READ_RESPONSE_VERSION = OBS_READ_FAMILY + "-response-v1"
OBS_READ_SCOPE = "j02.observations.read"
OBS_READ_RESULT_SCHEMA = "obs-read-v1-result"
OBS_READ_INLINE_BYTES = 1024 * 1024
OPERATIONS = ("sources", "query", "follow", "derive")
_REQUEST_KEYS = {
    "sources": frozenset(),
    "query": frozenset({"family", "sources", "axis", "start", "end", "as_of", "limit", "include_unsealed", "after"}),
    "follow": frozenset({"cursor", "limit", "as_of"}),
    "derive": frozenset({"view", "sources", "start", "end", "as_of", "include_unsealed", "params"}),
}
_OPTIONAL_KEYS = {"query": frozenset({"origin"})}
_ERRORS = {
    "unknown_family": ConsumerErrorCode.SOURCE_NOT_FOUND,
    "family_not_served": ConsumerErrorCode.SOURCE_NOT_FOUND,
    "unknown_source": ConsumerErrorCode.SOURCE_NOT_FOUND,
    "unknown_import": ConsumerErrorCode.SOURCE_NOT_FOUND,
    "integrity_failure": ConsumerErrorCode.INTEGRITY_FAILURE,
}


def _invalid(message: str = "the request is not valid") -> ConsumerApiError:
    return ConsumerApiError(ConsumerErrorCode.INVALID_REQUEST, message)


def decode_obs_read_request(operation: str, body: Any) -> tuple[str, dict[str, Any]]:
    """Check the closed request shape; the reader checks the values."""

    required = _REQUEST_KEYS[operation]
    if type(body) is not dict or not required <= set(body) <= required | _OPTIONAL_KEYS.get(operation, frozenset()):
        raise _invalid("the request fields do not match the operation")
    return operation, dict(body)


def _identity(operation: str, request: Mapping[str, Any], result: Mapping[str, Any]) -> str:
    material = {"operation": operation, "request": request, "as_of": result.get("as_of")}
    digest = hashlib.sha256(canonical_bytes(material, profile="sorted-compact-ascii-v1", allow_nan=False)).hexdigest()
    return f"{OBS_READ_FAMILY}:{operation}:sha256:{digest}"


def execute_obs_read(reader: ObservationReader, decoded: tuple[str, dict[str, Any]],
                     *, transfers: FramedResultTransferStore | None = None,
                     inline_bytes: int = OBS_READ_INLINE_BYTES) -> dict[str, Any]:
    operation, request = decoded
    try:
        if operation == "sources":
            result = reader.sources()
        elif operation == "query":
            result = reader.query(**request)
        elif operation == "derive":
            result = derive(reader, **request)
        else:
            result = reader.follow(**request)
    except ObservationReadError as error:
        raise ConsumerApiError(
            _ERRORS.get(error.reason, ConsumerErrorCode.INVALID_REQUEST), f"observation read refused: {error.reason}",
            context={"reason": error.reason},
        ) from error
    except TypeError as error:  # a value of the wrong type the reader did not classify
        raise _invalid() from error
    result = {"schema": OBS_READ_RESULT_SCHEMA, "operation": operation} | result
    # The size test; J14 frames the same value with its own RFC 8785 serialization.
    encoded = canonical_bytes(result, profile="sorted-compact-ascii-v1", allow_nan=False)
    if len(encoded) <= inline_bytes:
        return {"delivery": "inline", "data": result}
    if transfers is None:
        raise ConsumerApiError(ConsumerErrorCode.RESULT_TOO_LARGE, "the result is too large; lower the limit")
    try:
        frames = transfers.admit(logical_result_identity=_identity(operation, request, result),
                                 result=result, owner=OBS_READ_SCOPE)
    except FramedResultTransportError as error:
        raise ConsumerApiError(ConsumerErrorCode.RESULT_TOO_LARGE, "the result cannot be retained; lower the limit") from error
    first = frames[0]
    summary = {key: result[key] for key in ("as_of", "availability", "cursor", "complete", "view", "view_version",
                                            "status") if key in result}
    return {
        "delivery": "framed",
        "transfer": {
            "logical_result_identity": first.logical_result_identity, "transfer_id": first.transfer_id,
            "payload_sha256": first.payload_sha256, "chunk_count": first.chunk_count,
            "payload_bytes": len(encoded),
        },
        "summary": summary | {"row_count": len(result.get("rows", ()))},
    }


def obs_read_family_handlers(
    reader: ObservationReader, *, transfers: FramedResultTransferStore | None = None,
    inline_bytes: int = OBS_READ_INLINE_BYTES,
) -> dict[tuple[str, str, str], J02FamilyHandler]:
    """The routes of ``obs-read-v1``, all under :data:`OBS_READ_SCOPE`."""

    return {
        (OBS_READ_FAMILY, OBS_READ_REQUEST_VERSION, operation): J02FamilyHandler(
            OBS_READ_SCOPE, OBS_READ_RESPONSE_VERSION,
            lambda body, operation=operation: decode_obs_read_request(operation, body),
            lambda decoded: execute_obs_read(reader, decoded, transfers=transfers, inline_bytes=inline_bytes),
        ) for operation in OPERATIONS
    }


__all__ = [
    "OBS_READ_FAMILY",
    "OBS_READ_INLINE_BYTES",
    "OBS_READ_REQUEST_VERSION",
    "OBS_READ_RESPONSE_VERSION",
    "OBS_READ_RESULT_SCHEMA",
    "OBS_READ_SCOPE",
    "decode_obs_read_request",
    "execute_obs_read",
    "obs_read_family_handlers",
]
