import asyncio
import logging
import os
import pickle
import queue
import signal
import time
import multiprocessing as mp
import threading
from concurrent.futures import CancelledError, InvalidStateError, as_completed
from contextlib import contextmanager
from functools import partial

import pytest

import deadpool


@pytest.fixture()
def logging_initializer():
    return partial(logging.basicConfig, level=logging.DEBUG)


def f():
    return 123


def t(duration=10.0):
    time.sleep(duration)
    return duration


def f_err(exception_class, *args, **kwargs):
    raise exception_class(*args, **kwargs)


def test_cancel_all_futures():
    q = queue.Queue()
    futs = []
    for i in range(3):
        fut = deadpool.Future()
        futs.append(fut)
        pi = deadpool.PrioritizedItem(priority=0, item=(None, fut))
        q.put(pi)

    deadpool.cancel_all_futures_on_queue(q)

    for f in futs:
        assert f.cancelled()


@pytest.mark.parametrize("malloc_threshold", [None, 0, 1_000_000])
@pytest.mark.parametrize("daemon", [True, False])
@pytest.mark.parametrize("min_workers", [None, 10])
def test_simple(malloc_threshold, daemon, min_workers):
    with deadpool.Deadpool(
        malloc_trim_rss_memory_threshold_bytes=malloc_threshold,
        daemon=daemon,
        min_workers=min_workers,
        max_workers=10,
    ) as exe:
        fut = exe.submit(t, 0.05)
        result = fut.result()

        time.sleep(0.5)
        stats = exe.get_statistics()
        # To exercise the reset path
        exe._statistics.reset_counters()

    assert result == 0.05
    print(f"{stats=}")

    assert stats == {
        "tasks_received": 1,
        "tasks_launched": 1,
        "tasks_failed": 0,
        "worker_processes_created": 10,
        "max_workers_busy_concurrently": 1,
        "worker_processes_still_alive": 10,
        "worker_processes_idle": 10,
        "worker_processes_busy": 0,
    }

    # Outside the context manager, no new tasks
    # can be submitted.
    with pytest.raises(deadpool.PoolClosed):
        exe.submit(f)


def test_stats():
    with deadpool.Deadpool(
        min_workers=5,
        max_workers=10,
    ) as exe:
        futs = []
        for _ in range(6):
            futs.append(exe.submit(t, 0.05))

        results = [fut.result() for fut in deadpool.as_completed(futs)]
        time.sleep(0.5)
        stats = exe.get_statistics()

    assert results == [0.05] * 6
    print(f"{stats=}")
    assert stats == {
        "tasks_received": 6,
        "tasks_launched": 6,
        "tasks_failed": 0,
        "worker_processes_created": 10,
        # This is an important one.
        "max_workers_busy_concurrently": 6,
        "worker_processes_still_alive": 5,
        "worker_processes_idle": 5,
        "worker_processes_busy": 0,
    }


def test_stats_with_errors():
    with deadpool.Deadpool(
        min_workers=5,
        max_workers=10,
    ) as exe:
        futs = []
        for _ in range(50):
            futs.append(exe.submit(t, 0.05))
            futs.append(exe.submit(f_err, Exception))

        results = []
        for fut in deadpool.as_completed(futs):
            try:
                results.append(fut.result())
            except Exception:
                pass

        time.sleep(0.5)
        stats = exe.get_statistics()

    assert results == [0.05] * 50
    print(f"{stats=}")
    # ``worker_processes_created`` is at least max_workers (the initial
    # pool fill), but can drift higher when the pool legitimately
    # shrinks toward min_workers between bursts of submits (the
    # main thread blocks on ``max_backlog`` while the runner drains
    # ``submitted_jobs``) and then has to grow back when more tasks
    # arrive. Pull it out and bound-check separately.
    assert stats.pop("worker_processes_created") >= 10
    assert stats == {
        "tasks_received": 100,
        "tasks_launched": 100,
        "tasks_failed": 50,
        "max_workers_busy_concurrently": 10,
        "worker_processes_still_alive": 5,
        "worker_processes_idle": 5,
        "worker_processes_busy": 0,
    }


##### Env var propagation #####


def envtest(env_var):
    return os.environ.get(env_var)


def initializer(env: dict):
    os.environ.update(env or {})


def test_env_fails():
    # This relies on the forkserver already being running (with a clean
    # environment) before we set the variable below. The session-scoped
    # ``_prime_forkserver`` fixture in conftest.py guarantees that, so this
    # test passes regardless of collection order.
    os.environ["DEADPOOL_ENVTEST"] = "123"
    with deadpool.Deadpool() as exe:
        fut = exe.submit(envtest, "DEADPOOL_ENVTEST")
        result = fut.result()

    # Changes to `os.environ` do not propagate automatically.
    assert result is None


def test_env_noflag():
    """This test shows the manual way to DIY."""
    os.environ["DEADPOOL_ENVTEST"] = "123"
    with deadpool.Deadpool(initializer=partial(initializer, dict(os.environ))) as exe:
        fut = exe.submit(envtest, "DEADPOOL_ENVTEST")
        result = fut.result()

    assert result == "123"


def test_env_withflag():
    """This test shows the automatic way to propagate."""
    os.environ["DEADPOOL_ENVTEST"] = "123"
    with deadpool.Deadpool(propagate_environ=os.environ) as exe:
        fut = exe.submit(envtest, "DEADPOOL_ENVTEST")
        result = fut.result()

    assert result == "123"


def custom_init_set_env():
    os.environ["DEADPOOL_ENVTEST_2"] = "123" + os.environ["DEADPOOL_ENVTEST"]


def custom_init_job():
    return os.environ["DEADPOOL_ENVTEST_2"]


def test_env_withflag_custom_init():
    """This test shows how automatic propagation can be used
    with a custom initializer. Importantly, the custom initializer
    can read the environment variables set by the automatic
    propagation."""
    os.environ["DEADPOOL_ENVTEST"] = "123"
    with deadpool.Deadpool(
        # The custom initializer will set its own env var
        initializer=custom_init_set_env,
        # We also want to propagate our own environ
        propagate_environ=os.environ,
    ) as exe:
        fut = exe.submit(custom_init_job)
        result = fut.result()

    # The initializer will use the value of DEADPOOL_ENVTEST
    # to set its own env var, which our job reads back out.
    assert result == "123123"


def test_env_dynamic_clear():
    """This test shows how we can dynamically
    update the environment and have that reflected
    in the worker processes."""
    os.environ["DEADPOOL_ENVTEST"] = "123"
    with deadpool.Deadpool(
        max_workers=10,
        # We also want to propagate our own environ
        propagate_environ=os.environ,
    ) as exe:
        fut = exe.submit(envtest, "DEADPOOL_ENVTEST")
        assert fut.result() == "123"

        os.environ["DEADPOOL_ENVTEST"] = "456"
        fut = exe.submit(envtest, "DEADPOOL_ENVTEST")
        # This is the old value because the worker is
        # a persistent worker and the environment is not
        # updated.
        assert fut.result() == "123"

        exe.clear_workers()
        fut = exe.submit(envtest, "DEADPOOL_ENVTEST")
        # Now it works because the worker has been replaced.
        assert fut.result() == "456"


##### End env var propagation #####


@pytest.mark.parametrize("malloc_threshold", [None, 0, 1_000_000])
def test_simple_partial(malloc_threshold):
    from functools import partial

    f = partial(t, 0.05)

    with deadpool.Deadpool(
        malloc_trim_rss_memory_threshold_bytes=malloc_threshold
    ) as exe:
        fut = exe.submit(f)
        result = fut.result()

    assert result == 0.05

    # Outside the context manager, no new tasks
    # can be submitted.
    with pytest.raises(deadpool.PoolClosed):
        exe.submit(f)


def test_simple_batch(logging_initializer):
    with deadpool.Deadpool(max_workers=1, initializer=logging_initializer) as exe:
        futs = [exe.submit(t, 0.1) for _ in range(2)]
        results = [fut.result() for fut in futs]

    assert results == [0.1] * 2


@pytest.mark.parametrize(
    "ctx",
    ["spawn", "forkserver", mp.get_context("spawn"), mp.get_context("forkserver")],
)
def test_ctx(logging_initializer, ctx):
    with deadpool.Deadpool(mp_context=ctx, initializer=logging_initializer) as exe:
        fut = exe.submit(t, 0.05)
        result = fut.result()

    assert result == 0.05


def tsk(*args):
    return os.getpid()


@pytest.mark.parametrize(
    "max_tasks_per_child,pid_count",
    [
        (100, 1),
        (1, 10),
    ],
)
def test_max_tasks_per_child(logging_initializer, max_tasks_per_child, pid_count):
    kwargs = dict(max_workers=1, max_tasks_per_child=max_tasks_per_child)
    with deadpool.Deadpool(initializer=logging_initializer, **kwargs) as exe:
        futs = [exe.submit(tsk, 0) for _ in range(10)]
        pids = set(fut.result() for fut in deadpool.as_completed(futs))

    assert len(pids) == pid_count


@pytest.mark.parametrize("wait", [True, False])
@pytest.mark.parametrize("cancel_futures", [True, False])
def test_shutdown(logging_initializer, wait, cancel_futures):
    with deadpool.Deadpool(
        max_workers=1,
        shutdown_wait=wait,
        shutdown_cancel_futures=cancel_futures,
        initializer=logging_initializer,
    ) as exe:
        fut = exe.submit(f)
        result = fut.result()

    assert result == 123


@pytest.mark.parametrize("wait", [True, False])
def test_shutdown_idempotent(wait):
    """Calling shutdown() twice must not deadlock."""
    d = deadpool.Deadpool(max_workers=2)
    d.shutdown(wait=wait)
    d.shutdown(wait=wait)


@pytest.mark.parametrize("wait", [True, False])
@pytest.mark.parametrize("cancel_futures", [True, False])
def test_shutdown_manual(logging_initializer, wait, cancel_futures):
    logging.info("Test start")

    def callback(*args):
        logging.info(f"fut callback: {args=}")

    exe = deadpool.Deadpool(max_workers=2, initializer=logging_initializer)
    fut1 = exe.submit(t, 2)
    fut1.add_done_callback(callback)
    fut2 = exe.submit(t, 2)
    fut2.add_done_callback(callback)
    fut3 = exe.submit(t, 2)  # This one will not start executing
    fut3.add_done_callback(callback)

    # logging.info(f"{exe.submitted_jobs.qsize()=}")
    # logging.info(f"{exe.running_futs=}")
    time.sleep(0.5)
    logging.info(f"{exe.submitted_jobs.qsize()=}")
    logging.info(f"{exe.running_futs=}")
    exe.shutdown(wait=wait, cancel_futures=cancel_futures)
    logging.info("shutdown has unblocked")

    logging.debug(f"{fut1.pid=}")
    logging.debug(f"{fut2.pid=}")
    logging.debug(f"{fut3.pid=}")

    if wait is False:
        if cancel_futures is True:
            assert fut1.cancelled()
            assert fut2.cancelled()
            assert fut3.cancelled()
        else:
            assert fut1.result() == 2
            assert fut2.result() == 2
            assert fut3.cancelled()
    else:
        assert fut1.result() == 2
        assert fut2.result() == 2
        if cancel_futures:
            assert fut3.cancelled()
        else:
            assert fut3.result() == 2


def init(x, error=False):
    if error:
        raise Exception(f"{x}")
    else:
        print(x)


def finit(x, error=False):
    if error:
        raise Exception(f"{x}")
    else:
        print(x)


def test_user_cancels_future_ahead_of_time():
    with deadpool.Deadpool(max_workers=1) as exe:
        fut1 = exe.submit(t, 1)
        fut2 = exe.submit(t, 2)
        fut2.cancel()
        result = fut1.result()

    assert result == 1
    assert fut2.cancelled()


@pytest.mark.parametrize("raises", [False, True])
def test_simple_init(raises):
    with deadpool.Deadpool(
        initializer=init,
        initargs=(1, raises),
        finalizer=finit,
        finalargs=(3, raises),
    ) as exe:
        fut = exe.submit(f)
        result = fut.result()

    print("got result:", result)
    assert result == 123


def test_timeout():
    with elapsed():
        with deadpool.Deadpool() as exe:
            fut = exe.submit(t, deadpool_timeout=1.0)

            with pytest.raises(deadpool.TimeoutError, match="timed out"):
                fut.result()


@pytest.mark.parametrize(
    "exc_type",
    [
        Exception,
        CancelledError,
        BaseException,
    ],
)
def test_exception(exc_type):
    with deadpool.Deadpool() as exe:
        fut = exe.submit(f_err, exc_type)

        with pytest.raises(exc_type):
            fut.result()


def ac(t0, duration=0.01):
    t1 = time.perf_counter()
    time.sleep(duration)
    return t1 - t0


def test_throttle_as_completed():
    with deadpool.Deadpool(max_workers=2) as exe:
        t0 = time.perf_counter()
        futs = [exe.submit(ac, t0) for _ in range(20)]
        results = [f"{f.result() * 1000 // 10:.0f}" for f in as_completed(futs)]

    print(results)
    assert len(results) == 20


def m(x):
    return x + 10


def test_map():
    with deadpool.Deadpool(max_workers=5) as exe:
        results = list(exe.map(m, range(10)))

    assert results == [10, 11, 12, 13, 14, 15, 16, 17, 18, 19]


def k(duration=1):
    time.sleep(duration)
    return duration


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGKILL])
def test_kill(sig):
    with deadpool.Deadpool(max_workers=5) as exe:
        f1 = exe.submit(k, 3)
        f2 = exe.submit(k, 1)
        time.sleep(0.5)
        print(f"{f1.pid=}")
        assert f1.pid
        os.kill(f1.pid, sig)
        exe.submit(k, 1)
        exe.submit(k, 1)

        with pytest.raises(deadpool.ProcessError) as excinfo:
            f1.result()

        # Issue #331: the signal that killed the worker should appear in
        # the error message, not just "died unexpectedly".
        msg = str(excinfo.value)
        assert f"exitcode {-int(sig)}" in msg, msg
        assert signal.strsignal(int(sig)) in msg, msg

        assert f2.result() == 1


def test_pid_callback():
    collector = []

    with deadpool.Deadpool(max_workers=5) as exe:
        f1 = exe.submit(k, 1)

        def pid_callback(fut: deadpool.Future):
            collector.append(fut.pid)

        f1.add_pid_callback(pid_callback)

    assert collector and isinstance(collector[0], int)


def f_sub():
    with deadpool.Deadpool(daemon=False) as exe:
        fut = exe.submit(g_sub)
        return fut.result()


def g_sub():
    with deadpool.Deadpool() as exe:
        _futs = exe.map(time.sleep, [55.0] * 10)

    return 123


def test_sub_sub_process():
    with deadpool.Deadpool(max_workers=5, daemon=False, mp_context="spawn") as exe:
        f1 = exe.submit(f_sub)
        time.sleep(0.5)
        assert f1.pid
        # Note: this doesn't kill the children, only the subprocess
        # of the task itself. The children continue to run.
        os.kill(f1.pid, signal.SIGKILL)
        with pytest.raises(deadpool.ProcessError):
            f1.result()


class MyBadException(Exception):
    def __init__(self, a, b, c):
        self.a = a
        self.b = b
        self.c = c


class MyBadExceptionSetState(Exception):
    def __init__(self, a, b, c):
        self.a = a
        self.b = b
        self.c = c

    def __setstate__(self, d):
        raise ValueError("I failed to unpickle")


class MyBadExceptionReduce(Exception):
    def __init__(self, a, b, c):
        self.a = a
        self.b = b
        self.c = c

    def __reduce__(self):
        return None


class MyBadExceptionReduceRaise(Exception):
    def __init__(self, a, b, c):
        self.a = a
        self.b = b
        self.c = c

    def __reduce__(self):
        raise ValueError("I failed to pickle")


def raise_custom_exception(exc_class):
    raise exc_class(1, 2, 3)


@pytest.mark.parametrize(
    "raises,exc_type,match",
    [
        (MyBadException, MyBadException, "(1, 2, 3)"),
        (MyBadExceptionSetState, ValueError, "failed to unpickle"),
        (MyBadExceptionReduce, deadpool.ProcessError, "pickling it failed"),
        (MyBadExceptionReduceRaise, deadpool.ProcessError, "pickling it failed"),
    ],
)
def test_bad_exception(logging_initializer, raises, exc_type, match):
    with deadpool.Deadpool(max_workers=1, initializer=logging_initializer) as exe:
        fut = exe.submit(raise_custom_exception, raises)

        with pytest.raises(exc_type, match=match):
            _result = fut.result()


def test_cancel_and_kill():
    with deadpool.Deadpool() as exe:
        fut = exe.submit(t, 10)
        time.sleep(0.5)
        fut.cancel_and_kill_if_running()
        with pytest.raises(deadpool.CancelledError):
            fut.result()


def delayed_error(delay=0.5):
    time.sleep(delay)
    raise ValueError("delayed error from worker")


def test_set_exception_on_cancelled_future():
    """Cancelling a future whose worker raises an exception must not
    cause an InvalidStateError in the run_task thread.

    Reproduces the bug: deadpool futures stay PENDING (never set to
    RUNNING), so fut.cancel() succeeds even while a worker is
    processing. When the worker finishes with an exception, run_task
    calls fut.set_exception() on the already-cancelled future, raising
    InvalidStateError.
    """
    thread_exceptions = []
    original_hook = threading.excepthook

    def capture_hook(args):
        thread_exceptions.append(args)

    threading.excepthook = capture_hook
    try:
        exe = deadpool.Deadpool(max_workers=1)
        fut = exe.submit(delayed_error, 0.5)
        time.sleep(0.2)  # let worker start
        fut.cancel()  # cancel while worker is still running
        time.sleep(1.0)  # let worker finish and run_task process results
        exe.shutdown(wait=True)

        assert fut.cancelled()
        invalid_state_errors = [
            e for e in thread_exceptions if isinstance(e.exc_value, InvalidStateError)
        ]
        assert (
            not invalid_state_errors
        ), f"InvalidStateError raised in background thread: {invalid_state_errors}"
    finally:
        threading.excepthook = original_hook


def test_trim_memory():
    """Just testing it doesn't fail."""
    deadpool.trim_memory()


leak_test_accumulator = bytearray()


def leak_bytes(n):
    leak_test_accumulator.extend(bytearray(n))


def leaker(n):
    leak_bytes(n)
    return os.getpid()


def test_max_memory(logging_initializer):
    # Verify that the memory threshold feature in deadpool
    # works as expected. This test will run 20 functions, 10
    # of which will consume 150MB of memory. The other 10 will
    # consume 0.1MB of memory. The memory threshold is set to
    # 100MB, so the large functions should cause their workers
    # to be replaced by new workers, while the small functions
    # should be able to run without requiring their workers to be
    # replaced. We verify that more unique PIDs were seen than
    # the pool size, proving that worker replacement occurred.
    # We use >= 10 rather than == 11 because PID recycling can
    # cause a replaced worker's PID to be reused by its successor.

    leak_test_accumulator.clear()
    with deadpool.Deadpool(
        initializer=logging_initializer,
        max_workers=1,
        max_worker_memory_bytes=100_000_000,
    ) as exe:
        futs = []
        for _ in range(10):
            futs.append(exe.submit(leaker, 150_000_000))
            futs.append(exe.submit(leaker, 100_000))

        pids = set(f.result() for f in deadpool.as_completed(futs))

    # We expect ~11 unique PIDs (1 initial + 10 replacements), but
    # PID recycling may reduce this slightly. At minimum we should
    # see substantially more than max_workers (1).
    assert len(pids) >= 10


class UnpickleableArgument:
    def __reduce__(self):
        raise BrokenPipeError("raised by the reducer")


@pytest.mark.parametrize(
    "argument, error",
    [
        (threading.Lock(), (TypeError, pickle.PicklingError)),
        (UnpickleableArgument(), BrokenPipeError),
    ],
)
def test_unpickleable_argument_releases_worker(argument, error):
    with deadpool.Deadpool(max_workers=1) as pool:
        pid = pool.submit(os.getpid).result(timeout=5)
        with pytest.raises(error):
            pool.submit(str, argument).result(timeout=5)
        assert pool.get_statistics()["tasks_failed"] == 1
        assert pool.submit(os.getpid).result(timeout=5) == pid


def _cancel_during_argument_serialization():
    serializing = threading.Event()
    resume = threading.Event()

    class BadArgument:
        def __reduce__(self):
            serializing.set()
            assert resume.wait(5)
            raise TypeError("cannot pickle argument")

    with deadpool.Deadpool(max_workers=1) as pool:
        pid = pool.submit(os.getpid).result(timeout=5)
        future = pool.submit(str, BadArgument())
        try:
            assert serializing.wait(5)
            assert future.cancel()
        finally:
            resume.set()
        assert pool.submit(os.getpid).result(timeout=5) == pid
        with pytest.raises(deadpool.CancelledError):
            future.result()


def test_cancel_during_argument_serialization_releases_worker():
    # A stranded worker can block pool shutdown even after Future.result times out.
    process = mp.get_context("spawn").Process(
        target=_cancel_during_argument_serialization
    )
    process.start()
    try:
        process.join(timeout=15)
        assert not process.is_alive(), "Cancellation or shutdown exceeded 15 seconds"
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.kill()
            process.join()


def test_can_pickle_nested_function():
    # Verify that deadpool raises a ValueError
    # if the function can't be pickled.
    def f():
        pass

    with deadpool.Deadpool() as exe:
        fut = exe.submit(f)

        with pytest.raises(
            (AttributeError, pickle.PicklingError), match="local object"
        ):
            fut.result()


def test_can_pickle_nested_function_cf():
    """Check that stdlib works the same way."""
    from concurrent.futures import ProcessPoolExecutor

    def f():
        pass

    with ProcessPoolExecutor() as exe:
        fut = exe.submit(f)

        with pytest.raises(
            (AttributeError, pickle.PicklingError), match="local object"
        ):
            fut.result()


def test_can_pickle_lambda_function():
    # Verify that deadpool raises a ValueError
    # if the function can't be pickled.
    with deadpool.Deadpool() as exe:
        fut = exe.submit(lambda: 123)

        with pytest.raises(
            (AttributeError, pickle.PicklingError), match="local object"
        ):
            fut.result()


@contextmanager
def elapsed():
    t0 = time.perf_counter()
    try:
        yield
    finally:
        t1 = time.perf_counter()
        print(f"elapsed: {t1 - t0:.4g} sec")
