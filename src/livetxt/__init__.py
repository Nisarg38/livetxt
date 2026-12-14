"""Access the current text request and its short-lived resources."""

import asyncio
import os
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar

_resources = ContextVar("livetxt_resources", default=None)


def request_id() -> str:
    return os.environ["LIVETXT_REQUEST_ID"]


async def enter_context(manager):
    """Keep an async client alive through inference. Call from the text entrypoint."""
    scope = _resources.get()
    if scope is None or scope[0] is not asyncio.current_task():
        raise RuntimeError("enter_context requires the LiveTxt entrypoint task")
    return await scope[1].enter_async_context(manager)


@asynccontextmanager
async def turn_resources():
    """Internal lifetime for one disposable worker. Cleanup runs in its owning task."""
    async with AsyncExitStack() as stack:
        token = _resources.set((asyncio.current_task(), stack))
        try:
            yield
        finally:
            _resources.reset(token)
