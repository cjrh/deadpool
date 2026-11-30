import atexit
import ctypes
import os
import signal
import subprocess
import threading
import time
from multiprocessing.connection import wait

import psutil
import pytest

from deadpool import Deadpool, ProcessError


def stall_first_initializer(started):
    try:
        started.touch(exist_ok=False)
    except FileExistsError:
        return
    # Hold the GIL inside a native call. A Python timer in this worker could
    # only run after the call returned on a GIL-enabled interpreter.
    ctypes.PyDLL(None).sleep(8)


@pytest.mark.parametrize("context", ["forkserver", "spawn", "fork"])
def test_hung_initializer_fails_its_job_and_releases_the_slot(tmp_path, context):
    with Deadpool(
        max_workers=1,
        mp_context=context,
        initializer=stall_first_initializer,
        initargs=(tmp_path / "started",),
        initializer_timeout=1,
    ) as pool:
        future = pool.submit(os.getpid)
        with pytest.raises(ProcessError):
            future.result(timeout=5)
        assert pool.submit(os.getpid).result(timeout=5) != future.pid


def stall_finalizer(directory):
    child = subprocess.Popen(["sleep", "10"])
    (directory / str(os.getpid())).write_text(str(child.pid))
    ctypes.PyDLL(None).sleep(8)
    (directory / "finished").touch()


@pytest.mark.parametrize("stop", ["shutdown", "clear", "recycle", "idle"])
def test_finalizer_deadline_kills_stalled_worker_and_child(tmp_path, stop):
    options = {"max_workers": 1}
    if stop == "idle":
        options.update(max_workers=2, min_workers=1, idle_timeout=0.25)
    if stop == "recycle":
        options.update(max_tasks_per_child=1)
    with Deadpool(
        **options,
        finalizer=stall_finalizer,
        finalargs=(tmp_path,),
        finalizer_timeout=0.5,
    ) as pool:
        workers = [worker.process for worker in pool.existing_workers]
        if stop == "shutdown":
            pool.shutdown()
        elif stop == "clear":
            pool.clear_workers()
        elif stop == "recycle":
            pool.submit(abs, -1).result(timeout=5)

        assert wait([worker.sentinel for worker in workers], timeout=5)
        if stop != "shutdown":
            assert pool.submit(abs, -2).result(timeout=5) == 2

    assert not (tmp_path / "finished").exists()
    for worker in workers:
        assert worker.exitcode == -signal.SIGKILL
        child_pid = int((tmp_path / str(worker.pid)).read_text())
        try:
            child = psutil.Process(child_pid)
            deadline = time.monotonic() + 2
            while child.status() != psutil.STATUS_ZOMBIE:
                assert time.monotonic() < deadline, "descendant survived the timeout"
                time.sleep(0.01)
        except psutil.NoSuchProcess:
            pass


def mark_after_delay(marker):
    time.sleep(0.3)
    marker.touch()


def register_exit_marker(marker):
    atexit.register(mark_after_delay, marker)


def test_deadlines_end_before_tasks_and_exit_handlers(tmp_path):
    started, exited = tmp_path / "started", tmp_path / "exited"
    with Deadpool(
        max_workers=1,
        initializer=started.touch,
        initializer_timeout=0.15,
        finalizer=register_exit_marker,
        finalargs=(exited,),
        finalizer_timeout=0.15,
    ) as pool:
        pool.submit(time.sleep, 0.3).result(timeout=5)
        assert started.exists()
    assert exited.exists()


def test_initializer_only_releases_its_monitor_while_worker_is_alive(tmp_path):
    with Deadpool(
        max_workers=1,
        initializer=(tmp_path / "started").touch,
        initializer_timeout=1e12,
    ) as pool:
        pid = pool.submit(os.getpid).result(timeout=5)
        for thread in threading.enumerate():
            if thread.name == f"deadpool.callbacks.{pid}":
                thread.join(timeout=3)
                assert not thread.is_alive()
        assert pool.submit(os.getpid).result(timeout=5) == pid


@pytest.mark.parametrize("option", ["initializer_timeout", "finalizer_timeout"])
@pytest.mark.parametrize("bad", [0, -1, float("inf"), float("nan")])
def test_deadline_must_be_positive_and_finite(option, bad):
    with pytest.raises(ValueError, match=option):
        Deadpool(max_workers=1, **{option: bad})


def test_monitor_start_failure_cleans_up_its_worker(tmp_path, monkeypatch):
    start = threading.Thread.start
    worker_pids = []

    def fail_monitor(thread):
        if thread.name.startswith("deadpool.callbacks."):
            worker_pids.append(int(thread.name.rsplit(".", 1)[1]))
            raise RuntimeError("cannot start callback monitor")
        return start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_monitor)
    started = tmp_path / "started"
    with pytest.raises(RuntimeError, match="cannot start callback monitor"):
        Deadpool(max_workers=1, initializer=started.touch, initializer_timeout=1)

    assert len(worker_pids) == 1
    assert not psutil.pid_exists(worker_pids[0])
    assert not started.exists()
    # Supplying a limit for an absent callback doesn't need a monitor.
    with Deadpool(
        max_workers=1, initializer=started.touch, finalizer_timeout=1
    ) as pool:
        assert pool.submit(abs, -1).result(timeout=5) == 1
    assert started.exists()


def test_monitor_failure_is_confined_to_one_worker(monkeypatch, tmp_path):
    from deadpool import _callbacks

    receive = _callbacks._receive

    def fail_once(events, worker, process, deadline=None):
        if deadline is not None:
            monkeypatch.setattr(_callbacks, "_receive", receive)
            raise OSError("monitor wait failed")
        return receive(events, worker, process, deadline)

    monkeypatch.setattr(_callbacks, "_receive", fail_once)
    with Deadpool(
        max_workers=1, finalizer=(tmp_path / "finalized").touch, finalizer_timeout=1
    ) as pool:
        first = pool.get_process()
        pool.done_with_process(first)
        pool.clear_workers()
        first.process.join(timeout=3)
        assert first.process.exitcode == -signal.SIGKILL
        assert pool.submit(os.getpid).result(timeout=5) != first.pid
    assert (tmp_path / "finalized").exists()
