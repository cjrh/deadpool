"""Idle-worker behavior as seen by callers of Deadpool."""

import math
import multiprocessing
import os
import pickle
import threading
import time
from multiprocessing.connection import Connection

import pytest

from deadpool import Deadpool


def wait_until(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for " + repr(predicate))
        time.sleep(0.01)


def wait_for_idle(pool, count):
    wait_until(lambda: pool.get_statistics()["worker_processes_idle"] == count)


def test_timer_start_failure_cleans_up_pool(monkeypatch):
    children = set(multiprocessing.active_children())
    threads = set(threading.enumerate())
    start = threading.Thread.start

    def fail_timer(thread):
        if thread.name == "deadpool.idle":
            raise RuntimeError("timer could not start")
        return start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_timer)
    with pytest.raises(RuntimeError, match="timer could not start"):
        Deadpool(max_workers=2, min_workers=1, idle_timeout=1)
    assert not set(multiprocessing.active_children()) - children
    assert not any(
        t.name == "deadpool.runner" for t in set(threading.enumerate()) - threads
    )


def test_pool_runs_next_task_after_dispatch_thread_fails(monkeypatch):
    pool = Deadpool(max_workers=1, min_workers=1, idle_timeout=1)

    def fail_start(thread):
        raise RuntimeError("task thread could not start")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", fail_start)
        with pytest.raises(RuntimeError, match="task thread could not start"):
            pool.submit(abs, -1).result(timeout=5)
    assert pool.submit(abs, -2).result(timeout=5) == 2
    pool.shutdown()


@pytest.mark.parametrize("bad", [0, -1, math.inf, math.nan])
def test_timeout_must_be_positive_and_finite(bad):
    with pytest.raises(ValueError, match="idle_timeout"):
        Deadpool(max_workers=2, min_workers=1, idle_timeout=bad)


@pytest.mark.parametrize("bad", [0, -1, 3])
def test_timeout_needs_a_valid_minimum(bad):
    with pytest.raises(ValueError, match="min_workers"):
        Deadpool(max_workers=2, min_workers=bad, idle_timeout=1)


@pytest.mark.parametrize("options", [{}, {"idle_timeout": 0.1}])
def test_pool_without_a_minimum_keeps_workers_and_rotates_tasks(options):
    with Deadpool(max_workers=2, **options) as pool:
        first = pool.submit(os.getpid).result(timeout=5)
        wait_for_idle(pool, 2)
        time.sleep(0.2)
        assert pool.submit(os.getpid).result(timeout=5) != first
        stats = pool.get_statistics()
        assert "worker_processes_stopped_idle" not in stats
        assert "idle_sweep_errors" not in stats


def test_minimum_without_timeout_still_shrinks_on_return():
    with Deadpool(max_workers=2, min_workers=1) as pool:
        pool.submit(os.getpid).result(timeout=5)
        wait_for_idle(pool, 1)
        assert "worker_processes_stopped_idle" not in pool.get_statistics()


def test_warm_worker_is_reused_and_survives_idle_expiry():
    with Deadpool(max_workers=3, min_workers=3, idle_timeout=0.3) as pool:
        warm = pool.submit(os.getpid).result(timeout=5)
        wait_for_idle(pool, 3)
        assert pool.submit(os.getpid).result(timeout=5) == warm
        wait_for_idle(pool, 3)
        time.sleep(0.5)  # All three are eligible by age, including the warm one.
        assert pool.get_statistics()["worker_processes_stopped_idle"] == 0
        pool.min_workers = 1
        wait_for_idle(pool, 1)
        assert pool.submit(os.getpid).result(timeout=5) == warm
        assert pool.get_statistics()["worker_processes_stopped_idle"] == 2


def hold_until(release):
    wait_until(release.exists)
    return os.getpid()


def test_returning_worker_remains_available_before_timeout():
    with Deadpool(max_workers=2, min_workers=1, idle_timeout=60) as pool:
        pool.submit(os.getpid).result(timeout=5)
        wait_for_idle(pool, 2)
        assert pool.get_statistics()["worker_processes_stopped_idle"] == 0


def test_busy_worker_counts_toward_the_minimum_and_pool_regrows(tmp_path):
    with Deadpool(max_workers=3, min_workers=2, idle_timeout=0.4) as pool:
        release = tmp_path / "release"
        running = pool.submit(hold_until, release)
        try:
            wait_for_idle(pool, 1)
            assert pool.get_statistics()["worker_processes_busy"] == 1
            # A busy worker and one idle worker already satisfy the minimum.
            time.sleep(0.55)
            assert pool.get_statistics()["worker_processes_stopped_idle"] == 1
            others = [pool.submit(hold_until, release) for _ in range(2)]
            wait_until(lambda: pool.get_statistics()["worker_processes_busy"] == 3)
        finally:
            release.touch()
        assert len({f.result(timeout=5) for f in [running, *others]}) == 3
        wait_until(lambda: pool.get_statistics()["worker_processes_stopped_idle"] == 2)
        wait_for_idle(pool, 2)
        assert pool.get_statistics()["worker_processes_created"] == 4


def test_idle_timer_leaves_a_worker_for_a_waiting_task(monkeypatch):
    with Deadpool(max_workers=2, min_workers=2, idle_timeout=0.05) as pool:
        first, second = pool.get_process(), pool.get_process()
        waiting, resume = threading.Event(), threading.Event()
        get = pool.workers.get

        def delayed_get(block=True, timeout=None):
            if block:
                waiting.set()
                assert resume.wait(5)
            return get(block, timeout)

        # Pause just the blocking checkout so the timer can run before it resumes.
        monkeypatch.setattr(pool.workers, "get", delayed_get)
        future = pool.submit(os.getpid)
        try:
            assert waiting.wait(5)
            pool.done_with_process(first)
            pool.min_workers = 1
            time.sleep(0.3)
            resume.set()
            assert future.result(timeout=2) == first.pid
        finally:
            resume.set()
            pool.done_with_process(second)


def hold_first_finalizer(started, release, another):
    try:
        started.touch(exist_ok=False)
    except FileExistsError:
        another.touch()
    else:
        wait_until(release.exists)


@pytest.mark.parametrize(
    "wait, close_first", [(True, False), (False, False), (True, True)]
)
def test_shutdown_during_idle_retirement(tmp_path, wait, close_first):
    started, release, another = (
        tmp_path / n for n in ("started", "release", "another")
    )
    with Deadpool(
        max_workers=3,
        min_workers=1,
        idle_timeout=0.2,
        finalizer=hold_first_finalizer,
        finalargs=(started, release, another),
    ) as pool:
        try:
            wait_until(started.exists)
            assert pool.submit(os.getpid).result(timeout=5) > 0
            time.sleep(0.3)  # The first finalizer still holds up the next retirement.
            assert pool.get_statistics()["worker_processes_stopped_idle"] == 1
            if close_first:
                pool.shutdown(wait=False)
            shutdown = threading.Thread(target=pool.shutdown, kwargs={"wait": wait})
            shutdown.start()
            wait_until(another.exists)
            shutdown.join(timeout=0.2 if wait else 5)
            assert shutdown.is_alive() == wait
        finally:
            release.touch()
        shutdown.join(timeout=5)
        assert not shutdown.is_alive()


def test_retirement_recovers_from_a_failed_stop(monkeypatch):
    # Fail a real shutdown message at the IPC boundary, once.
    send = Connection.send
    failed = False

    def fail_once(conn, message):
        nonlocal failed
        if message is None and not failed:
            failed = True
            raise OSError("stop message failed")
        return send(conn, message)

    with Deadpool(max_workers=3, min_workers=1, idle_timeout=0.3) as pool:
        monkeypatch.setattr(Connection, "send", fail_once)
        wait_for_idle(pool, 1)
        assert pool.get_statistics()["idle_sweep_errors"] == 1
        assert pool.submit(os.getpid).result(timeout=5) > 0


def start_when_released(gated, release):
    if gated.exists():
        wait_until(release.exists)


def test_task_does_not_wait_for_a_starting_worker_while_a_warm_one_is_idle(tmp_path):
    gated, release, started = (tmp_path / n for n in ("gated", "release", "started"))
    with Deadpool(
        max_workers=2,
        min_workers=2,
        idle_timeout=60,
        max_tasks_per_child=2,
        initializer=start_when_released,
        initargs=(gated, release),
    ) as pool:
        try:
            held = [pool.submit(hold_until, started) for _ in range(2)]
            wait_until(lambda: pool.get_statistics()["worker_processes_busy"] == 2)
            started.touch()
            both = {f.result(timeout=5) for f in held}
            wait_for_idle(pool, 2)
            # Workers started from now on do not finish starting.
            gated.touch()
            retired = pool.submit(os.getpid).result(timeout=5)
            wait_until(lambda: pool.get_statistics()["worker_processes_created"] == 3)
            wait_for_idle(pool, 2)
            warm = pool.submit(os.getpid).result(timeout=5)
            assert {warm} == both - {retired}
        finally:
            release.touch()


class FailsToPickleWhenReleased:
    def __init__(self):
        self.pickling = threading.Event()
        self.release = threading.Event()

    def __reduce__(self):
        self.pickling.set()
        assert self.release.wait(10)
        raise pickle.PicklingError("not sent")


def test_a_worker_whose_first_job_was_not_sent_waits_behind_a_warm_one(tmp_path):
    gated, release, finish = (tmp_path / n for n in ("gated", "release", "finish"))
    argument = FailsToPickleWhenReleased()
    with Deadpool(
        max_workers=2,
        min_workers=2,
        idle_timeout=60,
        initializer=start_when_released,
        initargs=(gated, release),
    ) as pool:
        try:
            warm = pool.submit(os.getpid).result(timeout=5)
            wait_for_idle(pool, 2)
            held = pool.submit(hold_until, finish)
            wait_until(lambda: pool.get_statistics()["worker_processes_busy"] == 1)
            # The other worker is replaced by one that does not finish starting.
            gated.touch()
            pool.clear_workers()
            not_sent = pool.submit(str, argument)
            assert argument.pickling.wait(5)
            finish.touch()
            assert held.result(timeout=5) == warm
            wait_for_idle(pool, 1)
            argument.release.set()
            with pytest.raises(pickle.PicklingError, match="not sent"):
                not_sent.result(timeout=5)
            wait_for_idle(pool, 2)
            assert pool.submit(os.getpid).result(timeout=5) == warm
        finally:
            argument.release.set()
            finish.touch()
            release.touch()


def raise_pid():
    raise ValueError(os.getpid())


def test_a_worker_whose_first_task_raised_is_handed_out_first():
    with Deadpool(max_workers=2, min_workers=2, idle_timeout=60) as pool:
        wait_for_idle(pool, 2)
        with pytest.raises(ValueError) as raised:
            pool.submit(raise_pid).result(timeout=5)
        wait_for_idle(pool, 2)
        pid = pool.submit(os.getpid).result(timeout=5)
        assert str(raised.value).split()[0] == str(pid)


def test_a_new_worker_waiting_behind_does_not_hide_an_expired_one():
    with Deadpool(max_workers=3, min_workers=3, idle_timeout=2) as pool:
        warm = pool.submit(os.getpid).result(timeout=5)
        wait_for_idle(pool, 3)
        time.sleep(2.2)  # All three have expired.
        pool.add_worker_to_pool()
        pool.min_workers = 1
        time.sleep(1.6)  # Long enough for three checks; the new one is not yet due.
        assert pool.get_statistics()["worker_processes_stopped_idle"] >= 2
        wait_for_idle(pool, 1)
        assert pool.submit(os.getpid).result(timeout=5) != warm
