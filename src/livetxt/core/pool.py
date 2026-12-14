"""Opt-in reserve of disposable SDK interpreters. No application process is reused."""

import os
import select
import subprocess
import sys
import threading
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
    """Create one reserve per server. Capacity bounds ready and serving processes together."""
    if not count:
        yield None
        return
    if count not in (1, 2):
        raise ValueError("LIVETXT_WARM_WORKERS must be 0, 1 or 2")
    directory = Path(worker).resolve().parent
    idle = deque()
    lock = threading.Condition()
    closed = False

    @contextmanager
    def take(path):
        if path.parent != directory:
            raise ValueError("Wrong worker directory")
        with lock:
            lock.wait_for(lambda: closed or idle)
            if closed:
                raise RuntimeError("Worker reserve closed")
            pair = idle.popleft()
        try:
            if pair is None:
                pair = launch(directory)
            yield pair
        finally:
            if pair:
                dispose(pair)
            with lock:
                if not closed:
                    try:
                        idle.append(launch(directory))
                    except OSError:
                        # A committed response must survive a failed replacement.
                        idle.append(None)
                    lock.notify()

    try:
        for _ in range(count):
            idle.append(launch(directory))
        for process, _ in idle:
            if (
                not select.select([process.stdout], [], [], 30)[0]
                or os.read(process.stdout.fileno(), 1) != b"R"
            ):
                raise RuntimeError("SDK preload failed")
        yield take
    finally:
        with lock:
            closed = True
            lock.notify_all()
            for pair in idle:
                if pair:
                    dispose(pair)
