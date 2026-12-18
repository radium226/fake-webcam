import json
import logging

import pytest

from radium226.fake_webcam import logs


@pytest.fixture(autouse=True)
def restore_logging() -> object:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


def test_json_logs(capsys: pytest.CaptureFixture[str]) -> None:
    logs.configure(logging.INFO, format="json")
    logs.get("radium226.fake_webcam.video.pipeline").info("camera.opened", path="/dev/video4")
    logging.getLogger("some.library").warning("plain %s", "logging")  # Libraries too.
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert lines[0]["event"] == "camera.opened"
    assert lines[0]["path"] == "/dev/video4"
    assert lines[0]["level"] == "info"
    assert lines[0]["logger"] == "video.pipeline"
    assert "timestamp" in lines[0]
    assert lines[1]["event"] == "plain logging" and lines[1]["logger"] == "some.library"


def test_levels(capsys: pytest.CaptureFixture[str]) -> None:
    logs.configure(logging.WARNING)
    log = logs.get("test")
    log.info("hidden")
    log.warning("shown", n=1)
    err = capsys.readouterr().err
    assert "hidden" not in err and "shown" in err and "n=1" in err


def test_timed(capsys: pytest.CaptureFixture[str]) -> None:
    logs.configure(logging.INFO, format="json")
    log = logs.get("test")
    with logs.timed(log, "step", what="it"):
        pass
    with pytest.raises(RuntimeError), logs.timed(log, "step"):
        raise RuntimeError("boom")
    done, failed = (json.loads(line) for line in capsys.readouterr().err.splitlines())
    assert done["event"] == "step" and done["what"] == "it" and done["ms"] >= 0
    assert failed["event"] == "step.failed" and "boom" in failed["error"]
