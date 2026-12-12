"""Compare normalized black-box traces. No agent calls, generated assertions or project-specific answers."""

import hashlib
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def env(key):
    return {
        "LANG": "C.UTF-8",
        "RELAY_STATE_KEY": key,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PATH": os.defpath,
    }


def invoke(args, body, key, prefix):
    p = subprocess.run(
        [sys.executable, *args],
        input=json.dumps(body),
        text=True,
        env=env(key),
        capture_output=True,
        timeout=50,
    )
    lines = [line for line in p.stdout.splitlines() if line.startswith(prefix + " ")]
    if p.returncode or not lines:
        raise ValueError("Fixture execution failed: " + p.stderr[-550:])
    return json.loads(lines[-1].split(" ", 1)[1])


def cold(bundle, request, key, replay=False):
    status, data = invoke(
        [ROOT / "probe.py", bundle, *(["--check-replay"] if replay else [])],
        request,
        key,
        "RESULT",
    )
    if status != 200:
        raise ValueError(f"Cold call returned {status}: {str(data)[:350]}")
    return data


def observe(data):
    state = data["state"]
    tools = [e for e in data["events"] if e["type"] == "tool"]
    return dict(
        agent=state["agent"],
        userdata=state["userdata"],
        messages=data["messages"],
        calls=[[e["name"], e["args"]] for e in tools],
        outputs=[
            [e["name"], "" if e["output"] == "null" else e["output"], e["is_error"]]
            for e in tools
        ],
    )


def reference(entry, rows):
    return invoke([ROOT / "reference.py", entry], rows, "", "REFERENCE")


def compare(want, got, point):
    if want != got:
        mismatch = [k for k in want if want[k] != got.get(k)]
        raise ValueError(f"Divergence at {point}: {', '.join(mismatch)}")


def verify(entry, bundle, scenarios, *, sdk=False):
    from ..testing import match

    evidence = []
    key = secrets.token_hex(32)
    for name, steps in scenarios.items():
        rows = [s["request"] for s in steps]
        expected = None
        if sdk:
            expected = reference(entry, rows)
            if len(expected) != len(rows) or expected != reference(entry, rows):
                raise ValueError("Incomplete or unstable SDK trace for " + name)
        state = replay_state = None
        for i, step in enumerate(steps, 1):
            point = f"{name} turn {i}"
            request = dict(
                step["request"], id=str(i), conversation="probe", state=state
            )
            result = cold(bundle, request, key)
            if "expect" in step:
                match(result, step["expect"], point)
            actual = observe(result)
            if name == "proposal" and any(failed for _, _, failed in actual["outputs"]):
                raise ValueError(
                    f"Generated scenario returned a tool error at {point}. Review the proposed steps."
                )
            replay = cold(bundle, dict(request, state=replay_state), key, True)
            compare(actual, observe(replay), point + " replay")
            replay_state = replay["state"]
            if replay_state["mode"] != "replay":
                raise ValueError("Expected replay")
            if expected is not None:
                compare(expected[i - 1], actual, point + " SDK")
            state = result["state"]
            retry = cold(bundle, dict(request, state=state), key)
            if (
                not retry["duplicate"]
                or retry["events"]
                or retry["messages"]
                or retry["state"] != state
            ):
                raise ValueError("Unsafe retry at " + point)
            if "retry_expect" in step:
                match(retry, step["retry_expect"], point + " retry")
            evidence.append(
                dict(
                    scenario=name,
                    turn=i,
                    agent=actual["agent"],
                    tools=[t[0] for t in actual["calls"]],
                    mode=state["mode"],
                    trace_sha256=hashlib.sha256(
                        json.dumps(actual, sort_keys=True).encode()
                    ).hexdigest(),
                )
            )
        print(
            f"{name}: {len(rows)} cold turns, replay and retries passed"
            + (" with SDK comparison" if sdk else "")
        )
    return evidence
