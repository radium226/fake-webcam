"""Just enough of PipeWire (through its PulseAudio API, with pactl) for the fake microphone."""

import asyncio
import json
import shlex
import time
from dataclasses import dataclass
from typing import Any

from .. import logs

log = logs.get(__name__)


class PulseError(Exception):
    pass


async def pactl(*args: str) -> str:
    process = await asyncio.create_subprocess_exec(
        "pactl", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    started = time.monotonic()
    stdout, stderr = await process.communicate()
    ms = round((time.monotonic() - started) * 1000, 1)
    if process.returncode != 0:
        error = stderr.decode().strip()
        log.debug("pactl.failed", command=shlex.join(args), error=error, ms=ms)
        raise PulseError(f"pactl {' '.join(args)}: {error}")
    # Polling runs some every second: only with -vv... and even then, not the lists.
    if args[0] != "--format=json" and args[:2] != ("list", "short"):
        log.debug("pactl", command=shlex.join(args), ms=ms)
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


def is_level_meter(output: dict[str, Any]) -> bool:
    """A stream that only shows the sound level (pavucontrol...), not a recording."""
    properties = output.get("properties") or {}
    return properties.get("stream.monitor") == "true" or properties.get("resample.peaks") == "true"


async def sink_inputs() -> list[dict[str, Any]]:
    return await pactl_json("list", "sink-inputs")


@dataclass(frozen=True)
class Module:
    index: int
    name: str
    argument: str


async def modules() -> list[Module]:
    # Not --format=json: pactl leaves the module index out of it. Lines are
    # "index<TAB>name<TAB>argument", and an argument can span several lines.
    modules: list[Module] = []
    for line in (await pactl("list", "short", "modules")).splitlines():
        index, _, rest = line.partition("\t")
        if index.isdigit() and rest:
            name, _, argument = rest.partition("\t")
            modules.append(Module(int(index), name, argument))
        elif modules:
            last = modules[-1]
            modules[-1] = Module(last.index, last.name, f"{last.argument}\n{line}")
    return modules


async def load_module(name: str, *args: str) -> int:
    index = int((await pactl("load-module", name, *args)).strip())
    log.info("pulse.module.loaded", module=name, index=index, arguments=" ".join(args))
    return index


async def unload_module(index: int) -> None:
    await pactl("unload-module", str(index))
    log.info("pulse.module.unloaded", index=index)


async def set_sink_input_volume(index: int, volume: float) -> None:
    await pactl("set-sink-input-volume", str(index), f"{round(volume * 100)}%")
