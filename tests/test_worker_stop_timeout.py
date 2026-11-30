"""How long a worker may take to stop: ``Deadpool(worker_stop_timeout=...)``."""

import contextlib
import math
import os
import subprocess
import sys
import threading
import time

import psutil
import pytest

from deadpool import Deadpool
from deadpool._pool import WorkerProcess


def wait_until(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for " + repr(predicate))
        time.sleep(0.01)


def stall_while(marker):
    """A finalizer that does not end while the marker file exists."""
    while marker.exists():
        time.sleep(0.02)


def finish_slowly(seconds, done):
    time.sleep(seconds)
    done.touch()


def start_helper():
    """Start a process from the worker; its pid and the worker's."""
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    return helper.pid, os.getpid()


def gone(pid):
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def timeouts(pool):
    return pool.get_statistics()["worker_stop_timeouts"]


@pytest.fixture
def marker(tmp_path):
    path = tmp_path / "stalled"
    path.touch()
    yield path
    path.unlink(missing_ok=True)


@contextlib.contextmanager
def stalling_pool(marker, **options):
    """A pool whose workers do not finish stopping until the block ends."""
    with Deadpool(
        **{"max_workers": 1, **options}, finalizer=stall_while, finalargs=(marker,)
    ) as pool:
        try:
            yield pool
        finally:
            marker.unlink(missing_ok=True)


def watching():
    return "deadpool.stop" in {t.name for t in threading.enumerate()}


@pytest.mark.parametrize("bad", [0, -1, math.inf, math.nan])
def test_timeout_must_be_positive_and_finite(bad):
    with pytest.raises(ValueError, match="worker_stop_timeout"):
        Deadpool(max_workers=1, worker_stop_timeout=bad)


@pytest.mark.parametrize(
    "options, stop",
    [
        pytest.param({"max_tasks_per_child": 1}, None, id="task count"),
        pytest.param({"max_worker_memory_bytes": 1}, None, id="memory"),
        pytest.param({"min_workers": 1, "max_workers": 2}, None, id="shrink"),
        pytest.param(
            {"min_workers": 1, "max_workers": 2, "idle_timeout": 0.2}, None, id="idle"
        ),
        pytest.param({}, Deadpool.clear_workers, id="clear_workers"),
    ],
)
def test_worker_that_does_not_stop_in_time_is_killed(marker, options, stop):
    with stalling_pool(marker, **options, worker_stop_timeout=0.5) as pool:
        before = list(pool.existing_workers)
        pool.submit(os.getpid).result(timeout=5)
        if stop:
            # A result can arrive before its worker is back in the pool.
            wait_until(lambda: pool.get_statistics()["worker_processes_idle"] == 1)
            stop(pool)
        wait_until(lambda: timeouts(pool) == 1)
        wait_until(lambda: any(gone(w.pid) for w in before))


def test_worker_that_stops_in_time_is_left_to_finish(tmp_path):
    done = tmp_path / "done"
    with Deadpool(
        max_workers=1,
        max_tasks_per_child=1,
        finalizer=finish_slowly,
        finalargs=(2.5, done),  # Long enough for two checks.
        worker_stop_timeout=8,
    ) as pool:
        pool.submit(os.getpid).result(timeout=5)
        wait_until(done.exists)
        assert timeouts(pool) == 0


def test_by_default_a_stalled_worker_is_left_alone(marker):
    wait_until(lambda: not watching())  # Those of earlier tests.
    with stalling_pool(marker, max_tasks_per_child=1) as pool:
        stalled = pool.submit(os.getpid).result(timeout=5)
        time.sleep(1.5)
        assert not gone(stalled)
        assert "worker_stop_timeouts" not in pool.get_statistics()
        assert not watching()


def test_processes_the_worker_started_are_killed_too(marker):
    with stalling_pool(marker, max_tasks_per_child=1, worker_stop_timeout=0.5) as pool:
        helper, worker = pool.submit(start_helper).result(timeout=5)
        wait_until(lambda: gone(worker))
        wait_until(lambda: gone(helper))


def test_shutdown_lets_the_workers_it_stops_finish(tmp_path):
    done = tmp_path / "done"
    with Deadpool(
        max_workers=1,
        finalizer=finish_slowly,
        finalargs=(1.0, done),
        worker_stop_timeout=0.2,
    ):
        pass
    assert done.exists()


def test_shutdown_waits_no_longer_than_the_timeout_for_an_idle_worker(marker):
    with stalling_pool(
        marker,
        max_workers=2,
        min_workers=1,
        idle_timeout=0.2,
        worker_stop_timeout=1.5,
    ) as pool:
        wait_until(lambda: pool.get_statistics()["worker_processes_stopped_idle"] == 1)
        # Only the worker that is already stopping is stalled.
        time.sleep(0.3)
        stalled = [w for w in pool.existing_workers if w not in idle_workers(pool)]
        assert len(stalled) == 1
        keep = idle_workers(pool)[0]
        closing = threading.Thread(target=pool.shutdown)
        closing.start()
        wait_until(lambda: timeouts(pool) == 1)
        marker.unlink()
        closing.join(timeout=10)
        assert not closing.is_alive()
        assert gone(stalled[0].pid) and gone(keep.pid)


def idle_workers(pool):
    return [worker for _, worker in list(pool.workers.queue)]


def test_the_watching_thread_ends_and_starts_again(marker):
    wait_until(lambda: not watching())  # Those of earlier tests.
    with stalling_pool(marker, max_tasks_per_child=1, worker_stop_timeout=0.5) as pool:
        for count in (1, 2):
            pool.submit(os.getpid).result(timeout=5)
            wait_until(watching)
            wait_until(lambda: timeouts(pool) == count)
            wait_until(lambda: not watching())


def test_a_watching_thread_that_cannot_start_is_tried_again(marker, monkeypatch):
    start = threading.Thread.start

    def fail_to_watch(thread):
        if thread.name == "deadpool.stop":
            raise RuntimeError("thread could not start")
        return start(thread)

    with stalling_pool(marker, max_tasks_per_child=1, worker_stop_timeout=0.5) as pool:
        with monkeypatch.context() as patch:
            patch.setattr(threading.Thread, "start", fail_to_watch)
            first = pool.submit(os.getpid).result(timeout=5)
            # The pool carries on, and the worker it stopped is not forgotten.
            second = pool.submit(os.getpid).result(timeout=5)
            wait_until(lambda: pool.get_statistics()["worker_processes_created"] == 3)
            assert not gone(first) and not gone(second)
        third = pool.submit(os.getpid).result(timeout=5)
        wait_until(lambda: timeouts(pool) == 3)
        wait_until(lambda: gone(first) and gone(second) and gone(third))


def test_a_worker_that_survives_the_kill_is_killed_again_later(marker, monkeypatch):
    with stalling_pool(marker, max_tasks_per_child=1, worker_stop_timeout=2) as pool:
        monkeypatch.setattr(WorkerProcess, "kill", lambda worker: None)
        pool.submit(os.getpid).result(timeout=5)
        wait_until(lambda: timeouts(pool) == 1)
        time.sleep(1.2)  # Two more checks.
        assert timeouts(pool) == 1
        wait_until(lambda: timeouts(pool) == 2)


def test_a_worker_that_looks_alive_after_it_exits_is_let_go(monkeypatch):
    wait_until(lambda: not watching())  # Those of earlier tests.
    with Deadpool(max_workers=1, max_tasks_per_child=1, worker_stop_timeout=60) as pool:
        # As when something else has reaped it.
        monkeypatch.setattr(WorkerProcess, "is_alive", lambda worker: True)
        pool.submit(os.getpid).result(timeout=5)
        wait_until(lambda: pool.get_statistics()["worker_processes_created"] == 2)
        wait_until(lambda: not watching())
        assert timeouts(pool) == 0


def test_a_worker_is_killed_when_what_it_started_cannot_be_killed(marker, monkeypatch):
    class Refuses:
        def kill(self):
            raise psutil.AccessDenied()

    class Process(psutil.Process):
        def children(self, recursive=False):
            return [Refuses()]

    with stalling_pool(marker, max_tasks_per_child=1, worker_stop_timeout=0.5) as pool:
        with monkeypatch.context() as patch:
            patch.setattr(psutil, "Process", Process)
            worker = pool.submit(os.getpid).result(timeout=5)
            wait_until(lambda: timeouts(pool) == 1)
        wait_until(lambda: gone(worker))


def test_a_worker_is_killed_when_what_it_started_cannot_be_listed(marker, monkeypatch):
    class Process(psutil.Process):
        def children(self, recursive=False):
            raise psutil.AccessDenied()

    with stalling_pool(marker, max_tasks_per_child=1, worker_stop_timeout=0.5) as pool:
        with monkeypatch.context() as patch:
            patch.setattr(psutil, "Process", Process)
            worker = pool.submit(os.getpid).result(timeout=5)
            wait_until(lambda: timeouts(pool) == 1)
        wait_until(lambda: gone(worker))


def test_one_thread_watches_all_the_workers_stopping(marker):
    wait_until(lambda: not watching())  # Those of earlier tests.
    with stalling_pool(marker, max_workers=3, worker_stop_timeout=1) as pool:
        before = [worker.pid for worker in pool.existing_workers]
        pool.clear_workers()
        names = [thread.name for thread in threading.enumerate()]
        assert names.count("deadpool.stop") == 1
        wait_until(lambda: timeouts(pool) == 3)
        wait_until(lambda: all(gone(pid) for pid in before))
