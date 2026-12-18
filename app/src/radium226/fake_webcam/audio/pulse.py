"""Just enough of PipeWire (through its PulseAudio API, with pactl) for the fake microphone."""

import asyncio
import json
from dataclasses import dataclass
from typing import Any


class PulseError(Exception):
    pass


async def pactl(*args: str) -> str:
    process = await asyncio.create_subprocess_exec(
        "pactl", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, stderr = await process.communicate()
    if process.returncode != 0:
        raise PulseError(f"pactl {' '.join(args)}: {stderr.decode().strip()}")
    return stdout.decode()


async def pactl_json(*args: str) -> Any:
    return json.loads(await pactl("--format=json", *args) or "null")


@dataclass(frozen=True)
class PulseSource:
    index: int
    name: str
    description: str
    monitor: bool


async def sources() -> list[PulseSource]:
    return [
        PulseSource(
            index=s["index"],
            name=s["name"],
            description=s.get("description") or s["name"],
            # A monitor source names the sink it monitors.
            monitor=bool(s.get("monitor_source"))
            or s.get("properties", {}).get("device.class") == "monitor",
        )
        for s in await pactl_json("list", "sources")
    ]


async def default_source() -> str:
    return (await pactl("get-default-source")).strip()


async def source_outputs() -> list[dict[str, Any]]:
    return await pactl_json("list", "source-outputs")


async def sink_inputs() -> list[dict[str, Any]]:
    return await pactl_json("list", "sink-inputs")


async def modules() -> list[dict[str, Any]]:
    return await pactl_json("list", "modules")


async def load_module(name: str, *args: str) -> int:
    return int((await pactl("load-module", name, *args)).strip())


async def unload_module(index: int) -> None:
    await pactl("unload-module", str(index))


async def set_sink_input_volume(index: int, volume: float) -> None:
    await pactl("set-sink-input-volume", str(index), f"{round(volume * 100)}%")
