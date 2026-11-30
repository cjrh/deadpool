"""The opt-in idle timer: ``Deadpool(idle_timeout=...)``.

Pool tests poll with a deadline instead of sleeping for an expiry.
"""

import math
import os
import queue
import threading
import time

import pytest

import deadpool
from deadpool._pool import _IdleStack


class FakeWorker:
    def __init__(self, tasks_ran=0):
        self.tasks_ran_counter = tasks_ran


def wait_until(predicate, timeout=20):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not met before the deadline"
        time.sleep(0.02)


def idle(pool):
    return pool.get_statistics()["worker_processes_idle"]


def stopped(pool):
    return pool.get_statistics()["worker_processes_stopped_idle"]


def pid():
    return os.getpid()


def hold(seconds):
    time.sleep(seconds)
    return os.getpid()


# -- The option ---------------------------------------------------------------


@pytest.mark.parametrize("bad", [0, -1, math.nan, math.inf])
def test_refuses_a_timeout_that_is_not_finite_and_positive(bad):
    with pytest.raises(ValueError, match="idle_timeout"):
        deadpool.Deadpool(max_workers=2, min_workers=1, idle_timeout=bad)


@pytest.mark.parametrize("bad", [0, -1, 3])
def test_refuses_a_minimum_outside_the_pool_only_with_a_timeout(bad):
    with pytest.raises(ValueError, match="min_workers"):
        deadpool.Deadpool(max_workers=2, min_workers=bad, idle_timeout=1)


def test_the_default_starts_no_timer_and_changes_nothing():
    with deadpool.Deadpool(max_workers=2, min_workers=1) as pool:
        assert "deadpool.idle" not in {t.name for t in threading.enumerate()}
        assert "worker_processes_stopped_idle" not in pool.get_statistics()
        assert "idle_sweep_errors" not in pool.get_statistics()
        # First in, first out, as before.
        assert type(pool.workers).__name__ == "SimpleQueue"


def test_a_timeout_without_a_minimum_starts_no_timer():
    with deadpool.Deadpool(max_workers=2, idle_timeout=0.2):
        assert "deadpool.idle" not in {t.name for t in threading.enumerate()}


# -- The order ----------------------------------------------------------------


def test_the_stack_hands_out_the_most_recently_used_worker():
    stack = _IdleStack()
    first, second, third = (FakeWorker(1), FakeWorker(1), FakeWorker(1))
    for worker in (first, second, third):
        stack.put(worker)
    assert [stack.get_nowait() for _ in range(3)] == [third, second, first]


def test_a_worker_that_has_run_nothing_waits_at_the_back():
    stack = _IdleStack()
    used, new = FakeWorker(1), FakeWorker(0)
    stack.put(used)
    stack.put(new)
    assert stack.get_nowait() is used
    assert stack.get_nowait() is new


def test_get_waits_for_a_worker_and_get_nowait_does_not():
    stack = _IdleStack()
    with pytest.raises(queue.Empty):
        stack.get_nowait()
    got = []
    waiting = threading.Thread(target=lambda: got.append(stack.get()), daemon=True)
    waiting.start()
    waiting.join(timeout=0.2)
    assert waiting.is_alive()
    worker = FakeWorker(1)
    stack.put(worker)
    waiting.join(timeout=5)
    assert got == [worker]
    assert stack.empty() and stack.qsize() == 0


def test_remove_says_whether_the_worker_was_still_there():
    stack = _IdleStack()
    here, gone = FakeWorker(1), FakeWorker(1)
    stack.put(here)
    assert not stack.remove(gone)
    assert stack.remove(here)
    assert stack.empty()


# -- The pool -----------------------------------------------------------------


def test_a_quiet_pool_reaches_its_minimum():
    with deadpool.Deadpool(max_workers=4, min_workers=2, idle_timeout=0.3) as pool:
        wait_until(lambda: idle(pool) == 2)
        assert stopped(pool) == 2
        time.sleep(0.9)  # three more timeouts
        assert idle(pool) == 2
        assert stopped(pool) == 2


def test_a_task_returning_does_not_stop_a_worker_before_the_timeout():
    """Without the option a returning worker stops at once when the pool is above
    its minimum and the backlog is empty."""
    with deadpool.Deadpool(max_workers=2, min_workers=1, idle_timeout=30) as pool:
        pids = {f.result() for f in [pool.submit(hold, 0.2), pool.submit(hold, 0.2)]}
        assert len(pids) == 2
        wait_until(lambda: idle(pool) == 2)


def test_light_load_lets_the_unused_workers_age_out():
    """One task at a time reuses the same worker, so the others go idle for
    good. First in, first out would keep touching every one of them."""
    with deadpool.Deadpool(max_workers=3, min_workers=1, idle_timeout=1.0) as pool:
        pids = []
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            pids.append(pool.submit(pid).result())
            time.sleep(0.2)
        assert idle(pool) == 1
        assert len(set(pids)) == 1


def test_a_worker_that_has_not_expired_is_left_alone():
    with deadpool.Deadpool(max_workers=2, min_workers=1, idle_timeout=600) as pool:
        pool._stop_one_idle_worker()
        assert idle(pool) == 2
        assert stopped(pool) == 0


def test_a_worker_taken_by_a_task_survives_its_expiry():
    """Both workers have expired; a task takes one. The timer takes the other."""
    with deadpool.Deadpool(max_workers=2, min_workers=1, idle_timeout=600) as pool:
        pool.idle_timeout = 0
        taken = pool.get_process()
        claimed = pool._claim_expired_worker()
        assert claimed is not None and claimed is not taken
        assert taken.is_alive()
        assert pool._claim_expired_worker() is None  # one busy: at the minimum
        claimed.shutdown(wait=False)
        pool.done_with_process(taken)


def test_the_timer_does_not_strand_a_task_that_counted_the_worker_it_takes():
    """A task counts the only idle worker and so starts none. The timer must not
    take that worker before the task does."""

    class TimerRunsAfterFirstCount:
        def __init__(self, queue, timer):
            self._queue, self._timer = queue, timer

        def __getattr__(self, name):
            return getattr(self._queue, name)

        def qsize(self):
            size = self._queue.qsize()
            timer, self._timer = self._timer, None
            if timer is not None:
                timer()
            return size

    with deadpool.Deadpool(max_workers=3, min_workers=1, idle_timeout=600) as pool:
        busy = [pool.get_process(), pool.get_process()]
        pool.idle_timeout = 0  # the third, idle, has expired: 3 workers, minimum 1
        threads = []

        def timer_runs():
            threads.append(threading.Thread(target=pool._stop_one_idle_worker))
            threads[0].start()
            # Finishes at once if it can; waits for the lock otherwise.
            threads[0].join(timeout=0.5)

        real_queue = pool.workers
        pool.workers = TimerRunsAfterFirstCount(real_queue, timer_runs)
        future = pool.submit(pid)
        try:
            assert future.result(timeout=5) > 0
        finally:
            if not future.done():
                pool.add_worker_to_pool()  # let a stranded task finish
            threads[0].join(timeout=10)
            pool.workers = real_queue
            for worker in busy:
                pool.done_with_process(worker)


def test_busy_workers_count_toward_the_minimum():
    with deadpool.Deadpool(max_workers=3, min_workers=2, idle_timeout=0.3) as pool:
        running = pool.submit(hold, 2.0)
        wait_until(lambda: idle(pool) == 1)
        assert pool.get_statistics()["worker_processes_busy"] == 1
        time.sleep(0.6)
        assert idle(pool) == 1
        running.result()


def test_lowering_the_minimum_is_seen_by_the_next_check():
    with deadpool.Deadpool(max_workers=3, min_workers=2, idle_timeout=0.3) as pool:
        wait_until(lambda: idle(pool) == 2)
        pool.min_workers = 1
        wait_until(lambda: idle(pool) == 1)


def test_a_used_worker_goes_before_one_that_has_run_nothing():
    """Of two expired workers, it is the used one that holds a task's memory."""
    with deadpool.Deadpool(max_workers=2, min_workers=1, idle_timeout=600) as pool:
        used = pool.submit(pid).result()
        wait_until(lambda: idle(pool) == 2)
        pool.idle_timeout = 0  # both have now expired
        pool._stop_one_idle_worker()
        assert [w.pid for _, w in pool.workers.snapshot()] != [used]
        assert idle(pool) == 1


def test_one_worker_is_stopping_at_a_time():
    """Nothing else is stopped while the last one stopped is still exiting."""
    with deadpool.Deadpool(
        max_workers=3,
        min_workers=1,
        idle_timeout=0.3,
        finalizer=time.sleep,
        finalargs=(1.0,),
    ) as pool:
        wait_until(lambda: stopped(pool) == 1)
        time.sleep(0.6)  # two timeouts; the first is still in its finalizer
        assert stopped(pool) == 1
        wait_until(lambda: stopped(pool) == 2)


def test_grows_back_under_load_and_shrinks_again():
    with deadpool.Deadpool(max_workers=3, min_workers=1, idle_timeout=0.4) as pool:
        wait_until(lambda: idle(pool) == 1)
        futures = [pool.submit(hold, 0.3) for _ in range(3)]
        assert len({f.result() for f in futures}) == 3
        wait_until(lambda: idle(pool) == 1)


def test_a_failing_check_is_counted_and_the_timer_carries_on(monkeypatch):
    with deadpool.Deadpool(max_workers=2, min_workers=1, idle_timeout=0.3) as pool:
        real = pool.workers.snapshot
        calls = []

        def fail_once():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")
            return real()

        monkeypatch.setattr(pool.workers, "snapshot", fail_once)
        wait_until(lambda: idle(pool) == 1)
        assert pool.get_statistics()["idle_sweep_errors"] == 1


def test_a_worker_that_cannot_be_told_to_stop_is_killed(monkeypatch):
    with deadpool.Deadpool(max_workers=2, min_workers=1, idle_timeout=0.3) as pool:
        victims = []

        def refuse(wait=True):
            raise OSError("pipe broken")

        for _, worker in pool.workers.snapshot():
            victims.append(worker)
            monkeypatch.setattr(worker, "shutdown", refuse)
        wait_until(lambda: not all(w.is_alive() for w in victims))
        wait_until(lambda: pool.get_statistics()["idle_sweep_errors"] == 1)
        assert idle(pool) == 1
        monkeypatch.undo()


def test_shutdown_stops_the_timer():
    pool = deadpool.Deadpool(max_workers=3, min_workers=1, idle_timeout=0.2)
    pool.shutdown()
    wait_until(lambda: "deadpool.idle" not in {t.name for t in threading.enumerate()})


def test_nothing_is_claimed_once_the_pool_is_shutting_down():
    with deadpool.Deadpool(max_workers=2, min_workers=1, idle_timeout=600) as pool:
        pool.idle_timeout = 0
        pool._stop_timer.set()
        assert pool._claim_expired_worker() is None
        assert idle(pool) == 2
        pool._stop_timer.clear()


def test_counters_can_be_reset():
    with deadpool.Deadpool(max_workers=2, min_workers=1, idle_timeout=0.2) as pool:
        wait_until(lambda: stopped(pool) == 1)
        pool._statistics.reset_counters()
        assert stopped(pool) == 0
