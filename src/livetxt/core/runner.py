import json
import os
import sys
from pathlib import Path

from .compat import open_worker, run_once
from .state import events, snapshot


async def execute(
    file, request, prior, model_factory, config_key, codec=None, transfers=()
):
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
    changes = list(events(session, seen))
    return dict(
        memory=result,
        events=changes,
        messages=[
            e["text"]
            for e in changes
            if e["type"] == "message" and e["role"] == "assistant"
        ],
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
        raw = json.dumps({"failure": type(exc).__name__, "detail": str(exc)[:360]})
    sys.__stdout__.write("\nLIVETXT " + raw + "\n")
    sys.__stdout__.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
