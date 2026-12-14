import json
import os
import sys
import traceback
from pathlib import Path

from livetxt import turn_resources

from .compat import open_worker, run_once
from .state import reply, snapshot


def pack_memory(memory):
    """Make signed memory survive JSON.parse/stringify without type or precision loss."""
    paths = []
    order = []

    def visit(value, path):
        if isinstance(value, dict):
            # The parent canonicalizes every object before sending it to the
            # child. Preserve application iteration order without copying keys.
            if path[:1] == ["userdata"] or path[:3] == ["chat_ctx", "current", "data"]:
                keys = sorted(value)
                if list(value) != keys:
                    index = {k: i for i, k in enumerate(keys)}
                    order.append([path, [index[k] for k in value]])
            return {k: visit(v, [*path, k]) for k, v in value.items()}
        if isinstance(value, list):
            return [visit(v, [*path, i]) for i, v in enumerate(value)]
        if type(value) is float and value.is_integer():
            paths.append(path)
            if abs(value) < 2**53 and str(value) != "-0.0":
                return int(value)
            return str(value)
        if type(value) is int and abs(value) >= 2**53:
            paths.append(path)
            return str(value)
        return value

    packed = visit(memory, [])
    if paths:
        packed["chat_ctx"]["number_paths"] = paths
    packed["chat_ctx"]["mapping_order"] = order
    return packed


def unpack_memory(memory):
    # Only the authenticated parent supplies prior memory to this child.
    for path, order in memory["chat_ctx"].get("mapping_order", []):
        mapping = memory
        for key in path:
            mapping = mapping[key]
        items = sorted(mapping.items())
        mapping.clear()
        mapping.update(items[i] for i in order)
    for path in memory["chat_ctx"].pop("number_paths", []):
        parent = memory
        for key in path[:-1]:
            parent = parent[key]
        value = parent[path[-1]]
        parent[path[-1]] = float(value) if type(value) is int else json.loads(value)


async def execute(
    file, request, prior, model_factory, config_key, codec=None, transfers=()
):
    async with turn_resources():
        return await run_session(
            file, request, prior, model_factory, config_key, codec, transfers
        )
    # A resource manager may suppress an exception. Never report a partial turn.
    raise RuntimeError("Worker failed before returning a complete result")


async def run_session(
    file, request, prior, model_factory, config_key, codec, transfers
):
    if prior is not None:
        unpack_memory(prior)
    session = await open_worker(
        file, request, prior, model_factory, config_key, codec, transfers
    )
    seen = {i.id for i in session.history.items} if prior else set()
    if request["input"]:
        await session.run(user_input=request["input"])
    session.check_boundary()
    for handle in session.text_handles:
        await handle
    session.check_boundary()
    result = snapshot(session)
    added = [item for item in session.history.items if item.id not in seen]
    return dict(
        memory=pack_memory(result),
        item_ids=[item.id for item in added if item.type != "agent_config_update"],
        **reply(
            added, transfers.get("policy") if isinstance(transfers, dict) else None
        ),
    )


def main():
    file, request, prior, factory, config_key, codec, transfers = json.load(sys.stdin)
    try:
        result = run_once(
            execute(
                Path(file),
                request,
                prior,
                factory,
                bytes.fromhex(config_key),
                codec,
                transfers,
            )
        )
        raw = json.dumps(result, allow_nan=False)
    except Exception as exc:
        # Local diagnostics get a source location, never the traceback or locals.
        location = None
        for frame, line in traceback.walk_tb(exc.__traceback__):
            source = Path(frame.f_code.co_filename)
            if source.is_absolute() and source.is_relative_to(Path(file).parent):
                location = [str(source.relative_to(Path(file).parent)), line]
        raw = json.dumps(
            dict(failure=type(exc).__name__, detail=str(exc)[:360], location=location)
        )
    sys.__stdout__.write("\nLIVETXT " + raw + "\n")
    sys.__stdout__.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
