import json
import os
import secrets
import sys
from pathlib import Path


# Seed the upstream fake before the entrypoint constructs its calendar.
if __name__ != "__main__" and Path("calendar_api.py").exists():
    sys.path.insert(0,str(Path(__file__).resolve().parent))
    from scenario import scenario
    scenario(True)

def create_model(*args, **kwargs):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from scenario import scenario, script

    desk = Path("calendar_api.py").exists()
    i = int(os.environ["LIVETXT_REQUEST_ID"])
    model = script()
    model.frames = (["Hello"] if i == 0 else []) + scenario(desk)[i][1]
    return model


if __name__ == "__main__":
    from scenario import scenario

    from livetxt.core import run_turn

    file = Path(sys.argv[1])
    sys.path.insert(0, str(file.parent))
    desk = (file.parent / "calendar_api.py").exists()
    key = secrets.token_bytes(32)
    state = None
    messages = []
    tools = []
    agents = []
    for i, (text, frames) in enumerate(scenario(desk)):
        req = dict(id=str(i), conversation="migration", input=text, state=state)

        def run(r):
            return run_turn(file, r, key=key, model_factory=__file__)

        result = run(req)
        state = json.loads(json.dumps(result["state"], sort_keys=True))
        assert run(dict(req, state=state)) == result
        messages.extend(result["messages"])
        agents.append(state["memory"]["agent"].split(":")[-1])
        for ev in result["events"]:
            if ev["type"] == "tool_output":
                assert not ev["error"], ev
                tools.append(ev["name"])
        assert result["messages"][-1] == frames[-1], result["messages"]
    d = state["memory"]["userdata"]
    if desk:
        ((slot, email),) = d["bookings"].items()
        assert slot not in d["available"] and not d["selected"]
        outcome = [slot, email]
    else:
        assert d["confirmed"]
        outcome = [d["first"], d["last"]]
    assert len(set(agents)) >= 3
    print(
        json.dumps(
            dict(
                cold_turns=len(agents),
                messages=messages,
                outcome=outcome,
                tools=tools,
                agents=agents,
            )
        )
    )
