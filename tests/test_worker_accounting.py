"""Deterministic tests for races in how the pool counts its workers.

Each test forces the interleaving it is about, so none relies on timing to
trigger. The timeouts only bound how long a broken version can hang.
"""

import threading

import deadpool


class _Hooked:
    """The idle queue, with a callback around its first ``qsize`` call."""

    def __init__(self, queue, before=None, after=None):
        self._queue = queue
        self._before, self._after = before, after

    def __getattr__(self, name):
        return getattr(self._queue, name)

    def qsize(self):
        before, self._before = self._before, None
        after, self._after = self._after, None
        if before is not None:
            before()
        size = self._queue.qsize()
        if after is not None:
            after()
        return size


def _run(fn):
    thread = threading.Thread(target=fn, daemon=True)
    thread.start()
    return thread


def test_workers_returned_together_keep_the_minimum():
    """Two workers come back at once in a pool already at its minimum. Counting
    the second one as both busy and idle would stop the first."""
    with deadpool.Deadpool(max_workers=2, min_workers=2) as pool:
        first, second = pool.get_process(), pool.get_process()

        returning = []

        def second_returns():
            returning.append(_run(lambda: pool.done_with_process(second)))
            # Finishes at once if it can; waits for the lock otherwise.
            returning[0].join(timeout=0.5)

        real_queue = pool.workers
        pool.workers = _Hooked(real_queue, before=second_returns)
        pool.done_with_process(first)
        returning[0].join(timeout=10)
        pool.workers = real_queue
        assert not returning[0].is_alive()
        stats = pool.get_statistics()
        assert stats["worker_processes_busy"] == 0
        assert stats["worker_processes_idle"] == 2
        assert first.is_alive() and second.is_alive()


def test_a_started_worker_goes_to_the_task_it_was_started_for():
    """Two tasks find no idle worker in a pool with room for two more. Each gets
    a worker; the second must not take the one started for the first."""
    with deadpool.Deadpool(max_workers=3, min_workers=1) as pool:
        held = [pool.get_process() for _ in range(3)]
        for worker in held[1:]:
            pool.done_with_process(worker)  # above the minimum: stopped
        assert pool.workers.qsize() == 0

        got = []
        started = threading.Event()
        second_done = threading.Event()
        real_add = pool.add_worker_to_pool

        def add_then_let_the_second_task_run():
            real_add()
            if not started.is_set():
                started.set()
                # Broken: the second task takes this worker here. Fixed: it
                # cannot get in until the first task has taken its worker.
                second_done.wait(timeout=0.5)

        pool.add_worker_to_pool = add_then_let_the_second_task_run

        def second_task():
            started.wait()
            got.append(pool.get_process())
            second_done.set()

        second = _run(second_task)
        first = _run(lambda: got.append(pool.get_process()))
        first.join(timeout=10)
        second.join(timeout=10)
        stuck = first.is_alive() or second.is_alive()
        pool.add_worker_to_pool = real_add
        for worker in got:
            pool.done_with_process(worker)
        pool.done_with_process(held[0])
        assert not stuck
        assert len({id(w) for w in got}) == 2


def test_clear_workers_does_not_block_if_the_last_worker_is_taken():
    """A task can take the last idle worker between ``empty()`` and ``get()``."""

    class TakenAfterEmptyCheck:
        def __init__(self, queue):
            self._queue = queue

        def __getattr__(self, name):
            return getattr(self._queue, name)

        def empty(self):
            return False

    with deadpool.Deadpool(max_workers=1) as pool:
        worker = pool.get_process()
        real_queue = pool.workers
        pool.workers = TakenAfterEmptyCheck(real_queue)
        clearing = _run(pool.clear_workers)
        clearing.join(timeout=2)
        stuck = clearing.is_alive()
        pool.workers = real_queue
        pool.done_with_process(worker)
        assert not stuck


def test_clear_workers_between_the_count_and_the_take_does_not_strand_a_task():
    """``clear_workers`` takes the only idle worker just after a task counted it
    and so decided not to start one. The task must not be left waiting."""
    with deadpool.Deadpool(max_workers=1) as pool:
        clearing = []

        def clear_wins():
            clearing.append(_run(pool.clear_workers))
            # Finishes at once if it can; waits for the lock otherwise.
            clearing[0].join(timeout=0.5)

        real_queue = pool.workers
        pool.workers = _Hooked(real_queue, after=clear_wins)
        future = pool.submit(abs, -1)
        try:
            assert future.result(timeout=5) == 1
        finally:
            if not future.done():
                pool.add_worker_to_pool()  # let a stranded task finish
            clearing[0].join(timeout=10)
            pool.workers = real_queue


def test_a_direct_caller_waits_for_a_worker_when_every_one_is_busy():
    """``submit`` never gets here: it runs at most ``max_workers`` tasks. A caller
    of ``get_process`` beyond that waits for a worker to be returned, and does
    not start one."""
    with deadpool.Deadpool(max_workers=1) as pool:
        held = pool.get_process()
        got = []
        waiting = _run(lambda: got.append(pool.get_process()))
        waiting.join(timeout=0.5)
        assert waiting.is_alive() and got == []
        pool.done_with_process(held)
        waiting.join(timeout=10)
        assert got == [held]
        assert pool.get_statistics()["worker_processes_created"] == 1
        pool.done_with_process(held)
