import click

from . import __version__


@click.group()
@click.version_option(__version__, prog_name="fake-webcam")
def main() -> None:
    """Fake webcam & fake microphone for video calls."""
