import hashlib
import platform
import shutil
import subprocess
import urllib.request
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

from scripts import check_scientific

pytestmark = pytest.mark.tooling


def test_scientific_check_runs_forecast_reference_after_smoke(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    archive = tmp_path / "hdf5.zip"
    inner = tmp_path / "inner.zip"
    with ZipFile(inner, "w") as source:
        source.writestr("HDF5-2.2.0-win64/bin/library", b"")
    with ZipFile(archive, "w") as source:
        source.write(inner, "hdf5/HDF5-2.2.0-win64.zip")

    def retrieve(url: str, destination: Path) -> None:
        destination.write_bytes(archive.read_bytes())

    run = Mock()
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    monkeypatch.setattr(
        check_scientific, "WINDOWS_SHA256", hashlib.sha256(archive.read_bytes()).hexdigest()
    )
    monkeypatch.setattr(shutil, "which", lambda name: "uv")
    monkeypatch.setattr(urllib.request, "urlretrieve", retrieve)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))

    check_scientific.main()

    commands = [call.args[0] for call in run.call_args_list]
    repository = Path(check_scientific.__file__).resolve().parents[1]
    assert commands[1][1:] == ["-c", check_scientific.SMOKE, str(repository)]
    assert commands[2:] == [
        [commands[1][0], str(repository / "scripts" / "forecast_method_reference.py")]
    ]
