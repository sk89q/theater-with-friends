import subprocess
import sys
import threading
import time

import pytest

from theater import procs

PARENT = (
    "import subprocess, sys, time\n"
    "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "print(c.pid, flush=True)\n"
    "time.sleep(60)\n"
)


def pid_alive(pid: int) -> bool:
    if procs.WINDOWS:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True
        ).stdout
        return str(pid) in out
    import os

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie (killed, not yet reaped by its new parent) is dead
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


def test_kill_tree_kills_grandchildren():
    proc = procs.popen([sys.executable, "-c", PARENT], stdout=subprocess.PIPE)
    child = int(proc.stdout.readline())
    assert pid_alive(child)
    procs.kill_tree(proc)
    procs.close_pipes(proc)
    assert proc.poll() is not None
    deadline = time.monotonic() + 5
    while pid_alive(child) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not pid_alive(child)


def test_run_captures_output():
    result = procs.run(
        [
            sys.executable,
            "-c",
            "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)",
        ]
    )
    assert result.returncode == 3 and result.stdout.strip() == b"out" and "err" in result.err_tail


def test_run_times_out_and_kills():
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        procs.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.5)
    assert time.monotonic() - start < 10


def test_run_can_be_cancelled():
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    with pytest.raises(procs.Cancelled):
        procs.run([sys.executable, "-c", "import time; time.sleep(30)"], cancel=cancel)


def test_tail_keeps_last_lines():
    assert procs.tail("\n".join(str(n) for n in range(20)), 3) == "17\n18\n19"
