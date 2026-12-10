"""The frozen CLI must emit the changed FreeTDS message for the loopback host."""

import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "error",
    [
        "pymssql.exceptions.OperationalError: (20009, b'{message} (elsewhere)')",
        "pymssql.exceptions.OperationalError: (20001, b'{message} (127.0.0.1)')",
        "ImportError: {message} (127.0.0.1)",
    ],
)
def test_windows_relink_requires_the_loopback_driver_diagnostic(error, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "smoke"))
    import smoke_windows_relink as probe

    result = subprocess.CompletedProcess([], 1, "", error.format(message=probe.PATCHED))
    monkeypatch.setattr(probe, "capture_cli", lambda *args: result)
    with pytest.raises(ValueError, match="expected FreeTDS message"):
        probe.check_driver(None, None, {}, probe.PATCHED, probe.ORIGINAL)
