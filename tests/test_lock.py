import multiprocessing
import time

import pytest

from mojo_anything.lock import LockTimeout, unit_lock


def _hold(directory, seconds, ready):
    with unit_lock(directory):
        ready.set()
        time.sleep(seconds)


def test_second_holder_waits_then_times_out(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    holder = ctx.Process(target=_hold, args=(tmp_path, 3, ready))
    holder.start()
    try:
        assert ready.wait(30)
        with pytest.raises(LockTimeout):
            with unit_lock(tmp_path, timeout=0.3):
                pass
    finally:
        holder.join()
    with unit_lock(tmp_path, timeout=1):  # released when the holder exits
        pass
