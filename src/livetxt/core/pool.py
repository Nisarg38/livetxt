"""Opt-in reserve of disposable SDK interpreters. No application process is reused."""

import os
import select
import subprocess
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path

START = """from livetxt.core.runner import main
import sys
sys.stdout.buffer.write(b'R')
sys.stdout.buffer.flush()
if sys.stdin.buffer.peek(1):
    main()
"""


def environment():
    reserved = {
        "LIVETXT_KEY",
        "LIVETXT_TOKEN",
        "LIVETXT_EVENTS_FD",
        "LIVETXT_WARM_WORKERS",
    }
    return {k: v for k, v in os.environ.items() if k not in reserved}


def launch(directory):
    read, write = os.pipe()
    try:
        process = subprocess.Popen(
            [sys.executable, "-c", START],
            cwd=directory,
            env=dict(environment(), LIVETXT_EVENTS_FD=str(write)),
            pass_fds=(write,),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
    except BaseException:
        os.close(read)
        raise
    finally:
        os.close(write)
    return process, read


def dispose(pair):
    process, read = pair
    os.close(read)
    with process:
        process.kill()


@contextmanager
def reserve(worker, count):
    """Create one reserve per server. Requests never queue behind a preload."""
    if not count:
        yield None
        return
    if count not in (1, 2):
        raise ValueError("LIVETXT_WARM_WORKERS must be 0, 1 or 2")
    directory = Path(worker).resolve().parent
    idle = deque()
    lock = threading.Condition()
    closed = threading.Event()
    active = 0
    resume = 0

    def ready(pair):
        process, _ = pair
        deadline = time.monotonic() + 30
        while not closed.is_set() and time.monotonic() < deadline:
            if select.select([process.stdout], [], [], 0.1)[0]:
                return os.read(process.stdout.fileno(), 1) == b"R"
        return False

    def replenish():
        while True:
            with lock:
                lock.wait_for(
                    lambda: closed.is_set() or (not active and len(idle) < count)
                )
                if closed.is_set():
                    return
                # Leave CPU to foreground imports during uninterrupted bursts.
                wait = resume - time.monotonic()
                if wait > 0:
                    lock.wait(wait)
                    continue
            pair = None
            try:
                pair = launch(directory)
                if ready(pair):
                    with lock:
                        idle.append(pair)
                        pair = None
                    continue
            except OSError:
                pass
            finally:
                if pair:
                    dispose(pair)
            closed.wait(1)

    @contextmanager
    def take(path):
        nonlocal active, resume
        if path.parent != directory:
            raise ValueError("Wrong worker directory")
        with lock:
            if closed.is_set():
                raise RuntimeError("Worker reserve closed")
            active += 1
            pair = idle.popleft() if idle else None
        try:
            if pair and pair[0].poll() is not None:
                dispose(pair)
                pair = None
            yield pair
        finally:
            if pair:
                dispose(pair)
            with lock:
                active -= 1
                resume = time.monotonic() + 0.25
                lock.notify()

    thread = threading.Thread(target=replenish, daemon=True)
    try:
        for _ in range(count):
            idle.append(launch(directory))
        if not all(ready(pair) for pair in idle):
            raise RuntimeError("SDK preload failed")
        thread.start()
        yield take
    finally:
        with lock:
            closed.set()
            lock.notify_all()
        if thread.ident is not None:
            thread.join()
        for pair in idle:
            dispose(pair)
