import asyncio
import json
import shutil
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from radium226.fake_webcam.daemon import MICROPHONE, WEBCAM, interface_description
from radium226.fake_webcam.systemd import bind_socket
from radium226.fake_webcam.varlink import (
    Client,
    Interface,
    MethodNotFound,
    Server,
    ServiceInfo,
    VarlinkError,
)

IDL = """\
interface org.example.Test

method Echo(text: string) -> (text: string)
method Count(to: int) -> (n: int)
method Fail() -> ()

error Failed (why: string)
"""


async def echo(parameters: dict[str, Any]) -> dict[str, Any]:
    return {"text": parameters["text"]}


async def count(parameters: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
    for n in range(parameters["to"]):
        yield {"n": n}


async def fail(_: dict[str, Any]) -> dict[str, Any]:
    raise VarlinkError("org.example.Test.Failed", {"why": "because"})


@pytest.fixture
async def socket_path(tmp_path: Path) -> AsyncIterator[Path]:
    path = tmp_path / "test.sock"
    server = Server(
        ServiceInfo("vendor", "product", "1.0", "https://example.org"),
        [Interface("org.example.Test", IDL, {"Echo": echo, "Count": count, "Fail": fail})],
    )
    task = asyncio.create_task(server.serve(bind_socket(path)))
    yield path
    task.cancel()


async def test_call(socket_path: Path) -> None:
    async with await Client.connect(socket_path) as client:
        assert await client.call("org.example.Test.Echo", {"text": "hi"}) == {"text": "hi"}
        # Several calls on the same connection.
        assert await client.call("org.example.Test.Echo", {"text": "again"}) == {"text": "again"}


async def test_more(socket_path: Path) -> None:
    async with await Client.connect(socket_path) as client:
        replies = [r async for r in client.call_more("org.example.Test.Count", {"to": 3})]
        # Three replies with "continues", then the final (empty) one.
        assert replies == [{"n": 0}, {"n": 1}, {"n": 2}, {}]
        # Without "more", only the first reply.
        assert await client.call("org.example.Test.Count", {"to": 3}) == {"n": 0}


async def test_errors(socket_path: Path) -> None:
    async with await Client.connect(socket_path) as client:
        with pytest.raises(VarlinkError) as e:
            await client.call("org.example.Test.Fail")
        assert e.value.error == "org.example.Test.Failed"
        assert e.value.parameters == {"why": "because"}

        with pytest.raises(VarlinkError) as e:
            await client.call("org.example.Test.Nope")
        assert e.value.error == MethodNotFound("x").error


async def test_introspection(socket_path: Path) -> None:
    async with await Client.connect(socket_path) as client:
        info = await client.call("org.varlink.service.GetInfo")
        assert info["interfaces"] == ["org.varlink.service", "org.example.Test"]
        reply = await client.call(
            "org.varlink.service.GetInterfaceDescription", {"interface": "org.example.Test"}
        )
        assert reply["description"] == IDL


@pytest.mark.skipif(shutil.which("varlinkctl") is None, reason="needs systemd's varlinkctl")
async def test_varlinkctl(socket_path: Path) -> None:
    """systemd's own client agrees with our implementation."""

    def varlinkctl(*args: str) -> str:
        return subprocess.run(
            ["varlinkctl", *args], check=True, capture_output=True, text=True
        ).stdout

    out = await asyncio.to_thread(
        varlinkctl, "call", f"unix:{socket_path}", "org.example.Test.Echo", '{"text":"hi"}'
    )
    assert json.loads(out) == {"text": "hi"}
    out = await asyncio.to_thread(varlinkctl, "introspect", f"unix:{socket_path}")
    assert "interface org.example.Test" in out


@pytest.mark.skipif(shutil.which("varlinkctl") is None, reason="needs systemd's varlinkctl")
@pytest.mark.parametrize("interface", [WEBCAM, MICROPHONE])
def test_our_idl_is_valid(tmp_path: Path, interface: str) -> None:
    """varlinkctl parses (and validates) our interface definitions."""
    idl = tmp_path / f"{interface}.varlink"
    idl.write_text(interface_description(interface))
    result = subprocess.run(
        ["varlinkctl", "validate-idl", str(idl)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
