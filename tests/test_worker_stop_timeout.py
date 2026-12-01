"""How long a worker may take to stop: ``Deadpool(worker_stop_timeout=...)``."""

import logging
import math
import os
import signal
import subprocess
import sys
import threading
import time

import psutil
import pytest

from deadpool import Deadpool
from deadpool._pool import WorkerProcess


def wait_until(predicate, timeout=15):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for " + repr(predicate))
        time.sleep(0.01)


def gone(pid):
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


class Stalls:
    """A finalizer that notes its worker's pid, and does not end until released."""

    def __init__(self, folder):
        self.folder = folder
        self.released = folder / "released"

    def __call__(self):
        (self.folder / f"{os.getpid()}.pid").touch()
        while not self.released.exists():
            time.sleep(0.02)

    def pids(self):
        return [int(path.stem) for path in self.folder.glob("*.pid")]

    def release(self):
        self.released.touch()


class StallsFirst(Stalls):
    """Only the first worker to stop stalls."""

    def __call__(self):
        if not self.pids():
            super().__call__()


class StallsWithoutFiles(Stalls):
    """Closes every file the worker has, among them its end of the sentinel."""

    def __call__(self):
        os.closerange(3, 1024)
        super().__call__()


class Takes:
    """A finalizer that takes some time."""

    def __init__(self, seconds, done):
        self.seconds = seconds
        self.done = done

    def __call__(self):
        time.sleep(self.seconds)
        self.done.touch()


@pytest.fixture
def make_pool():
    """A pool that is shut down after the test, its stalled finalizers released."""
    made = []

    def make(finalizer=None, **options):
        pool = Deadpool(**{"max_workers": 1, **options}, finalizer=finalizer)
        made.append((pool, finalizer))
        return pool

    yield make
    for pool, finalizer in made:
        if isinstance(finalizer, Stalls):
            finalizer.release()
        pool.shutdown()


@pytest.fixture
def stalls(tmp_path):
    return Stalls(tmp_path)


def start_helper():
    """Start a process from the worker; its pid and the worker's."""
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    return helper.pid, os.getpid()


def run(pool, fn=os.getpid):
    return pool.submit(fn).result(timeout=15)


def timeouts(pool):
    return pool.get_statistics()["worker_stop_timeouts"]


def wait_for_idle(pool, count):
    # A result can arrive before its worker is back in the pool.
    wait_until(lambda: pool.get_statistics()["worker_processes_idle"] == count)


@pytest.mark.parametrize("bad", [0, -1, math.inf, math.nan])
def test_timeout_must_be_positive_and_finite(bad):
    with pytest.raises(ValueError, match="worker_stop_timeout"):
        Deadpool(max_workers=1, worker_stop_timeout=bad)


# Every way the pool retires a worker that is running.
RETIREMENTS = [
    pytest.param({"max_tasks_per_child": 1}, id="task count"),
    pytest.param({"max_worker_memory_bytes": 1}, id="memory"),
    pytest.param({"min_workers": 1, "max_workers": 2}, id="shrink"),
    pytest.param({"min_workers": 1, "max_workers": 2, "idle_timeout": 0.2}, id="idle"),
    pytest.param({}, id="clear_workers"),
]


def retire(pool, options):
    run(pool)
    if not options:
        wait_for_idle(pool, 1)
        pool.clear_workers()


@pytest.mark.parametrize("options", RETIREMENTS)
def test_a_worker_that_does_not_stop_in_time_is_killed(make_pool, stalls, options):
    pool = make_pool(stalls, **options, worker_stop_timeout=0.5)
    retire(pool, options)
    wait_until(stalls.pids)
    (stalled,) = stalls.pids()
    wait_until(lambda: gone(stalled))
    assert timeouts(pool) == 1
    run(pool)


@pytest.mark.parametrize("options", [RETIREMENTS[0], RETIREMENTS[3]])
@pytest.mark.parametrize("context", ["spawn", "forkserver"])
def test_a_worker_that_closes_its_files_keeps_its_limit(
    make_pool, tmp_path, context, options
):
    stalls = StallsWithoutFiles(tmp_path)
    pool = make_pool(stalls, **options, worker_stop_timeout=1, mp_context=context)
    retire(pool, options)
    wait_until(stalls.pids)
    (stalled,) = stalls.pids()
    wait_until(lambda: gone(stalled))
    assert timeouts(pool) == 1


@pytest.mark.parametrize("options", [RETIREMENTS[0], RETIREMENTS[3]])
def test_a_worker_that_stops_in_time_is_left_to_finish(make_pool, tmp_path, options):
    done = tmp_path / "done"
    pool = make_pool(Takes(1, done), **options, worker_stop_timeout=10)
    retire(pool, options)
    wait_until(done.exists)
    assert timeouts(pool) == 0


def test_the_limit_is_kept_to_when_it_is_short(make_pool, tmp_path):
    """Any one worker can finish first on a busy machine, but not all of them."""
    pool = make_pool(
        Takes(0.01, tmp_path / "done"), max_tasks_per_child=1, worker_stop_timeout=0.002
    )
    for _ in range(10):
        run(pool)
    wait_until(lambda: timeouts(pool) > 0)


def test_the_limit_starts_when_the_worker_has_been_told(
    make_pool, tmp_path, monkeypatch
):
    tell = WorkerProcess.shutdown

    def tell_late(worker, wait=True):
        time.sleep(3)
        tell(worker, wait)

    monkeypatch.setattr(WorkerProcess, "shutdown", tell_late)
    done = tmp_path / "done"
    pool = make_pool(Takes(0, done), max_tasks_per_child=1, worker_stop_timeout=2)
    run(pool)
    wait_until(done.exists)
    assert timeouts(pool) == 0


def test_a_worker_whose_stop_message_fails_keeps_its_limit(
    make_pool, stalls, monkeypatch
):
    def fail(worker, wait=True):
        raise OSError("the message could not be sent")

    pool = make_pool(stalls, worker_stop_timeout=0.5)
    worker = run(pool)
    wait_for_idle(pool, 1)
    with monkeypatch.context() as patch:
        patch.setattr(WorkerProcess, "shutdown", fail)
        with pytest.raises(OSError):
            pool.clear_workers()
    wait_until(lambda: gone(worker))
    assert run(pool) != worker


def test_by_default_a_stalled_worker_is_left_alone(make_pool, stalls):
    pool = make_pool(stalls, max_tasks_per_child=1)
    stalled = run(pool)
    time.sleep(1.5)
    assert not gone(stalled)
    assert "worker_stop_timeouts" not in pool.get_statistics()


def test_processes_the_worker_started_are_killed_too(make_pool, stalls):
    pool = make_pool(stalls, max_tasks_per_child=1, worker_stop_timeout=0.5)
    helper, worker = run(pool, start_helper)
    wait_until(lambda: gone(worker))
    wait_until(lambda: gone(helper))


def test_an_idle_worker_takes_the_processes_it_started_along(make_pool, stalls):
    pool = make_pool(
        stalls,
        max_workers=2,
        min_workers=1,
        idle_timeout=0.5,
        worker_stop_timeout=0.5,
    )
    helpers = [pool.submit(start_helper) for _ in range(2)]
    helpers = dict(reversed(f.result(timeout=15)) for f in helpers)
    wait_until(stalls.pids)
    (stalled,) = stalls.pids()
    wait_until(lambda: gone(stalled))
    if stalled in helpers:  # Both tasks can have gone to one worker.
        wait_until(lambda: gone(helpers[stalled]))


def test_shutdown_lets_the_workers_it_stops_finish(make_pool, tmp_path):
    done = tmp_path / "done"
    pool = make_pool(Takes(1, done), worker_stop_timeout=0.2)
    run(pool)
    pool.shutdown()
    assert done.exists()
    assert timeouts(pool) == 0


def test_shutdown_waits_no_longer_than_the_limit_for_an_idle_worker(
    make_pool, tmp_path
):
    stalls = StallsFirst(tmp_path)
    pool = make_pool(
        stalls,
        max_workers=2,
        min_workers=1,
        idle_timeout=0.2,
        worker_stop_timeout=1.5,
    )
    wait_until(stalls.pids)
    (stalled,) = stalls.pids()
    closing = threading.Thread(target=pool.shutdown)
    closing.start()
    closing.join(timeout=15)
    assert not closing.is_alive()
    assert gone(stalled)
    assert timeouts(pool) == 1


@pytest.mark.parametrize("wait", [True, False])
def test_a_worker_that_was_stopping_keeps_its_limit_after_shutdown(
    make_pool, tmp_path, wait
):
    stalls = StallsFirst(tmp_path)
    pool = make_pool(stalls, max_tasks_per_child=1, worker_stop_timeout=1.5)
    stalled = run(pool)
    wait_until(stalls.pids)
    pool.shutdown(wait=wait)
    wait_until(lambda: gone(stalled))
    assert timeouts(pool) == 1


def test_each_batch_of_workers_has_its_limit(make_pool, stalls):
    pool = make_pool(stalls, max_workers=3, worker_stop_timeout=0.5)
    wait_for_idle(pool, 3)

    def clear_until_gone(total):
        pool.clear_workers()
        wait_until(lambda: len(stalls.pids()) == total)
        wait_until(lambda: all(gone(pid) for pid in stalls.pids()))
        assert run(pool) not in stalls.pids()
        wait_for_idle(pool, 1)

    clear_until_gone(3)
    clear_until_gone(4)  # The task above started one worker.
    assert timeouts(pool) == 4


def test_shutdown_leaves_no_thread_behind(make_pool):
    before = set(threading.enumerate())
    pool = make_pool(max_tasks_per_child=1, worker_stop_timeout=60)
    for _ in range(3):
        run(pool)
    pool.shutdown()
    wait_until(lambda: not set(threading.enumerate()) - before)


def fail_once(monkeypatch):
    """The first process to be killed is not; those after it are."""
    failed = []
    kill = os.kill

    def kill_or_fail(pid, sig):
        if sig == signal.SIGKILL and not failed:
            failed.append(pid)
            raise PermissionError("not now")
        return kill(pid, sig)

    monkeypatch.setattr(os, "kill", kill_or_fail)
    return failed


def test_one_failed_signal_does_not_free_any_worker(make_pool, stalls, monkeypatch):
    failed = fail_once(monkeypatch)
    pool = make_pool(stalls, max_workers=2, worker_stop_timeout=0.5)
    wait_for_idle(pool, 2)
    pool.clear_workers()
    wait_until(lambda: len(stalls.pids()) == 2)
    workers = stalls.pids()
    wait_until(lambda: all(gone(pid) for pid in workers))
    assert failed and failed[0] in workers
    assert timeouts(pool) == 2
    assert run(pool) not in workers


def test_one_failed_signal_does_not_free_an_idle_worker(make_pool, stalls, monkeypatch):
    failed = fail_once(monkeypatch)
    pool = make_pool(
        stalls,
        max_workers=2,
        min_workers=1,
        idle_timeout=0.2,
        worker_stop_timeout=0.5,
    )
    wait_until(stalls.pids)
    stalled = stalls.pids()[0]
    wait_until(lambda: gone(stalled))
    assert failed == [stalled]
    assert timeouts(pool) >= 1
    assert run(pool) != stalled


@pytest.mark.parametrize("blocked", [False, True])
def test_logging_does_not_keep_a_worker_alive(make_pool, stalls, blocked):
    release = threading.Event()

    class Handler(logging.Handler):
        def handle(self, record):
            release.wait() if blocked else 1 / 0

    logger, handler = logging.getLogger("deadpool"), Handler(logging.INFO)
    logger.addHandler(handler)
    try:
        pool = make_pool(stalls, max_tasks_per_child=1, worker_stop_timeout=0.5)
        workers = [run(pool), run(pool)]
        wait_until(lambda: all(gone(pid) for pid in workers))
        assert run(pool) not in workers
    finally:
        release.set()
        logger.removeHandler(handler)


def test_a_worker_is_killed_when_what_it_started_cannot_be(
    make_pool, stalls, monkeypatch
):
    def refuse(process, recursive=False):
        raise psutil.AccessDenied()

    monkeypatch.setattr(psutil.Process, "children", refuse)
    pool = make_pool(stalls, max_tasks_per_child=1, worker_stop_timeout=0.5)
    worker = run(pool)
    wait_until(lambda: gone(worker))
    assert timeouts(pool) == 1


@pytest.mark.parametrize(
    "error, killed",
    [
        pytest.param(psutil.AccessDenied(), True, id="cannot be read"),
        pytest.param(psutil.NoSuchProcess(0), False, id="just exited"),
    ],
)
def test_a_worker_whose_state_is_not_known(
    make_pool, stalls, monkeypatch, error, killed
):
    def fail(process):
        raise error

    pool = make_pool(stalls, max_tasks_per_child=1, worker_stop_timeout=0.5)
    with monkeypatch.context() as patch:
        patch.setattr(psutil.Process, "status", fail)
        worker = run(pool)
        wait_until(stalls.pids)
        time.sleep(1)
    assert gone(worker) is killed
    assert timeouts(pool) == killed


def test_a_worker_that_was_gone_before_it_was_known(make_pool, stalls, monkeypatch):
    def fail(process, pid=None):
        raise psutil.NoSuchProcess(pid)

    before = set(threading.enumerate())
    with monkeypatch.context() as patch:
        patch.setattr(psutil.Process, "__init__", fail)
        pool = make_pool(stalls, worker_stop_timeout=0.5)
    wait_for_idle(pool, 1)
    pool.clear_workers()  # Nothing is known of this one, so it has no limit.
    worker = run(pool)
    time.sleep(1)
    wait_for_idle(pool, 1)
    pool.clear_workers()
    wait_until(lambda: gone(worker))
    assert timeouts(pool) == 1
    stalls.release()
    pool.shutdown()
    wait_until(lambda: not set(threading.enumerate()) - before)


def test_a_worker_that_has_stopped_is_not_signalled(make_pool, monkeypatch):
    signalled = []
    kill = os.kill

    def record(pid, sig):
        if sig == signal.SIGKILL:
            signalled.append(pid)
        return kill(pid, sig)

    monkeypatch.setattr(os, "kill", record)
    pool = make_pool(max_tasks_per_child=1, worker_stop_timeout=1)
    workers = [run(pool) for _ in range(3)]
    wait_until(lambda: all(gone(pid) for pid in workers))
    time.sleep(1.5)  # Their limits pass.
    assert signalled == []
    assert timeouts(pool) == 0


def test_a_process_that_has_the_pid_of_a_worker_is_not_signalled(
    make_pool, stalls, monkeypatch
):
    pool = make_pool(stalls, max_tasks_per_child=1, worker_stop_timeout=1)
    worker = run(pool)
    wait_until(stalls.pids)
    # psutil says so when the pid belongs to a process that started later.
    running = psutil.Process.is_running
    monkeypatch.setattr(
        psutil.Process, "is_running", lambda p: p.pid != worker and running(p)
    )
    time.sleep(2)
    assert not gone(worker)
    assert timeouts(pool) == 0


def test_a_pool_that_cannot_keep_to_the_limit_is_not_made(monkeypatch):
    start = threading.Thread.start
    started = []

    def refuse_second(thread):
        started.append(thread)
        if len(started) == 2:
            raise RuntimeError("thread could not start")
        return start(thread)

    def children():
        return {p.pid for p in psutil.Process().children(recursive=True)}

    before = children()
    monkeypatch.setattr(threading.Thread, "start", refuse_second)
    with pytest.raises(RuntimeError, match="could not start"):
        Deadpool(max_workers=1, worker_stop_timeout=1)
    assert len(started) == 2
    assert not started[0].is_alive()
    # The process that starts the others can stay.
    wait_until(lambda: len([p for p in children() - before if not gone(p)]) <= 2)
