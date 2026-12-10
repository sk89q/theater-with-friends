"""Start processes and kill whole process trees."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading
from dataclasses import dataclass

WINDOWS = os.name == "nt"


class Cancelled(Exception):
    """A running process was cancelled on purpose."""


def popen(cmd: list[str], **kwargs) -> subprocess.Popen:
    """Start a process in its own group/session so the whole tree can be killed."""
    if WINDOWS:
        kwargs["creationflags"] = (
            kwargs.get("creationflags", 0) | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(cmd, **kwargs)  # noqa: S603


def kill_tree(proc: subprocess.Popen) -> None:
    """Kill the process and everything it started, then wait for it."""
    if proc.poll() is None:
        if WINDOWS:
            subprocess.run(  # noqa: S603
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if proc.poll() is None:
                proc.kill()
        else:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def close_pipes(proc: subprocess.Popen) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()


@dataclass
class Result:
    returncode: int
    stdout: bytes
    stderr: bytes

    @property
    def err_tail(self) -> str:
        return tail(self.stderr.decode("utf-8", "replace"))


def tail(text: str, lines: int = 8) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def run(
    cmd: list[str],
    *,
    timeout: float | None = None,
    cancel: threading.Event | None = None,
    cwd: str | None = None,
) -> Result:
    """Run a command to completion. Kills the tree on timeout or cancel."""
    proc = popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    waited = 0.0
    try:
        while True:
            try:
                out, err = proc.communicate(timeout=0.25)
                return Result(proc.returncode, out, err)
            except subprocess.TimeoutExpired:
                waited += 0.25
            if cancel is not None and cancel.is_set():
                raise Cancelled
            if timeout is not None and waited >= timeout:
                raise TimeoutError(f"{os.path.basename(cmd[0])} timed out after {timeout:.0f}s")
    finally:
        kill_tree(proc)
        close_pipes(proc)
