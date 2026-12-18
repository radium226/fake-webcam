import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

import click

from . import __version__
from .client import FakeWebcamClient
from .config import Config, Paths
from .model import Source, SourceKind, Status
from .varlink import VarlinkError


def _paths() -> Paths:
    return Paths.from_env()


def run_client(action: Callable[[FakeWebcamClient], Awaitable[None]]) -> None:
    async def main() -> None:
        socket = _paths().socket
        try:
            client = await FakeWebcamClient.connect(socket)
        except (FileNotFoundError, ConnectionRefusedError) as e:
            raise click.ClickException(f"The daemon isn't running ({socket})") from e
        async with client:
            await action(client)

    try:
        asyncio.run(main())
    except VarlinkError as e:
        name = e.error.rpartition(".")[2]
        details = ", ".join(f"{k}={v}" for k, v in e.parameters.items())
        raise click.ClickException(f"{name}" + (f": {details}" if details else "")) from e
    except KeyboardInterrupt:
        pass


def _show(source: Source) -> None:
    run_client(lambda client: client.show(source))


def _format(status: Status) -> str:
    source = status.source
    what = source.kind.value
    if source.path:
        what += f" {source.path}"
    if source.seconds:
        what += f" ({source.seconds:g}s)"
    camera = status.camera.name if status.camera else "none"
    lines = [
        f"Showing:   {what}",
        f"Output:    {status.device} ({status.width}x{status.height}@{status.fps})",
        f"Camera:    {camera} ({'on' if status.camera_open else 'off'})",
        f"Consumers: {status.consumers}",
    ]
    if status.error:
        lines.append(f"Error:     {status.error}")
    return "\n".join(lines)


@click.group()
@click.version_option(__version__, prog_name="fake-webcam")
@click.option("-v", "--verbose", count=True, help="More logs (-vv for debug).")
def main(verbose: int) -> None:
    """Fake webcam & fake microphone for video calls."""
    level = [logging.WARNING, logging.INFO, logging.DEBUG][min(verbose, 2)]
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@main.command()
@click.option("--device", help='v4l2loopback device to write to, or "preview" for a window.')
@click.option("--camera", help="Real camera to use (e.g. /dev/video4).")
@click.option("--hwaccel", help='ffmpeg hardware decoding ("none", "auto", "cuda"...).')
def daemon(device: str | None, camera: str | None, hwaccel: str | None) -> None:
    """Run the daemon (systemd starts it for you)."""
    from . import daemon as daemon_module

    if logging.getLogger().level > logging.INFO:
        logging.getLogger().setLevel(logging.INFO)
    paths = _paths()
    config = Config.load(paths.config_file).override(device=device, camera=camera, hwaccel=hwaccel)
    asyncio.run(daemon_module.run(config, paths))


@main.command()
@click.option("-w", "--watch", is_flag=True, help="Keep printing the status as it changes.")
def status(watch: bool) -> None:
    """Show what the fake webcam is doing."""

    async def action(client: FakeWebcamClient) -> None:
        if not watch:
            click.echo(_format(await client.status()))
            return
        async for s in client.watch():
            click.echo(_format(s) + "\n")

    run_client(action)


@main.group()
def show() -> None:
    """Change what the fake webcam shows."""


@show.command("camera")
def show_camera() -> None:
    """The real camera."""
    _show(Source(SourceKind.CAMERA))


@show.command("freeze")
def show_freeze() -> None:
    """The current frame, frozen."""
    _show(Source(SourceKind.FREEZE))


@show.command("loop")
@click.option("-s", "--seconds", type=float, default=5.0, show_default=True)
def show_loop(seconds: float) -> None:
    """The last seconds of camera, back and forth."""
    _show(Source(SourceKind.LOOP, seconds=seconds))


@show.command("video")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--once", is_flag=True, help="Play once, then go back to the camera.")
def show_video(path: Path, once: bool) -> None:
    """A video file (looped)."""
    _show(Source(SourceKind.VIDEO, path=str(path.absolute()), once=once))


@show.command("image")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def show_image(path: Path) -> None:
    """A still image."""
    _show(Source(SourceKind.IMAGE, path=str(path.absolute())))


@main.command()
@click.argument("path", required=False)
@click.option("--local", is_flag=True, help="List the cameras of this machine, without the daemon.")
def camera(path: str | None, local: bool) -> None:
    """List the real cameras, or pick one by PATH."""
    if local:
        from .video.devices import list_cameras

        if path:
            raise click.UsageError("--local only lists cameras")
        for d in list_cameras():
            click.echo(f"{d.path}\t{d.name}")
        return

    async def action(client: FakeWebcamClient) -> None:
        if path:
            await client.set_camera(path)
            return
        current = (await client.status()).camera
        for c in await client.cameras():
            mark = "*" if current and c.path == current.path else " "
            click.echo(f"{mark} {c.path}\t{c.name}")

    run_client(action)
