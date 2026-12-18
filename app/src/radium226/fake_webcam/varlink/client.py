import asyncio
import time
from collections.abc import AsyncIterator
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import structlog

from .protocol import MESSAGE_LIMIT, VarlinkError, encode, read_message

log = structlog.stdlib.get_logger(__name__)


class Client:
    """A Varlink client over a Unix socket. One call at a time."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer

    @classmethod
    async def connect(cls, path: Path | str) -> Self:
        reader, writer = await asyncio.open_unix_connection(str(path), limit=MESSAGE_LIMIT)
        log.debug("varlink.client.connected", socket=str(path))
        return cls(reader, writer)

    async def close(self) -> None:
        self._writer.close()
        try:
            await self._writer.wait_closed()
        except ConnectionError:
            pass

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def _send(self, method: str, parameters: dict[str, Any] | None, **flags: bool) -> None:
        call: dict[str, Any] = {"method": method, "parameters": parameters or {}}
        call.update({k: v for k, v in flags.items() if v})
        self._writer.write(encode(call))
        await self._writer.drain()

    async def _receive(self) -> tuple[dict[str, Any], bool]:
        message = await read_message(self._reader)
        if message is None:
            raise ConnectionError("The service closed the connection")
        if "error" in message:
            raise VarlinkError(message["error"], message.get("parameters"))
        return message.get("parameters") or {}, bool(message.get("continues"))

    async def call(self, method: str, parameters: dict[str, Any] | None = None) -> dict[str, Any]:
        started = time.perf_counter()
        await self._send(method, parameters)
        try:
            reply, _ = await self._receive()
        except VarlinkError as e:
            log.debug("varlink.client.error", method=method, error=e.error, parameters=e.parameters)
            raise
        log.debug(
            "varlink.client.call",
            method=method,
            parameters=parameters,
            ms=round((time.perf_counter() - started) * 1000, 1),
        )
        return reply

    async def call_more(
        self, method: str, parameters: dict[str, Any] | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        await self._send(method, parameters, more=True)
        log.debug("varlink.client.watching", method=method)
        while True:
            reply, continues = await self._receive()
            yield reply
            if not continues:
                return
