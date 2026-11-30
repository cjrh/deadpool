"""Parent-enforced deadlines for worker initialization and exit."""

import logging
import struct
import threading
import time
from contextlib import suppress
from multiprocessing.connection import wait

import psutil

logger = logging.getLogger("deadpool")
_timestamp = struct.Struct("d")


def send_timestamp(events):
    events.send_bytes(_timestamp.pack(time.monotonic()))


def monitored_initializer(events, last, callback, *args):
    send_timestamp(events)
    try:
        return callback(*args)
    finally:
        send_timestamp(events)
        events.recv_bytes()  # Only start taking jobs once the parent accepts completion.
        if last:
            events.close()


def start_monitor(worker, process, events, initializer_timeout, exit_timeout):
    threading.Thread(
        target=_watch,
        args=(worker, process, events, initializer_timeout, exit_timeout),
        name=f"deadpool.callbacks.{worker.pid}",
        daemon=True,
    ).start()


def _watch(worker, process, events, initializer_timeout, exit_timeout):
    with events:
        try:
            if initializer_timeout is not None:
                phase = "initializer"
                started = _receive(worker, process, events)
                deadline = started + initializer_timeout
                finished = _receive(worker, process, events, deadline)
                if finished > deadline:
                    raise TimeoutError
                events.send_bytes(b"")
            if exit_timeout is not None:
                phase = "exit"
                started = _receive(worker, process, events)
                # Only process death completes exit. An atexit handler can
                # close the control pipe while it still has work to do.
                _receive(worker, process, deadline=started + exit_timeout)
        except (EOFError, ConnectionError, psutil.NoSuchProcess):
            return
        except TimeoutError:
            logger.warning("Worker %d exceeded its %s timeout", process.pid, phase)
            kill_worker(process)
        except Exception:
            logger.exception("Callback monitor failed for worker %d", process.pid)
            kill_worker(process)


def _receive(worker, process, events=None, deadline=None):
    inputs = (worker.sentinel,) if events is None else (worker.sentinel, events)
    while True:
        # A forked grandchild can inherit the pipe and sentinel. Check the
        # original process periodically even if neither descriptor wakes us.
        interval = (
            60 if deadline is None else min(60, max(0, deadline - time.monotonic()))
        )
        ready = wait(inputs, interval)
        if worker.sentinel in ready:
            raise EOFError
        if events is not None and events in ready:
            return _timestamp.unpack(events.recv_bytes())[0]
        if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
            raise EOFError
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError


def kill_worker(process):
    """Signal the original worker and its descendants. Multiprocessing reaps it."""
    warned = False
    while True:
        with suppress(psutil.Error, OSError):
            for child in process.children(recursive=True):
                with suppress(psutil.Error, OSError):
                    child.kill()
        try:
            process.kill()  # psutil checks the process identity before signalling.
            return
        except psutil.NoSuchProcess:
            return
        except (psutil.AccessDenied, OSError) as exc:
            if not warned:
                logger.warning(
                    "Could not kill worker %d, retrying: %s", process.pid, exc
                )
                warned = True
            time.sleep(0.5)
