from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path


def control_socket_path(root: Path, task_id: str) -> Path:
    digest = hashlib.sha256(f"{root.resolve()}:{task_id}".encode()).hexdigest()[:32]
    user_id = os.getuid() if hasattr(os, "getuid") else os.getpid()
    user_runtime = Path("/run/user") / str(user_id)
    base = (
        user_runtime / "localflow"
        if user_runtime.is_dir()
        else Path.home() / ".cache" / "localflow" / "ipc"
    )
    name = f"{digest}.sock"
    if os.name != "nt" and len(os.fsencode(base / name)) >= 108:
        # Linux sockaddr_un allows at most 107 pathname bytes. Keep a
        # stable, private fallback so supervisors can reconnect after restart.
        base = Path("/tmp") / f"localflow-ipc-{user_id}"
        base.mkdir(mode=0o700, exist_ok=True)
        info = base.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != user_id or info.st_mode & 0o077:
            raise PermissionError("unsafe fallback LocalFlow control socket directory")
        return base / name
    base.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(base, 0o700)
    return base / name
