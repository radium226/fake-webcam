"""Varlink wire protocol: JSON objects terminated by a NUL byte.

See https://varlink.org/Method-Call and https://varlink.org/Service.
"""

import asyncio
import json
from typing import Any

# Biggest message we accept (the default asyncio limit is 64 KiB).
MESSAGE_LIMIT = 16 * 1024 * 1024


class VarlinkError(Exception):
    """An error reply: `error` is the fully qualified error name."""

    def __init__(self, error: str, parameters: dict[str, Any] | None = None) -> None:
        super().__init__(error if not parameters else f"{error} {parameters}")
        self.error = error
        self.parameters = parameters or {}


class InterfaceNotFound(VarlinkError):
    def __init__(self, interface: str) -> None:
        super().__init__("org.varlink.service.InterfaceNotFound", {"interface": interface})


class MethodNotFound(VarlinkError):
    def __init__(self, method: str) -> None:
        super().__init__("org.varlink.service.MethodNotFound", {"method": method})


class InvalidParameter(VarlinkError):
    def __init__(self, parameter: str) -> None:
        super().__init__("org.varlink.service.InvalidParameter", {"parameter": parameter})


def encode(message: dict[str, Any]) -> bytes:
    return json.dumps(message, separators=(",", ":")).encode() + b"\0"


async def read_message(reader: asyncio.StreamReader) -> dict[str, Any] | None:
    """Read the next message, or None once the peer has closed the connection."""
    try:
        data = await reader.readuntil(b"\0")
    except asyncio.IncompleteReadError as e:
        if e.partial.strip():
            raise ConnectionError("Connection closed in the middle of a message") from e
        return None
    message = json.loads(data[:-1])
    if not isinstance(message, dict):
        raise ValueError("A Varlink message must be a JSON object")
    return message
