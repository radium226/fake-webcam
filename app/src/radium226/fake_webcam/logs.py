"""Logs: structured (an event, and key-values), with structlog.

The app logs events like ``camera.opened path=/dev/video4 mode=mjpeg``. The
standard library's logs (from libraries) go through the same renderer. Output:

- in a terminal: colored, aligned;
- under systemd (the journal timestamps and colors itself): plain;
- with ``json``: one JSON object per line.
"""

import logging
import os
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

import structlog

FORMATS = ("console", "json")
# Logger names without it: "video.pipeline", not "radium226.fake_webcam.video.pipeline".
PACKAGE = "radium226.fake_webcam."


def _short_logger_name(_: Any, __: str, event: dict[str, Any]) -> dict[str, Any]:
    if isinstance(name := event.get("logger"), str):
        event["logger"] = name.removeprefix(PACKAGE)
    return event


def configure(level: int, *, format: str = "console") -> None:
    journal = "JOURNAL_STREAM" in os.environ
    shared: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        _short_logger_name,
        structlog.stdlib.ExtraAdder(),
    ]
    if format == "json":
        shared.append(structlog.processors.TimeStamper(fmt="iso", utc=True))
        renderer: Any = structlog.processors.JSONRenderer()
        shared.append(structlog.processors.format_exc_info)
    else:
        if not journal:
            shared.append(structlog.processors.TimeStamper(fmt="%H:%M:%S", utc=False))
        colors = sys.stderr.isatty() and not journal and "NO_COLOR" not in os.environ
        renderer = structlog.dev.ConsoleRenderer(colors=colors, pad_event_to=26)

    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *shared,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.processors.StackInfoRenderer(),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared,
            processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, renderer],
        )
    )
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)


def get(name: str) -> structlog.stdlib.BoundLogger:
    return structlog.stdlib.get_logger(name)


@contextmanager
def timed(logger: structlog.stdlib.BoundLogger, event: str, **values: Any) -> Generator[None]:
    """Log `event` once done, with how long it took (ms); `event`.failed if it fails."""
    started = time.perf_counter()
    try:
        yield
    except BaseException as e:
        ms = round((time.perf_counter() - started) * 1000, 1)
        logger.warning(f"{event}.failed", ms=ms, error=repr(e), **values)
        raise
    logger.info(event, ms=round((time.perf_counter() - started) * 1000, 1), **values)
