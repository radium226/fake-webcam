from click.testing import CliRunner

from radium226.fake_webcam.cli import main


def test_version() -> None:
    result = CliRunner().invoke(main, ["--version"])
    assert result.exit_code == 0
    assert "fake-webcam" in result.output
