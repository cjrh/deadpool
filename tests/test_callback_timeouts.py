import atexit
import ctypes
import multiprocessing as mp
import os
import signal
import subprocess
import threading
import time
from multiprocessing.connection import wait

import psutil
import pytest

from deadpool import Deadpool, ProcessError, TimeoutError, _callbacks, _pool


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
        worker_exit_timeout=0.5,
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


def delayed_marker(marker, delay):
    time.sleep(delay)
    marker.touch()


def register_handler(directory, delay):
    def handler():
        (directory / "entered").touch()
        delayed_marker(directory / "exited", delay)

    atexit.register(handler)


def test_tasks_do_not_consume_exit_budget(tmp_path):
    with Deadpool(
        max_workers=1,
        initializer=register_handler,
        initargs=(tmp_path, 0),
        initializer_timeout=0.25,
        finalizer=(tmp_path / "finalized").touch,
        worker_exit_timeout=0.25,
    ) as pool:
        pool.submit(time.sleep, 0.5).result(timeout=5)
    assert (tmp_path / "finalized").exists()
    assert (tmp_path / "exited").exists()


def test_finalizer_and_atexit_share_one_budget(tmp_path):
    with Deadpool(
        max_workers=1,
        finalizer=delayed_marker,
        finalargs=(tmp_path / "finalized", 0.6),
        worker_exit_timeout=1,
    ) as pool:
        pool.submit(register_handler, tmp_path, 0.75).result(timeout=5)
    assert (tmp_path / "finalized").exists()
    assert (tmp_path / "entered").exists()
    assert not (tmp_path / "exited").exists()


@pytest.mark.parametrize("task_timeout", [False, True])
def test_exit_budget_without_finalizer(tmp_path, task_timeout):
    with Deadpool(max_workers=1, worker_exit_timeout=0.4) as pool:
        worker = next(iter(pool.existing_workers)).process
        pool.submit(register_handler, tmp_path, 6).result(timeout=5)
        if task_timeout:
            future = pool.submit(time.sleep, 4, deadpool_timeout=0.1)
            with pytest.raises(TimeoutError, match="self-destructing"):
                future.result(timeout=3)
            assert pool.submit(os.getpid).result(timeout=3) != worker.pid
        else:
            pool.submitted_jobs.join()  # clear_workers takes only idle workers.
            pool.clear_workers()
        worker.join(timeout=3)
        assert worker.exitcode == -signal.SIGKILL
    assert (tmp_path / "entered").exists()
    assert not (tmp_path / "exited").exists()


def test_expired_idle_initializer_is_replaced_without_signalling_its_pid(
    tmp_path, monkeypatch
):
    with Deadpool(
        max_workers=1,
        initializer=stall_first_initializer,
        initargs=(tmp_path / "started",),
        initializer_timeout=0.2,
    ) as pool:
        worker = next(iter(pool.existing_workers)).process
        worker.join(timeout=5)
        assert worker.exitcode == -signal.SIGKILL
        monkeypatch.setattr(
            _pool, "kill_proc_tree", lambda *a, **kw: pytest.fail("stale PID")
        )
        monkeypatch.setattr(_pool, "kill_worker", lambda *a: pytest.fail("dead worker"))
        assert pool.submit(os.getpid).result(timeout=5) != worker.pid


def test_late_initializer_cannot_take_a_task_when_monitor_wakes_late(
    tmp_path, monkeypatch
):
    receive = _callbacks._receive

    def delayed_receive(worker, process, events=None, deadline=None):
        if deadline is not None:
            time.sleep(0.5)  # Completion is already queued when the monitor reads it.
        return receive(worker, process, events, deadline)

    monkeypatch.setattr(_callbacks, "_receive", delayed_receive)
    marker = tmp_path / "ran"
    with Deadpool(
        max_workers=1,
        initializer=time.sleep,
        initargs=(0.3,),
        initializer_timeout=0.15,
    ) as pool:
        future = pool.submit(marker.touch)
        with pytest.raises(ProcessError):
            future.result(timeout=3)
    assert not marker.exists()


def test_worker_with_exit_budget_skips_handlers_when_parent_disappears(tmp_path):
    ctx = mp.get_context("spawn")
    # Keep the job pipe open so the worker detects parent loss through its watchdog.
    results, send_results = ctx.Pipe(False)
    jobs, send_jobs = ctx.Pipe(False)
    events, notify = ctx.Pipe()
    with subprocess.Popen(["sleep", "30"]) as parent:
        worker = ctx.Process(
            target=_pool.raw_runner2,
            args=(send_results, jobs, parent.pid, register_handler, (tmp_path, 6)),
            kwargs={"exit_events": notify},
        )
        worker.start()
        try:
            send_jobs.send((os.getpid, (), {}, None))
            assert results.poll(5) and results.recv() == worker.pid
            parent.terminate()
            parent.wait()
            worker.join(timeout=5)
            assert worker.exitcode == -signal.SIGKILL
            assert not (tmp_path / "entered").exists()
        finally:
            parent.terminate()
            if worker.is_alive():
                worker.kill()
            worker.join()
            for pipe in (results, send_results, jobs, send_jobs, events, notify):
                pipe.close()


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


@pytest.mark.parametrize("option", ["initializer_timeout", "worker_exit_timeout"])
@pytest.mark.parametrize("bad", [0, -1, float("inf"), float("nan")])
def test_deadline_must_be_positive_and_finite(option, bad):
    with pytest.raises(ValueError, match=option):
        Deadpool(max_workers=1, **{option: bad})


@pytest.mark.parametrize("context", ["fork", "forkserver"])
def test_second_monitor_start_failure_rolls_back_pool(context, monkeypatch):
    start = threading.Thread.start
    monitors = []

    def fail_second(thread):
        if thread.name.startswith("deadpool.callbacks."):
            monitors.append(thread)
            if len(monitors) == 2:
                raise RuntimeError("cannot start callback monitor")
        return start(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_second)
    with pytest.raises(RuntimeError, match="cannot start callback monitor") as error:
        Deadpool(max_workers=2, mp_context=context, worker_exit_timeout=10)

    assert error.traceback  # Retain pool references while checking cleanup.
    assert len(monitors) == 2
    monitors[0].join(timeout=3)
    assert not monitors[0].is_alive()
    assert all(not psutil.pid_exists(int(t.name.rsplit(".", 1)[1])) for t in monitors)


def test_monitor_retries_transient_kill_failure(monkeypatch, tmp_path):
    with Deadpool(max_workers=1, worker_exit_timeout=0.2) as pool:
        worker = next(iter(pool.existing_workers)).process
        pool.submit(register_handler, tmp_path, 6).result(timeout=3)
        kill = psutil.Process.kill
        attempts = []

        def fail_once(process):
            if process.pid == worker.pid:
                attempts.append(process)
                if len(attempts) == 1:
                    raise psutil.AccessDenied(process.pid)
            return kill(process)

        monkeypatch.setattr(psutil.Process, "kill", fail_once)
        pool.submitted_jobs.join()
        pool.clear_workers()
        worker.join(timeout=3)
        assert worker.exitcode == -signal.SIGKILL
        assert len(attempts) >= 2
        assert all(process is attempts[0] for process in attempts)
        assert pool.submit(abs, -2).result(timeout=5) == 2


def test_monitor_failure_is_confined_to_one_worker(monkeypatch, tmp_path):
    receive = _callbacks._receive

    def fail_once(worker, process, events=None, deadline=None):
        if deadline is not None:
            monkeypatch.setattr(_callbacks, "_receive", receive)
            raise OSError("monitor wait failed")
        return receive(worker, process, events, deadline)

    monkeypatch.setattr(_callbacks, "_receive", fail_once)
    with Deadpool(max_workers=1, worker_exit_timeout=1) as pool:
        first = next(iter(pool.existing_workers)).process
        pool.submit(register_handler, tmp_path, 6).result(timeout=3)
        pool.submitted_jobs.join()
        pool.clear_workers()
        first.join(timeout=3)
        assert first.exitcode == -signal.SIGKILL
        assert pool.submit(os.getpid).result(timeout=5) != first.pid
    assert not (tmp_path / "exited").exists()
