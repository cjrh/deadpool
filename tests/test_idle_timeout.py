"""Idle-worker behavior as seen by callers of Deadpool."""

import concurrent.futures
import logging
import math
import multiprocessing
import os
import pickle
import threading
import time
from multiprocessing.connection import Connection
from pathlib import Path

import pytest

from deadpool import Deadpool
from deadpool._pool import WorkerProcess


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


def pause_waiting_checkout(monkeypatch, pool):
    waiting = threading.Event()
    gate = threading.Condition(pool._checkout_lock)
    released = False

    def wait(timeout=None):
        waiting.set()
        assert gate.wait_for(lambda: released, timeout=5)

    def resume():
        nonlocal released
        with gate:
            released = True
            gate.notify_all()

    monkeypatch.setattr(pool._return_finished, "wait", wait)
    return waiting, resume


def test_idle_timer_leaves_a_worker_for_a_waiting_task(monkeypatch):
    with Deadpool(max_workers=2, min_workers=2, idle_timeout=0.05) as pool:
        first, second = pool.get_process(), pool.get_process()
        waiting, resume = pause_waiting_checkout(monkeypatch, pool)
        future = pool.submit(os.getpid)
        try:
            assert waiting.wait(5)
            pool.done_with_process(first)
            pool.min_workers = 1
            time.sleep(0.3)
            resume()
            assert future.result(timeout=2) == first.pid
        finally:
            resume()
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


def use_every_worker(pool, count, tmp_path):
    """Run a task on each of ``count`` workers; their pids."""
    release = tmp_path / f"release-{count}"
    held = [pool.submit(hold_until, release) for _ in range(count)]
    wait_until(lambda: pool.get_statistics()["worker_processes_busy"] == count)
    release.touch()
    pids = {f.result(timeout=5) for f in held}
    wait_for_idle(pool, pool.pool_size)
    assert len(pids) == count
    return pids


def stopped(pool):
    return pool.get_statistics()["worker_processes_stopped_idle"]


def live_pids(pool):
    return {w.pid for w in list(pool.existing_workers) if w.is_alive()}


def test_refresh_replaces_a_used_worker_at_the_minimum():
    with Deadpool(
        max_workers=2, min_workers=2, idle_timeout=0.3, refresh_idle_workers=True
    ) as pool:
        used = pool.submit(os.getpid).result(timeout=5)
        wait_until(lambda: stopped(pool) == 1)
        wait_until(lambda: used not in live_pids(pool))
        wait_for_idle(pool, 2)
        # Neither the new worker nor the older one that has run nothing goes.
        time.sleep(1.2)  # Four timeouts.
        stats = pool.get_statistics()
        assert stats["worker_processes_stopped_idle"] == 1
        assert stats["worker_processes_created"] == 3
        assert stats["worker_processes_idle"] == 2
        assert stats["idle_sweep_errors"] == 0


@pytest.mark.parametrize(
    "options",
    [{"idle_timeout": 0.3}, {"idle_timeout": 4, "refresh_idle_workers": True}],
    ids=["by default", "before the timeout"],
)
def test_a_used_worker_stays_at_the_minimum(options):
    with Deadpool(max_workers=1, min_workers=1, **options) as pool:
        used = pool.submit(os.getpid).result(timeout=5)
        time.sleep(2.5)  # Checks run, at least two of them.
        assert stopped(pool) == 0
        assert pool.submit(os.getpid).result(timeout=5) == used


def test_refresh_without_a_minimum_or_a_timeout_has_no_effect():
    for options in ({"min_workers": 2}, {"idle_timeout": 0.1}):
        with Deadpool(max_workers=2, refresh_idle_workers=True, **options) as pool:
            used = pool.submit(os.getpid).result(timeout=5)
            time.sleep(0.5)
            assert "worker_processes_stopped_idle" not in pool.get_statistics()
            assert used in live_pids(pool)


def test_the_pool_shrinks_before_it_refreshes(tmp_path):
    with Deadpool(
        max_workers=3, min_workers=1, idle_timeout=0.4, refresh_idle_workers=True
    ) as pool:
        used = use_every_worker(pool, 3, tmp_path)
        wait_until(lambda: not used & live_pids(pool))
        wait_for_idle(pool, 1)
        time.sleep(0.8)
        # Two stopped and the last one replaced: one new worker, not three.
        stats = pool.get_statistics()
        assert stats["worker_processes_stopped_idle"] == 3
        assert stats["worker_processes_created"] == 4


def test_refresh_keeps_the_worker_if_the_new_one_cannot_start(monkeypatch):
    with Deadpool(
        max_workers=1, min_workers=1, idle_timeout=0.3, refresh_idle_workers=True
    ) as pool:
        used = pool.submit(os.getpid).result(timeout=5)

        def cannot_start():
            raise OSError("cannot start a worker")

        with monkeypatch.context() as patch:
            patch.setattr(pool, "add_worker_to_pool", cannot_start)
            wait_until(lambda: pool.get_statistics()["idle_sweep_errors"] == 2)
            assert stopped(pool) == 0
            assert live_pids(pool) == {used}
        wait_until(lambda: used not in live_pids(pool))
        assert pool.submit(os.getpid).result(timeout=5) != used


def test_a_task_does_not_get_the_worker_being_refreshed(monkeypatch):
    with Deadpool(
        max_workers=1, min_workers=1, idle_timeout=0.3, refresh_idle_workers=True
    ) as pool:
        starting, resume = threading.Event(), threading.Event()
        add = pool.add_worker_to_pool

        def add_when_resumed():
            starting.set()
            assert resume.wait(5)
            add()

        used = pool.submit(os.getpid).result(timeout=5)
        monkeypatch.setattr(pool, "add_worker_to_pool", add_when_resumed)
        try:
            assert starting.wait(5)
            future = pool.submit(os.getpid)
            time.sleep(0.3)
            assert not future.done()  # It waits for the worker being started.
        finally:
            resume.set()
        assert future.result(timeout=5) != used
        assert stopped(pool) == 1


def test_refresh_leaves_a_worker_for_a_waiting_checkout(monkeypatch, tmp_path):
    with Deadpool(
        max_workers=2, min_workers=2, idle_timeout=0.3, refresh_idle_workers=True
    ) as pool:
        use_every_worker(pool, 2, tmp_path)
        first, second = pool.get_process(), pool.get_process()
        waiting, resume = pause_waiting_checkout(monkeypatch, pool)
        future = pool.submit(os.getpid)
        try:
            assert waiting.wait(5)
            pool.done_with_process(first)
            time.sleep(1.0)  # First has expired.
            assert stopped(pool) == 0
            resume()
            assert future.result(timeout=5) == first.pid
        finally:
            resume()
            pool.done_with_process(second)


def fail_to_load():
    raise ValueError("cannot be loaded")


class CannotBeLoaded:
    def __reduce__(self):
        return fail_to_load, ()


def note_pid_and_return_what_cannot_be_loaded(path):
    path.write_text(str(os.getpid()))
    return CannotBeLoaded()


def test_refresh_replaces_a_worker_whose_result_could_not_be_loaded(tmp_path):
    noted = tmp_path / "pid"
    with Deadpool(
        max_workers=1, min_workers=1, idle_timeout=0.3, refresh_idle_workers=True
    ) as pool:
        future = pool.submit(note_pid_and_return_what_cannot_be_loaded, noted)
        with pytest.raises(ValueError, match="cannot be loaded"):
            future.result(timeout=5)
        used = int(noted.read_text())
        wait_until(lambda: used not in live_pids(pool))
        assert pool.submit(os.getpid).result(timeout=5) != used


def pause_the_first_return(monkeypatch):
    """Hold the first worker that is given back, after it has left the busy ones
    and before it is idle again. Returns (returning, resume)."""
    returning, resume = threading.Event(), threading.Event()

    def pause(worker):
        if not returning.is_set():
            returning.set()
            assert resume.wait(10)
        return 0

    monkeypatch.setattr(WorkerProcess, "get_rss_bytes", pause)
    return returning, resume


def waiting_checkouts(pool):
    with pool._checkout_lock:
        return pool._waiting_checkouts


def free_stuck_checkouts(pool, *futures):
    """Give each checkout that a broken pool left waiting a worker of its own, so
    that shutdown does not wait for its task forever."""
    for future in futures:
        if future is not None and not future.done():
            pool.add_worker_to_pool()
            with pool._return_finished:
                pool._return_finished.notify_all()
            concurrent.futures.wait([future], timeout=10)


def test_refresh_waits_for_a_worker_that_is_being_returned(monkeypatch, tmp_path):
    returning, resume = pause_the_first_return(monkeypatch)
    with Deadpool(
        max_workers=2,
        min_workers=1,
        idle_timeout=1,
        refresh_idle_workers=True,
        max_worker_memory_bytes=10**12,
    ) as pool:
        releases = [tmp_path / "returned", tmp_path / "expired"]
        try:
            held = [pool.submit(hold_until, release) for release in releases]
            wait_until(lambda: pool.get_statistics()["worker_processes_busy"] == 2)
            # The first is out of the busy workers and not among the idle ones.
            releases[0].touch()
            assert returning.wait(5)
            releases[1].touch()
            expired = held[1].result(timeout=5)
            time.sleep(2)  # The second expires, and checks run after it has.
            stats = pool.get_statistics()
            assert stats["worker_processes_created"] == 2
            assert stats["worker_processes_stopped_idle"] == 0
        finally:
            for release in releases:
                release.touch()
            resume.set()
        # With the first one back, the pool can shrink instead.
        wait_until(lambda: stopped(pool) == 1)
        assert pool.get_statistics()["worker_processes_created"] == 2
        wait_until(lambda: expired not in live_pids(pool))


def test_refresh_goes_on_after_a_worker_could_not_be_returned(monkeypatch):
    def fail(worker):
        raise OSError("cannot read its memory")

    with Deadpool(
        max_workers=1,
        min_workers=1,
        idle_timeout=0.3,
        refresh_idle_workers=True,
        max_worker_memory_bytes=10**12,
    ) as pool:
        lost = pool.get_process()
        with monkeypatch.context() as patch:
            patch.setattr(WorkerProcess, "get_rss_bytes", fail)
            with pytest.raises(OSError, match="cannot read its memory"):
                pool.done_with_process(lost)
        lost.shutdown()
        used = pool.submit(os.getpid).result(timeout=5)
        wait_until(lambda: used not in live_pids(pool))
        assert pool.submit(os.getpid).result(timeout=5) != used


def test_the_timer_goes_on_when_a_failure_cannot_be_logged(monkeypatch):
    failures = []

    class FailsOnce(logging.Handler):
        def handle(self, record):
            if record.levelno >= logging.ERROR and len(failures) == 1:
                failures.append("log")
                raise RuntimeError("cannot log")

    logger, handler = logging.getLogger("deadpool"), FailsOnce()
    logger.addHandler(handler)
    try:
        with Deadpool(
            max_workers=1, min_workers=1, idle_timeout=0.3, refresh_idle_workers=True
        ) as pool:
            used = pool.submit(os.getpid).result(timeout=5)
            add = pool.add_worker_to_pool

            def fail_once():
                if not failures:
                    failures.append("start")
                    raise OSError("cannot start a worker")
                add()

            monkeypatch.setattr(pool, "add_worker_to_pool", fail_once)
            wait_until(lambda: used not in live_pids(pool))
            assert failures == ["start", "log"]
            assert pool.get_statistics()["idle_sweep_errors"] == 1
            assert pool.submit(os.getpid).result(timeout=5) != used
    finally:
        logger.removeHandler(handler)


def test_a_task_waits_for_a_worker_being_returned(monkeypatch):
    # Only the return ends the wait.
    monkeypatch.setattr("deadpool._pool._WORKER_REUSE_GRACE", 60)
    with Deadpool(
        max_workers=2, min_workers=1, idle_timeout=0.3, max_worker_memory_bytes=10**12
    ) as pool:
        wait_until(lambda: stopped(pool) == 1)
        returning, resume = pause_the_first_return(monkeypatch)
        first = pool.submit(os.getpid).result(timeout=5)
        assert returning.wait(5)
        second = pool.submit(os.getpid)
        try:
            wait_until(lambda: waiting_checkouts(pool) == 1)
            created = pool.get_statistics()["worker_processes_created"]
            resume.set()
            assert second.result(timeout=5) == first
        finally:
            resume.set()
            free_stuck_checkouts(pool, second)
        assert created == 2  # Both at the start, none since.


def test_a_second_waiting_task_starts_a_worker(monkeypatch):
    """The returning worker goes to the task already waiting for it."""
    with Deadpool(
        max_workers=3, min_workers=1, idle_timeout=0.3, max_worker_memory_bytes=10**12
    ) as pool:
        wait_until(lambda: stopped(pool) == 2)
        returning, resume = pause_the_first_return(monkeypatch)
        waiting = third = None
        try:
            pool.submit(os.getpid).result(timeout=5)
            assert returning.wait(5)
            waiting = pool.submit(os.getpid)
            wait_until(lambda: waiting_checkouts(pool) == 1)
            # It would wait for the held worker too, and time out.
            third = pool.submit(os.getpid)
            third.result(timeout=5)
            assert pool.get_statistics()["worker_processes_created"] == 4
        finally:
            resume.set()
            free_stuck_checkouts(pool, third)
        try:
            waiting.result(timeout=5)
        finally:
            free_stuck_checkouts(pool, waiting)


# The failed return is raised in the thread that ran the first task.
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_task_waiting_for_a_return_that_fails_starts_a_worker(monkeypatch):
    """The worker it waited for is lost, so it needs another."""
    # Only the return ends the wait.
    monkeypatch.setattr("deadpool._pool._WORKER_REUSE_GRACE", 60)
    returning, resume = threading.Event(), threading.Event()

    def pause_then_fail(worker):
        if not returning.is_set():
            returning.set()
            assert resume.wait(10)
            raise OSError("cannot read its memory")
        return 0

    with Deadpool(
        max_workers=2, min_workers=1, idle_timeout=0.3, max_worker_memory_bytes=10**12
    ) as pool:
        wait_until(lambda: stopped(pool) == 1)
        monkeypatch.setattr(WorkerProcess, "get_rss_bytes", pause_then_fail)
        first = waiting = None
        try:
            first = pool.submit(os.getpid).result(timeout=5)
            assert returning.wait(5)
            waiting = pool.submit(os.getpid)
            wait_until(lambda: waiting_checkouts(pool) == 1)
            resume.set()
            assert waiting.result(timeout=5) != first
        finally:
            resume.set()
            free_stuck_checkouts(pool, waiting)
            for worker in list(pool.existing_workers):
                if worker.pid == first:
                    worker.shutdown()


def note_and_hold(started, release):
    started.touch()
    return hold_until(release)


def test_a_task_does_not_wait_for_a_returned_worker_another_task_took(
    monkeypatch, tmp_path
):
    """The return ends with its worker busy again, so the waiting task starts one."""
    # Only the return ends the wait.
    monkeypatch.setattr("deadpool._pool._WORKER_REUSE_GRACE", 60)
    returned, resume = threading.Event(), threading.Event()
    started, release = tmp_path / "started", tmp_path / "release"
    with Deadpool(max_workers=3, min_workers=1, idle_timeout=0.3) as pool:
        wait_until(lambda: stopped(pool) == 2)
        put = pool.workers.put

        def pause_after_the_first(worker):
            put(worker)
            if not returned.is_set():
                returned.set()
                assert resume.wait(10)

        monkeypatch.setattr(pool.workers, "put", pause_after_the_first)
        held = short = None
        try:
            pool.submit(os.getpid).result(timeout=5)
            assert returned.wait(5)  # Idle again, but still counted as returning.
            held = pool.submit(note_and_hold, started, release)
            wait_until(started.exists)
            short = pool.submit(os.getpid)
            wait_until(lambda: waiting_checkouts(pool) == 1)
            resume.set()
            short.result(timeout=5)  # While the other task still holds the worker.
        finally:
            resume.set()
            release.touch()
            if held is not None:
                held.result(timeout=10)
            free_stuck_checkouts(pool, short)


def test_without_the_timer_a_task_does_not_wait_for_a_worker_being_returned(
    monkeypatch, tmp_path
):
    """There a returning worker can be stopped and not replaced, as this one is."""
    # So that a wait would last past the test's own timeout.
    monkeypatch.setattr("deadpool._pool._WORKER_REUSE_GRACE", 60)
    release = tmp_path / "release"
    with Deadpool(max_workers=3, min_workers=1) as pool:
        started = tmp_path / "started"
        busy = pool.submit(note_and_hold, started, release)
        wait_until(started.exists)
        for _ in range(2):  # Synchronously return the two remaining idle workers.
            pool.done_with_process(pool.get_process())
        assert pool.workers.empty()
        returning, resume = threading.Event(), threading.Event()
        backlog = pool.submitted_jobs.qsize

        def pause_the_first(*args):
            # The first read of the backlog is by the worker that is given back.
            if not returning.is_set():
                returning.set()
                assert resume.wait(10)
            return backlog(*args)

        pool.submitted_jobs.qsize = pause_the_first
        given_back = after = None
        try:
            given_back = pool.submit(os.getpid)
            assert returning.wait(5)
            # It would wait for that worker, which is stopped, and time out.
            after = pool.submit(os.getpid)
            after.result(timeout=5)
        finally:
            resume.set()
            release.touch()
            free_stuck_checkouts(pool, after, given_back)
        busy.result(timeout=5)


def test_stalled_rss_log_allows_another_worker():
    app_lock = threading.Lock()
    logging_rss = threading.Event()

    class ContextHandler(logging.Handler):
        def emit(self, record):
            if "bytes of RSS memory" in record.getMessage():
                logging_rss.set()
                with app_lock:
                    pass  # Collect application context for this record.

    log = logging.getLogger("deadpool")
    handler, old_level = ContextHandler(), log.level
    with Deadpool(
        max_workers=2, min_workers=1, idle_timeout=0.1, max_worker_memory_bytes=10**12
    ) as pool:
        wait_until(lambda: stopped(pool) == 1)
        log.addHandler(handler)
        log.setLevel(logging.DEBUG)
        try:
            with app_lock:
                first = pool.submit(os.getpid).result(timeout=5)
                assert logging_rss.wait(5)
                assert pool.submit(os.getpid).result(timeout=5) != first
        finally:
            log.removeHandler(handler)
            log.setLevel(old_level)


@pytest.mark.parametrize(
    "wait, cancel", [(True, False), (True, True), (False, False), (False, True)]
)
def test_shutdown_wakes_checkout_before_worker_returns(
    monkeypatch, tmp_path, wait, cancel
):
    # The outcome must come from shutdown, even with no grace expiry or return.
    monkeypatch.setattr("deadpool._pool._WORKER_REUSE_GRACE", 60, raising=False)
    hard_stop = not wait and cancel
    with Deadpool(
        max_workers=2, min_workers=1, idle_timeout=0.1, max_worker_memory_bytes=10**12
    ) as pool:
        wait_until(lambda: stopped(pool) == 1)
        returning, resume = pause_the_first_return(monkeypatch)
        started, release = tmp_path / "started", tmp_path / "release"
        pool.submit(os.getpid).result(timeout=5)
        assert returning.wait(5)
        future = pool.submit(note_and_hold, started, release)
        closing = threading.Thread(
            target=pool.shutdown, kwargs={"wait": wait, "cancel_futures": cancel}
        )
        try:
            wait_until(lambda: waiting_checkouts(pool) == 1)
            closing.start()
            if hard_stop:
                wait_until(future.cancelled)
            else:
                wait_until(started.exists)
        finally:
            resume.set()
            release.touch()
            free_stuck_checkouts(pool, future)
            if closing.ident is not None:
                closing.join(10)
        assert not closing.is_alive()
        assert started.exists() == (not hard_stop)


def test_hard_shutdown_stops_a_claimed_worker_before_its_first_write(
    monkeypatch, tmp_path
):
    entered, resume = threading.Event(), threading.Event()
    send = WorkerProcess.submit_job
    assigned = []

    def delayed_send(worker, job):
        assigned.append(worker)
        entered.set()
        assert resume.wait(10)
        return send(worker, job)

    started = tmp_path / "started"
    with Deadpool(max_workers=1, min_workers=1, idle_timeout=1) as pool:
        monkeypatch.setattr(WorkerProcess, "submit_job", delayed_send)
        future = pool.submit(Path.touch, started)
        assert entered.wait(5) and future.pid is None
        closing = threading.Thread(
            target=pool.shutdown, kwargs={"wait": False, "cancel_futures": True}
        )
        closing.start()
        try:
            wait_until(future.cancelled)
            # Well within the pause, after which the worker could exit anyway.
            wait_until(lambda: not assigned[0].is_alive(), timeout=5)
        finally:
            resume.set()
            closing.join(10)
        assert not closing.is_alive()
        assert not started.exists()


def test_hard_shutdown_between_checkout_and_dispatch(monkeypatch, tmp_path):
    with Deadpool(max_workers=1, min_workers=1, idle_timeout=1) as pool:
        acquired, resume = threading.Event(), threading.Event()
        get = pool.get_process

        def pause_after_checkout():
            worker = get()
            acquired.set()
            assert resume.wait(10)
            return worker

        monkeypatch.setattr(pool, "get_process", pause_after_checkout)
        joining = threading.Event()
        join = pool.submitted_jobs.join

        def note_the_join():
            joining.set()
            join()

        monkeypatch.setattr(pool.submitted_jobs, "join", note_the_join)
        started = tmp_path / "started"
        future = pool.submit(Path.touch, started)
        assert acquired.wait(5)
        closing = threading.Thread(
            target=pool.shutdown, kwargs={"wait": False, "cancel_futures": True}
        )
        closing.start()
        try:
            # Past its cancellation pass, which cannot have seen this task.
            wait_until(joining.is_set)
        finally:
            resume.set()
            closing.join(10)
        assert not closing.is_alive()
        assert future.cancelled()
        assert not started.exists()


def test_hard_shutdown_cancels_a_task_waiting_at_capacity(tmp_path):
    """Nothing gives a worker back to the full pool, so only shutdown ends the wait."""
    with Deadpool(max_workers=1, min_workers=1, idle_timeout=1) as pool:
        held = pool.get_process()  # Not a task's, so shutdown does not stop it.
        started = tmp_path / "started"
        future = pool.submit(Path.touch, started)
        closing = threading.Thread(
            target=pool.shutdown, kwargs={"wait": False, "cancel_futures": True}
        )
        try:
            wait_until(lambda: waiting_checkouts(pool) == 1)
            closing.start()
            closing.join(5)
            assert not closing.is_alive()
            assert future.cancelled()
        finally:
            if closing.is_alive():
                pool.done_with_process(held)  # Frees a checkout left waiting.
            closing.join(10)
        assert not started.exists()


def test_stalled_return_at_capacity_does_not_start_a_worker(monkeypatch):
    with Deadpool(
        max_workers=2, min_workers=2, idle_timeout=1, max_worker_memory_bytes=10**12
    ) as pool:
        held = pool.get_process()
        returning, resume = pause_the_first_return(monkeypatch)
        first = pool.submit(os.getpid).result(timeout=5)
        try:
            assert returning.wait(5)
            later = pool.submit(os.getpid)
            wait_until(lambda: waiting_checkouts(pool) == 1)
            with pytest.raises(concurrent.futures.TimeoutError):
                later.result(timeout=0.5)
            assert pool.get_statistics()["worker_processes_created"] == 2
        finally:
            resume.set()
            pool.done_with_process(held)
        assert later.result(timeout=5) in (first, held.pid)


def test_direct_worker_add_wakes_checkout_at_capacity():
    with Deadpool(max_workers=1, min_workers=1, idle_timeout=60) as pool:
        held = pool.get_process()
        future = pool.submit(os.getpid)
        try:
            wait_until(lambda: waiting_checkouts(pool) == 1)
            pool.add_worker_to_pool()
            assert future.result(timeout=5) != held.pid
        finally:
            pool.done_with_process(held)
