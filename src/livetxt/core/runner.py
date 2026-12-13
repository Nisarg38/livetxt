import json
import os
import sys
from pathlib import Path

from .compat import open_worker, run_once
from .state import Unsupported, check_boundary, events, snapshot


async def execute(file, request, prior=None, model_factory=None):
    session = await open_worker(file, request, prior, model_factory)
    seen = {i.id for i in session.history.items} if prior else set()
    if request["input"]:
        await session.run(user_input=request["input"])
    check_boundary(session)
    for handle in session.text_handles:
        await handle
    if session.text_errors:
        raise Unsupported(session.text_errors[0])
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
    file, request, prior, factory = json.load(sys.stdin)
    try:
        result = run_once(execute(Path(file), request, prior, factory))
        raw = json.dumps(result, allow_nan=False)
    except Exception as exc:
        raw = json.dumps({"failure": type(exc).__name__, "detail": str(exc)[:360]})
    sys.__stdout__.write("\nLIVETXT " + raw + "\n")
    sys.__stdout__.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
