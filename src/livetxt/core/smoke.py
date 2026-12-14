"""Disposable fix verification factory. No provider traffic during a smoke test."""

import sys

from livetxt.core.compat import smoke_model as create_model


def offline(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
        raise RuntimeError("Use --text-test for a worker that needs network access")


sys.addaudithook(offline)
__all__ = ["create_model"]
