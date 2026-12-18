"""The check that PipeWire sees the fake webcam, and the dev-mode fix."""

import asyncio

from radium226.fake_webcam.daemon import _check_visible


class FakePipeline:
    def __init__(self) -> None:
        self.warning: str | None = "unset"

    def set_warning(self, warning: str | None) -> None:
        self.warning = warning


async def run_for(seconds: float, **kwargs) -> None:  # type: ignore[no-untyped-def]
    task = asyncio.create_task(_check_visible(every=0.01, **kwargs))
    await asyncio.sleep(seconds)
    task.cancel()


async def test_visible() -> None:
    pipeline = FakePipeline()

    async def cameras() -> set[str]:
        return {"/dev/video4", "/dev/video10"}

    await run_for(0.05, pipeline=pipeline, device="/dev/video10", cameras=cameras)
    assert pipeline.warning is None


async def test_warns_without_fixing() -> None:
    pipeline = FakePipeline()

    async def cameras() -> set[str]:
        return {"/dev/video4"}

    await run_for(0.05, pipeline=pipeline, device="/dev/video10", cameras=cameras)
    assert pipeline.warning is not None and "restart wireplumber" in pipeline.warning


async def test_restarts_wireplumber_in_dev_mode() -> None:
    pipeline = FakePipeline()
    seen = {"/dev/video4"}
    restarts = 0

    async def cameras() -> set[str]:
        return set(seen)

    async def fix() -> None:
        nonlocal restarts
        restarts += 1
        seen.add("/dev/video10")  # Once restarted, WirePlumber sees it.

    await run_for(0.1, pipeline=pipeline, device="/dev/video10", cameras=cameras, fix=fix)
    assert restarts == 1
    assert pipeline.warning is None


async def test_doesnt_restart_in_a_loop() -> None:
    pipeline = FakePipeline()
    restarts = 0

    async def cameras() -> set[str]:
        return set()  # It never helps.

    async def fix() -> None:
        nonlocal restarts
        restarts += 1

    await run_for(
        0.2, pipeline=pipeline, device="/dev/video10", cameras=cameras, fix=fix, fix_every=60
    )
    assert restarts == 1
    # Then it says how to fix it by hand.
    assert pipeline.warning is not None
