"""Stopping the daemon doesn't wait for slow work (a model download)."""

import asyncio
import os
import time
from pathlib import Path

import pytest

from radium226.fake_webcam.daemon import off_loop
from radium226.fake_webcam.effects import models


async def test_result_and_error() -> None:
    assert await off_loop(lambda a, b: a + b, 1, 2) == 3

    def fail() -> None:
        raise ValueError("nope")

    with pytest.raises(ValueError, match="nope"):
        await off_loop(fail)


def test_doesnt_keep_the_loop_from_stopping() -> None:
    async def main() -> None:
        task = asyncio.create_task(off_loop(time.sleep, 30))
        await asyncio.sleep(0.05)
        task.cancel()

    started = time.monotonic()
    asyncio.run(main())  # With asyncio.to_thread, this would take 30 s.
    assert time.monotonic() - started < 5


def test_stale_parts_are_removed(tmp_path: Path) -> None:
    stale, fresh = tmp_path / "tmpold.part", tmp_path / "tmpnew.part"
    stale.write_bytes(b"x")
    fresh.write_bytes(b"x")
    old = time.time() - models.STALE_AFTER - 10
    os.utime(stale, (old, old))
    models._remove_stale_parts(tmp_path)
    assert not stale.exists() and fresh.exists()
