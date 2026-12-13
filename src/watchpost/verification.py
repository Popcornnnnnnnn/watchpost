"""Offline verification in a restricted subprocess. Never fall back to a bare shell."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

from watchpost.worktree import GateError, run


async def verify_command(path: Path, scratch: Path, command: list[str]) -> None:
    # Neither the worker environment nor the daemon's credentials belong here.
    env = {
        "HOME": str(scratch), "TMPDIR": str(scratch), "LANG": "C.UTF-8",
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "PYTHONDONTWRITEBYTECODE": "1", "UV_OFFLINE": "1",
    }
    argv = command.copy()
    if argv[0] == sys.executable:
        argv[0] = str(Path(sys.executable).resolve())
    roots = {"/usr", "/bin", "/lib", "/lib64", "/opt/homebrew"}
    prefix = Path(sys.base_prefix).resolve()
    if prefix != Path("/") and not prefix.is_relative_to(path):
        roots.add(str(prefix))
    if sys.platform == "darwin":
        roots.update({"/System", "/Library/Frameworks", "/private/var/db/dyld"})
        readable = " ".join(f"(subpath {json.dumps(root)})" for root in sorted(roots))
        writable = " ".join(f"(subpath {json.dumps(str(root))})" for root in (path, scratch))
        profile = f"""
            (version 1)
            (deny default)
            (allow process-fork process-exec sysctl-read)
            (allow file-read-metadata)
            (allow file-read* file-map-executable {readable} {writable}
                (literal "/" "/dev/null" "/dev/random" "/dev/urandom"))
            (allow file-write* {writable} (literal "/dev/null"))
        """
        wrapper = ["/usr/bin/sandbox-exec", "-p", profile]
    elif sys.platform == "linux" and (bwrap := shutil.which("bwrap", path=os.defpath)):
        wrapper = [bwrap, "--unshare-all", "--die-with-parent", "--new-session", "--dev", "/dev", "--proc", "/proc"]
        for root in sorted(roots):
            if Path(root).exists() and not any(root.startswith(parent + "/") for parent in roots):
                wrapper.extend(["--ro-bind", root, root])
        for root in (path, scratch):
            wrapper.extend(["--bind", str(root), str(root)])
        wrapper.extend(["--chdir", str(path), "--"])
    else:
        raise GateError("verify_cmd requires sandbox-exec on macOS or bubblewrap on Linux")
    await run(path, *wrapper, *argv, timeout=600, label="verify_cmd", env=env)
