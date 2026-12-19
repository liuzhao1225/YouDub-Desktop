"""Process ownership shared by the scheduler and standalone media operations."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from collections.abc import Callable

NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
# Keep the existing termination grace period and poll cadence for media tools.
TERMINATION_GRACE = 2.0
POLL_INTERVAL = 0.05
STDERR_TAIL_BYTES = 64 * 1024


def terminate_tree(pid: int, exited: Callable[[], bool]) -> None:
    """Stop a private process group, even when its leader has already exited."""
    if os.name == "nt":
        result = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"], creationflags=NO_WINDOW, capture_output=True,
        )
        if result.returncode and not exited():
            result.check_returncode()
        return

    try:
        os.killpg(pid, signal.SIGTERM)
        deadline = time.monotonic() + TERMINATION_GRACE
        while time.monotonic() < deadline:
            exited()  # Reap a synchronous Popen leader before testing the group.
            try:
                os.killpg(pid, 0)
            except PermissionError:
                if exited():
                    return
            time.sleep(POLL_INTERVAL)
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except PermissionError:
        if exited():
            return
        raise
