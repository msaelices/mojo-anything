"""Starts a process and hangs. Collected only when named explicitly."""

import subprocess
import time

from textkit import add


def test_hang():
    assert add(1, 1) == 2
    subprocess.Popen(["sleep", "31.5"])
    time.sleep(60)
