"""Per-worker deadlines for initializer and finalizer callbacks."""

import logging
import threading
import time
from contextlib import suppress
from multiprocessing.connection import wait

import psutil

logger = logging.getLogger("deadpool")


def notify_callback(events, callback, last, *args):
    events.send_bytes(b"")
    events.recv_bytes()  # The parent has armed the deadline.
    try:
        return callback(*args)
    finally:
        events.send_bytes(b"")
        # A kill may already be in progress. Only advance to the next task
        # or exit handler once the parent accepts this completion.
        events.recv_bytes()
        if last:
            events.close()


def start_callback_monitor(worker, events, deadlines):
    try:
        process = psutil.Process(worker.pid)
        threading.Thread(
            target=_watch_callbacks,
            args=(events, worker, process, deadlines),
            name=f"deadpool.callbacks.{worker.pid}",
            daemon=True,
        ).start()
    except psutil.NoSuchProcess:
        events.close()
    except BaseException:
        worker.kill()
        worker.join()
        events.close()
        raise


def _watch_callbacks(events, worker, process, deadlines):
    with events:
        try:
            for name, timeout in deadlines.items():
                _receive(events, worker, process)
                deadline = time.monotonic() + timeout
                events.send_bytes(b"")
                if not _receive(events, worker, process, deadline):
                    break
                events.send_bytes(b"")
            else:
                return
        except (EOFError, ConnectionError, psutil.NoSuchProcess):
            return
        except Exception:
            # A worker may already be waiting for our acknowledgement.
            _kill_worker_tree(process)
            logger.exception("Callback monitor failed for worker %d", process.pid)
            return
        _kill_worker_tree(process)
        logger.warning("Worker %d exceeded its %s timeout", process.pid, name)


def _receive(events, worker, process, deadline=None):
    """Wait for a callback boundary, returning False if its deadline expires."""
    while True:
        # A forked grandchild can inherit *both* the pipe and the worker's
        # sentinel. Periodically check the original PID even if neither wakes.
        interval = (
            60 if deadline is None else min(60, max(0, deadline - time.monotonic()))
        )
        ready = wait((events, worker.sentinel), interval)
        if worker.sentinel in ready:
            raise EOFError
        if events in ready:
            events.recv_bytes()
            return True
        if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
            raise EOFError
        if deadline is not None and time.monotonic() >= deadline:
            return False


def _kill_worker_tree(process):
    # Snapshot descendants while they still have this parent. A child that
    # disappears or cannot be signalled must not prevent killing the worker.
    with suppress(psutil.Error):
        for child in process.children(recursive=True):
            with suppress(psutil.Error):
                child.kill()
    with suppress(psutil.NoSuchProcess):
        process.kill()
