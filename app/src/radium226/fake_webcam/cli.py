import asyncio
import dataclasses
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

import click

from . import __version__, logs
from .client import FakeWebcamClient
from .config import Config, Paths
from .model import Background, Effects, MicrophoneStatus, Source, SourceKind, Status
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
    effects = status.effects
    if effects is not None:
        parts = []
        if effects.background == Background.BLUR:
            parts.append(f"blurred background ({effects.blur})")
        elif effects.background == Background.IMAGE:
            parts.append(f"background {effects.background_image}")
        elif effects.background == Background.VIDEO:
            once = "" if effects.background_loop else ", once"
            parts.append(f"background video {effects.background_video}{once}")
        if effects.face:
            mouth = f", real mouth {effects.mouth}%" if effects.mouth else ""
            parts.append(f"face swapped with {effects.face} ({effects.face_model}{mouth})")
        if effects.smiley:
            parts.append(f"smiley {effects.smiley}")
        if effects.mirror:
            parts.append("mirror")
        if effects.text:
            parts.append(f"text “{effects.text}”")
        if parts:
            timing = f", {status.frame_time:g} ms/frame on {status.effects_device}"
            lines.append(f"Effects:   {', '.join(parts)}{timing}")
    if status.effects_loading:
        lines.append(f"Loading:   {status.effects_loading}")
    if status.warning:
        lines.append(f"Warning:   {status.warning}")
    return "\n".join(lines)


@click.group()
@click.version_option(__version__, prog_name="fake-webcam")
@click.option("-v", "--verbose", count=True, help="More logs (-vv for debug).")
@click.option(
    "--log-format",
    type=click.Choice(logs.FORMATS),
    default="console",
    envvar="FAKE_WEBCAM_LOG_FORMAT",
    show_default=True,
    help="How logs look: for people, or for machines (one JSON object per line).",
)
@click.pass_context
def main(context: click.Context, verbose: int, log_format: str) -> None:
    """Fake webcam & fake microphone for video calls."""
    level = [logging.WARNING, logging.INFO, logging.DEBUG][min(verbose, 2)]
    if context.invoked_subcommand in ("daemon", "tray"):  # Services: say what they do.
        level = min(level, logging.INFO)
    logs.configure(level, format=log_format)


@main.command()
@click.option("--device", help='v4l2loopback device to write to, or "preview" for a window.')
@click.option("--camera", help="Real camera to use (e.g. /dev/video4).")
@click.option("--hwaccel", help='ffmpeg hardware decoding ("none", "auto", "cuda"...).')
def daemon(device: str | None, camera: str | None, hwaccel: str | None) -> None:
    """Run the daemon (systemd starts it for you)."""
    from . import daemon as daemon_module

    paths = _paths()
    config = Config.load(paths.config_file).override(device=device, camera=camera, hwaccel=hwaccel)
    asyncio.run(daemon_module.run(config, paths))


def _format_microphone(status: MicrophoneStatus | str) -> str:
    if isinstance(status, str):
        return f"Microphone: unavailable ({status})"
    real = status.microphone.description if status.microphone else "none"
    state = "on" if status.microphone_open else "off"
    if status.muted:
        state += ", muted"
    if status.volume != 1.0:
        state += f", volume {status.volume:g}"
    lines = [
        f"Microphone: {status.source}",
        f"Real one:   {real} ({state})",
        f"Listeners:  {status.consumers}",
        f"You hear:   {'what plays' if status.monitor else 'nothing'}",
    ]
    for p in status.playing:
        flags = ", ".join(f for f, on in (("loop", p.loop), ("replace", p.replace)) if on)
        lines.append(f"Playing:    #{p.id} {p.path}" + (f" ({flags})" if flags else ""))
    if status.error:
        lines.append(f"Error:      {status.error}")
    return "\n".join(lines)


async def _microphone_status(client: FakeWebcamClient) -> MicrophoneStatus | str:
    try:
        return await client.microphone.status()
    except VarlinkError as e:
        if e.error.endswith(".Unavailable"):
            return str(e.parameters.get("reason", "unavailable"))
        raise


@main.command()
def tray() -> None:
    """Run the tray icon (and its popup)."""
    from .ui.tray import run

    raise SystemExit(run(_paths()))


@main.command()
@click.option("-w", "--watch", is_flag=True, help="Keep printing the status as it changes.")
def status(watch: bool) -> None:
    """Show what the fake webcam and the fake microphone are doing."""

    async def action(client: FakeWebcamClient) -> None:
        webcam, microphone = await client.status(), await _microphone_status(client)
        click.echo(_format(webcam) + "\n\n" + _format_microphone(microphone))
        if not watch:
            return

        # A Watch() takes its connection: one per interface.
        changes: asyncio.Queue[Status | MicrophoneStatus] = asyncio.Queue()

        async def follow_webcam() -> None:
            async with await FakeWebcamClient.connect(_paths().socket) as c:
                async for s in c.watch():
                    await changes.put(s)

        async def follow_microphone() -> None:
            async with await FakeWebcamClient.connect(_paths().socket) as c:
                async for s in c.microphone.watch():
                    await changes.put(s)

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(follow_webcam())
            if not isinstance(microphone, str):
                tasks.create_task(follow_microphone())
            while True:
                change = await changes.get()
                if isinstance(change, Status):
                    if change == webcam:
                        continue
                    webcam = change
                else:
                    if change == microphone:
                        continue
                    microphone = change
                click.echo("\n" + _format(webcam) + "\n\n" + _format_microphone(microphone))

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
@click.option("--mute", is_flag=True, help="Don't play its sound into the fake microphone.")
def show_video(path: Path, once: bool, mute: bool) -> None:
    """A video file (looped), its sound going into the fake microphone."""
    _show(Source(SourceKind.VIDEO, path=str(path.absolute()), once=once, audio=not mute))


@show.command("image")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def show_image(path: Path) -> None:
    """A still image."""
    _show(Source(SourceKind.IMAGE, path=str(path.absolute())))


def _background(value: str | None) -> Path | str | None:
    """A web address as it is, else an existing file."""
    if value is None or value.startswith(("http://", "https://")):
        return value
    path = Path(value)
    if not path.is_file():
        raise click.BadParameter(f"No such file: {value}")
    return path


@main.command()
@click.option("--blur", "blur_", is_flag=True, help="Blur the background.")
@click.option("--strength", type=click.IntRange(1, 100), help="How blurry (1 to 100).")
@click.option(
    "--background",
    metavar="FILE|URL",
    callback=lambda _, __, value: _background(value),
    help="Put this image or video behind you; or a video from the web (YouTube..., with yt-dlp).",
)
@click.option(
    "--loop/--no-loop",
    default=None,
    help="Loop the background video (the default), or play it once and keep its last frame.",
)
@click.option("--no-background", is_flag=True, help="Keep the real background.")
@click.option(
    "--face",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Swap your face with the face in this photo.",
)
@click.option("--no-face", is_flag=True, help="Your real face.")
@click.option(
    "--face-model",
    type=click.Choice(["hyperswap", "inswapper"]),
    help="The face swap model: hyperswap (sharper) or inswapper.",
)
@click.option(
    "--mouth",
    type=click.IntRange(0, 100),
    help="How much of your real mouth shows through the swapped face (0 to 100).",
)
@click.option(
    "--smiley",
    help="A smiley over your head, turning with it: an emoji (e.g. 😎) or an image file.",
)
@click.option("--no-smiley", is_flag=True, help="No smiley.")
@click.option("--mirror/--no-mirror", default=None, help="Flip left and right.")
@click.option("--text", help='A banner at the bottom ("" to remove it).')
@click.option("--clear", is_flag=True, help="No effects at all.")
def effects(
    blur_: bool,
    strength: int | None,
    background: Path | str | None,
    loop: bool | None,
    no_background: bool,
    face: Path | None,
    no_face: bool,
    face_model: str | None,
    mouth: int | None,
    smiley: str | None,
    no_smiley: bool,
    mirror: bool | None,
    text: str | None,
    clear: bool,
) -> None:
    """Change the effects on the camera (only what's given changes)."""

    async def action(client: FakeWebcamClient) -> None:
        current = Effects() if clear else (await client.status()).effects or Effects()
        changes: dict[str, object] = {}
        if blur_:
            changes["background"] = Background.BLUR
        if isinstance(background, str):  # A web address.
            changes["background"] = Background.VIDEO
            changes["background_video"] = background
        elif background is not None:
            import cv2  # Not for every command: slow to import.

            # (A GIF moves: as a video.)
            if background.suffix.lower() != ".gif" and cv2.haveImageReader(str(background)):
                changes["background"] = Background.IMAGE
                changes["background_image"] = str(background.absolute())
            else:  # A video: ffmpeg will tell.
                changes["background"] = Background.VIDEO
                changes["background_video"] = str(background.absolute())
        if loop is not None:
            changes["background_loop"] = loop
        if no_background:
            changes["background"] = Background.NONE
        if face is not None:
            changes["face"] = str(face.absolute())
        if no_face:
            changes["face"] = None
        if mouth is not None:
            changes["mouth"] = mouth
        if face_model is not None:
            changes["face_model"] = face_model
        if smiley:
            # A file here: its path, for the daemon (elsewhere); else an emoji.
            changes["smiley"] = str(Path(smiley).absolute()) if Path(smiley).is_file() else smiley
        if no_smiley:
            changes["smiley"] = None
        if strength is not None:
            changes["blur"] = strength
        if mirror is not None:
            changes["mirror"] = mirror
        if text is not None:
            changes["text"] = text or None
        await client.set_effects(dataclasses.replace(current, **changes))  # type: ignore[arg-type]

    run_client(action)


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


# --- Fake microphone -----------------------------------------------------------


@main.group()
def mic() -> None:
    """The real microphone behind the fake one."""


@mic.command("list")
def mic_list() -> None:
    """List the real microphones."""

    async def action(client: FakeWebcamClient) -> None:
        status = await client.microphone.status()
        current = status.microphone.name if status.microphone else None
        for m in await client.microphone.microphones():
            click.echo(f"{'*' if m.name == current else ' '} {m.name}\t{m.description}")

    run_client(action)


@mic.command("use")
@click.argument("name")
def mic_use(name: str) -> None:
    """Use the real microphone NAME (see `mic list`)."""
    run_client(lambda client: client.microphone.set_microphone(name))


@mic.command("mute")
def mic_mute() -> None:
    """Mute the real microphone (sounds still play)."""
    run_client(lambda client: client.microphone.set_muted(True))


@mic.command("unmute")
def mic_unmute() -> None:
    """Unmute the real microphone."""
    run_client(lambda client: client.microphone.set_muted(False))


@mic.command("monitor")
@click.argument("state", type=click.Choice(["on", "off"]))
def mic_monitor(state: str) -> None:
    """Hear (on) or not (off) what plays into the microphone."""
    run_client(lambda client: client.microphone.set_monitor(state == "on"))


@mic.command("volume")
@click.argument("volume", type=click.FloatRange(min=0))
def mic_volume(volume: float) -> None:
    """Set the real microphone's VOLUME (1.0 = unchanged)."""
    run_client(lambda client: client.microphone.set_volume(volume))


@main.command()
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--volume", type=click.FloatRange(min=0), default=1.0, show_default=True)
@click.option("--loop", is_flag=True, help="Play again and again, until stopped.")
@click.option("--replace", is_flag=True, help="Mute the real microphone while playing.")
def play(path: Path, volume: float, loop: bool, replace: bool) -> None:
    """Play an audio file into the fake microphone."""

    async def action(client: FakeWebcamClient) -> None:
        playback_id = await client.microphone.play(
            str(path.absolute()), volume=volume, loop=loop, replace=replace
        )
        click.echo(playback_id)

    run_client(action)


@main.command()
@click.argument("playback_id", type=int, required=False)
def stop(playback_id: int | None) -> None:
    """Stop playing PLAYBACK_ID into the fake microphone (everything by default)."""
    run_client(lambda client: client.microphone.stop(playback_id))


@main.group()
def sound() -> None:
    """The soundboard: the audio files of the sounds folder."""


@sound.command("list")
def sound_list() -> None:
    """List the sounds."""

    async def action(client: FakeWebcamClient) -> None:
        for s in await client.microphone.sounds():
            click.echo(f"{s.name}\t{s.path}")

    run_client(action)


@sound.command("play")
@click.argument("name")
def sound_play(name: str) -> None:
    """Play the sound NAME into the fake microphone."""

    async def action(client: FakeWebcamClient) -> None:
        click.echo(await client.microphone.play_sound(name))

    run_client(action)
