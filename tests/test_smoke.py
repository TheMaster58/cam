import cam
from cam.cli import main


def test_version() -> None:
    assert cam.__version__


def test_cli_version(capsys) -> None:  # type: ignore[no-untyped-def]
    assert main(["--version"]) == 0
    assert "cam" in capsys.readouterr().out
