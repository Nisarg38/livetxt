"""Best-effort guardrails for trusted local fixtures. Not a sandbox."""

import sys


def guard(event, args):
    if event in {
        "socket.connect",
        "socket.sendto",
        "subprocess.Popen",
        "os.system",
        "os.exec",
        "os.posix_spawn",
    }:
        raise PermissionError("Offline fixture disallows " + event)


def install():
    sys.addaudithook(guard)
