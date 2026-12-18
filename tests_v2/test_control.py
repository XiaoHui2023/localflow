import os
from pathlib import Path

import pytest

from localflow.control import control_socket_path


def test_control_socket_path_stays_below_unix_limit(tmp_path: Path) -> None:
    root = tmp_path / ("very-long-root-" * 12)
    path = control_socket_path(root, "task-" + "x" * 80)
    assert len(str(path).encode()) < 108
    if os.name != "nt":
        assert path.parent.stat().st_mode & 0o077 == 0


@pytest.mark.skipif(os.name == "nt", reason="Unix socket pathname limit")
def test_control_socket_path_with_long_home(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path / ("long-home-" * 12))
    path = control_socket_path(tmp_path, "task")
    assert len(os.fsencode(path)) < 108
    assert path.parent.stat().st_mode & 0o077 == 0
