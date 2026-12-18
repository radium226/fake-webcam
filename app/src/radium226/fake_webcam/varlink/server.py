"""A small asyncio Varlink server.

Methods are coroutines taking the call's parameters and returning the reply's
parameters. A method that can stream replies (a client calling it with
`"more": true`) is an async generator: each yielded dict is one reply. Called
without "more", it only sends its first reply.
"""

import asyncio
import inspect
import itertools
import socket
import struct
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import structlog

from .protocol import (
    MESSAGE_LIMIT,
    InterfaceNotFound,
    InvalidParameter,
    MethodNotFound,
    VarlinkError,
    encode,
    read_message,
)

log = structlog.stdlib.get_logger(__name__)
_connections = itertools.count(1)


def _peer(writer: asyncio.StreamWriter) -> dict[str, Any]:
    """Who's on the other end of the socket: their process (Linux)."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return {}
    try:
        credentials = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    except OSError:
        return {}
    pid, uid, _ = struct.unpack("3i", credentials)
    try:
        with open(f"/proc/{pid}/comm") as comm:
            process = comm.read().strip()
    except OSError:
        process = "?"
    return {"peer_pid": pid, "peer": process, "peer_uid": uid}


type Parameters = dict[str, Any]
type Method = (
    Callable[[Parameters], Awaitable[Parameters]]
    | Callable[[Parameters], AsyncIterator[Parameters]]
)

SERVICE_INTERFACE = "org.varlink.service"
SERVICE_DESCRIPTION = """\
# The Varlink Service Interface is provided by every varlink service. It
# describes the service and the interfaces it implements.
interface org.varlink.service

# Get a list of all the interfaces a service provides and information
# about the implementation.
method GetInfo() -> (
  vendor: string,
  product: string,
  version: string,
  url: string,
  interfaces: []string
)

# Get the description of an interface that is implemented by this service.
method GetInterfaceDescription(interface: string) -> (description: string)

# The requested interface was not found.
error InterfaceNotFound (interface: string)

# The requested method was not found
error MethodNotFound (method: string)

# The interface defines the requested method, but the service does not
# implement it.
error MethodNotImplemented (method: string)

# One of the passed parameters is invalid.
error InvalidParameter (parameter: string)

# Client is denied access
error PermissionDenied ()

# Method is expected to be called with 'more' set to true, but wasn't
error ExpectedMore ()
"""


@dataclass
class Interface:
    name: str
    # The interface definition (IDL), as served by GetInterfaceDescription.
    description: str
    methods: dict[str, Method] = field(default_factory=dict)


@dataclass
class ServiceInfo:
    vendor: str
    product: str
    version: str
    url: str


class Server:
    def __init__(self, info: ServiceInfo, interfaces: list[Interface]) -> None:
        service = Interface(
            SERVICE_INTERFACE,
            SERVICE_DESCRIPTION,
            {
                "GetInfo": self._get_info,
                "GetInterfaceDescription": self._get_interface_description,
            },
        )
        self._info = info
        self._interfaces = {i.name: i for i in [service, *interfaces]}

    async def serve(self, sock: socket.socket) -> None:
        """Serve clients on a listening Unix socket, until cancelled."""
        server = await asyncio.start_unix_server(self._handle, sock=sock, limit=MESSAGE_LIMIT)
        log.info(
            "varlink.serving",
            socket=sock.getsockname() or "(from systemd)",
            interfaces=[name for name in self._interfaces if name != SERVICE_INTERFACE],
        )
        try:
            await server.serve_forever()
        finally:
            log.info("varlink.stopped")
            # Also drop connected clients (e.g. one watching): they'd keep us alive.
            server.close()
            server.close_clients()

    async def _get_info(self, _: Parameters) -> Parameters:
        return {
            "vendor": self._info.vendor,
            "product": self._info.product,
            "version": self._info.version,
            "url": self._info.url,
            "interfaces": list(self._interfaces),
        }

    async def _get_interface_description(self, parameters: Parameters) -> Parameters:
        name = parameters.get("interface")
        if not isinstance(name, str):
            raise InvalidParameter("interface")
        if (interface := self._interfaces.get(name)) is None:
            raise InterfaceNotFound(name)
        return {"description": interface.description}

    def _lookup(self, qualified: str) -> tuple[Interface, Method]:
        name, _, method_name = qualified.rpartition(".")
        if (interface := self._interfaces.get(name)) is None:
            raise InterfaceNotFound(name)
        if (method := interface.methods.get(method_name)) is None:
            raise MethodNotFound(qualified)
        return interface, method

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Every log line about this connection says which one (and who).
        structlog.contextvars.bind_contextvars(connection=next(_connections))
        log.debug("varlink.connected", **_peer(writer))
        started, calls = time.monotonic(), 0
        try:
            # Calls on one connection are answered in order, one at a time.
            while (call := await read_message(reader)) is not None:
                calls += 1
                with structlog.contextvars.bound_contextvars(method=call.get("method")):
                    await self._dispatch(call, writer)
        except (ConnectionError, ValueError) as e:
            log.debug("varlink.dropped", reason=str(e) or type(e).__name__)
        finally:
            writer.close()
            log.debug(
                "varlink.disconnected", calls=calls, seconds=round(time.monotonic() - started, 1)
            )

    async def _dispatch(self, call: Parameters, writer: asyncio.StreamWriter) -> None:
        oneway = bool(call.get("oneway"))
        more = bool(call.get("more"))

        async def reply(parameters: Parameters, continues: bool = False) -> None:
            if oneway:
                return
            message: Parameters = {"parameters": parameters}
            if continues:
                message["continues"] = True
            writer.write(encode(message))
            await writer.drain()

        async def reply_error(error: VarlinkError) -> None:
            if oneway:
                return
            writer.write(encode({"error": error.error, "parameters": error.parameters}))
            await writer.drain()

        qualified = call.get("method")
        parameters = call.get("parameters") or {}
        started = time.perf_counter()

        def ms() -> float:
            return round((time.perf_counter() - started) * 1000, 1)

        log.debug("varlink.call", parameters=parameters, more=more, oneway=oneway)
        try:
            if not isinstance(qualified, str):
                raise InvalidParameter("method")
            if not isinstance(parameters, dict):
                raise InvalidParameter("parameters")
            _, method = self._lookup(qualified)
            if inspect.isasyncgenfunction(method):
                stream = method(parameters)
                replies = 0
                try:
                    async for parameters_out in stream:
                        replies += 1
                        if not more:
                            await reply(parameters_out)
                            return
                        await reply(parameters_out, continues=True)
                    if more:
                        await reply({})
                finally:
                    await stream.aclose()
                    log.debug("varlink.stream.ended", replies=replies, ms=ms())
            else:
                await reply(await method(parameters))  # type: ignore[misc]
                log.debug("varlink.replied", ms=ms())
        except VarlinkError as e:
            log.info("varlink.error", error=e.error, parameters=e.parameters, ms=ms())
            await reply_error(e)
        except ConnectionError:
            raise
        except Exception as e:
            log.exception("varlink.crashed", ms=ms())
            name = qualified.rpartition(".")[0] if isinstance(qualified, str) else ""
            await reply_error(VarlinkError(f"{name}.InternalError", {"message": str(e)}))
