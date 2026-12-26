"""Bounded, versioned framing for the local SQLite worker socket."""

from __future__ import annotations

import base64
import binascii
import json
import socket
import struct
from typing import Any


VERSION = 1
# Wait for a concurrent SQLite transaction before returning database-is-locked.
BUSY_TIMEOUT_MS = 5000
WRITE_CAPABLE_REQUESTS = frozenset({"execute", "executemany", "commit"})
MAX_FRAME = 16 * 1024 * 1024
HEADER = struct.Struct("!I")
_PEER = struct.Struct("3i")


class ProtocolError(ValueError):
    """The peer did not send a valid frame."""


def peer_credentials(peer: Any) -> tuple[int, int, int]:
    option = getattr(socket, "SO_PEERCRED", None)
    if option is None or peer is None:
        raise OSError("database socket peer credentials unavailable")
    pid, uid, gid = _PEER.unpack(peer.getsockopt(socket.SOL_SOCKET, option, _PEER.size))
    return pid, uid, gid


def _encode(value: object) -> dict[str, str]:
    if isinstance(value, bytes):
        return {"$bytes": base64.b64encode(value).decode("ascii")}
    raise TypeError("unsupported database wire value")


def _decode(value: dict[str, Any]) -> dict[str, Any] | bytes:
    if "$bytes" not in value:
        return value
    if set(value) != {"$bytes"} or not isinstance(value["$bytes"], str):
        raise ProtocolError("invalid database binary value")
    try:
        return base64.b64decode(value["$bytes"], validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ProtocolError("invalid database binary value") from exc


def _reject_constant(_value: str) -> None:
    raise ProtocolError("invalid database numeric value")


def encode(message: dict[str, Any]) -> bytes:
    try:
        content = json.dumps(
            message, default=_encode, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    except (ValueError, TypeError, RecursionError) as exc:
        raise ProtocolError("invalid database message") from exc
    if not 0 < len(content) <= MAX_FRAME:
        raise ProtocolError("invalid database frame length")
    return HEADER.pack(len(content)) + content


def content_size(header: bytes) -> int:
    if len(header) != HEADER.size:
        raise ProtocolError("truncated database frame header")
    (size,) = HEADER.unpack(header)
    if not 0 < size <= MAX_FRAME:
        raise ProtocolError("invalid database frame length")
    return size


def decode(content: bytes) -> dict[str, Any]:
    try:
        message = json.loads(
            content, object_hook=_decode, parse_constant=_reject_constant
        )
    except (ValueError, RecursionError) as exc:
        raise ProtocolError("invalid database frame encoding") from exc
    if not isinstance(message, dict):
        raise ProtocolError("database message must be an object")
    return message


def validate_response(result: dict[str, Any]) -> None:
    if type(result.get("in_transaction")) is not bool:
        raise ProtocolError("invalid database transaction status")
    if "error" in result and (
        not isinstance(result["error"], str)
        or not isinstance(result.get("detail", ""), str)
    ):
        raise ProtocolError("invalid database error response")
