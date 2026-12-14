import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "core"))
import asyncio
import hashlib
import json
import os
import re
import runpy
import secrets
import sqlite3
import subprocess
import tempfile
from datetime import date, timedelta
from importlib.metadata import version

import gate
import relay_fixture
from gate import tool

from livetxt.core import TurnError
from livetxt.core.api import digest as gate_scope_digest
from livetxt.relay.tasks import simulate_turn


def booking(name):
    if name == "frontdesk":
        return [
            [
                "What is open?",
                ["Hello", tool("list_available_slots", range="default"), "Options"],
            ],
            ["First available", [tool("schedule_appointment", slot_id=None), "Email?"]],
            [
                "alex@example.org",
                [tool("update_email_address", email="alex@example.org"), "Booked"],
            ],
            [
                "Check again",
                [tool("list_available_slots", range="default"), "Remaining"],
            ],
        ]
    return [
        ["Schedule", ["Hello", tool("schedule_appointment"), "Name?"]],
        [
            "Mary Jane",
            [tool("update_name", first_name="Mary", last_name="Jane"), "Date?"],
        ],
        [
            "June 10 2001",
            [
                tool("update_dob", year=2001, month=6, day=10),
                "Profile found",
                "Doctor?",
            ],
        ],
        [
            "Henry",
            [
                tool("confirm_doctor_selection", selected_doctor="Dr. Henry Jekyll"),
                "Time?",
            ],
        ],
        [
            "First",
            [
                tool(
                    "schedule_appointment",
                    appointment_time=(date.today() + timedelta(days=2)).isoformat()
                    + "T09:30:00",
                ),
                "Why?",
            ],
        ],
        ["Checkup", [tool("confirm_visit_reason", visit_reason="Checkup"), "Booked"]],
        ["Check again", [tool("retrieve_available_doctors"), "Remaining"]],
    ]


def oracle(file, payload):
    seq, initial = payload

    def seed(session, ctx):
        relay_fixture.restore(session, json.loads(initial))
        relay_fixture.setup(session, ctx)
        relay_fixture.output_file(session, os.environ["ORACLE_OUTPUT"])

    relay_fixture.seed = seed
    model = gate.offline_model(file)
    loop = asyncio.new_event_loop()
    rows = loop.run_until_complete(
        gate.reference(file, seq, model, observer=relay_fixture)
    )
    assert not model.frames and not model.missing
    print("\nORACLE " + json.dumps(rows), flush=True)
    os._exit(0)


def normalize_summary(inputs):
    # SDK summary prompts embed randomized call IDs in XML. Preserve every
    # call/output pairing, only replacing IDs in the generated tags.
    seen = {}

    def normalize(m):
        return m[1] + str(seen.setdefault(m[2], len(seen))) + '"'

    for request in inputs:
        for item in request["history"]:
            if item.get("role") == "user" and item["content"][0].startswith(
                "Conversation to summarize:"
            ):
                item["content"] = [
                    re.sub(
                        r'(<function_call(?:_output)? [^<>]*?call_id=")([^"]+)"',
                        normalize,
                        s,
                    )
                    for s in item["content"]
                ]


def compare(row, expected):
    actual = []
    for e in row["events"]:
        if e["type"] == "message":
            actual.append(["message", e["role"], e["text"]])
        if e["type"] == "tool_call":
            actual.append(["call", e["name"], json.loads(e["arguments"])])
        if e["type"] == "tool_output":
            assert not e["error"], e
            actual.append(["output", e["name"], e["output"], e["error"]])
        if e["type"] == "handoff":
            actual.append(["handoff", e["agent"]])
    assert row["messages"] == [
        x[2] for x in expected["events"] if x[:2] == ["message", "assistant"]
    ]
    observed = dict(row, events=actual, userdata=row["application"])
    for record in (observed, expected):
        normalize_summary(record["model_inputs"])
    for k, v in expected.items():
        if observed[k] != v:
            a, b = [json.dumps(x, sort_keys=True) for x in (observed[k], v)]
            j = next(
                (i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b))
            )
            raise AssertionError(
                (k, j, a[max(0, j - 50) : j + 155], b[max(0, j - 50) : j + 155])
            )


def verify(file):
    name = file.parent.name
    seq = (
        booking(name)
        if name in ("healthcare", "frontdesk")
        else gate.steps(name + "/agent.py")
    )
    if name == "survey":
        seq.extend(
            [
                [
                    "alex@example.org",
                    [
                        tool("update_email_address", email="alex@example.org"),
                        "Commute?",
                    ],
                ],
                [
                    "By bus",
                    [
                        tool(
                            "record_commute_flexibility",
                            can_commute=True,
                            commute_method="bus",
                        ),
                        "Experience?",
                    ],
                ],
                [
                    "Three years",
                    [
                        tool(
                            "record_experience",
                            years_of_experience=3,
                            experience_description="Testing",
                        ),
                        "Strengths?",
                    ],
                ],
                [
                    "Careful",
                    [
                        tool("record_strengths", strengths_summary="Careful"),
                        "Weaknesses?",
                    ],
                ],
                [
                    "Impatient",
                    [
                        tool("record_weaknesses", weaknesses_summary="Impatient"),
                        "Work style?",
                    ],
                ],
                [
                    "Independent",
                    [
                        tool("record_work_style", work_style="independent"),
                        "Interview summary",
                        "Assessment",
                        "Thank you",
                    ],
                ],
            ]
        )
    if name == "survey":
        with tempfile.TemporaryDirectory() as folder:
            probe = subprocess.run(
                [sys.executable, __file__, "reference", str(file)],
                input=json.dumps([seq, "null"]),
                text=True,
                capture_output=True,
                timeout=60,
                cwd=file.parent,
                env=dict(
                    os.environ,
                    PYTHONHASHSEED="0",
                    ORACLE_OUTPUT=str(Path(folder) / "output"),
                    UNADAPTED="1",
                ),
            )
        assert (
            "AttributeError: 'AgentConfigUpdate' object has no attribute 'content'"
            in probe.stderr
        ), probe.stderr[-1500:]
        print("Confirmed upstream survey summary error", flush=True)
    before = {f: f.read_bytes() for f in file.parent.rglob("*.py")}
    key = secrets.token_bytes(32)
    state = None

    checkpoint = name in ("frontdesk", "healthcare")

    calls = []

    def respond(prompt):
        assert prompt["history"]
        assert prompt["request_id"] == str(i)
        calls.append((prompt["request_id"], prompt["index"]))
        frame = frames[prompt["index"]]
        if isinstance(frame, dict):
            assert frame["name"] in prompt["tools"]
        return frame

    def run(req):
        return simulate_turn(
            file,
            req,
            key=key,
            fixture=Path(relay_fixture.__file__),
            checkpoint=checkpoint,
            respond=respond if checkpoint else None,
            codec=Path(__file__).with_name("booking_codec.py") if checkpoint else None,
        )

    submit = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "examples/relay_caller.py")
    )["submit"]
    path = file.parent / "caller.sqlite"

    def bookings(data):
        if not data:
            return []
        if name == "frontdesk":
            return data["booked"]
        return data["patients"][0].get("appointments", [])

    def commit(db, scope, rid, previous, current):
        db.execute(
            "CREATE TABLE IF NOT EXISTS appointments(scope TEXT, request_id TEXT, body TEXT)"
        )
        old, new = bookings(previous), bookings(current)
        assert new[: len(old)] == old
        for appointment in new[len(old) :]:
            db.execute(
                "INSERT INTO appointments VALUES(?,?,?)",
                (scope, rid, json.dumps(appointment, sort_keys=True)),
            )

    rows = []
    for i, (text, frames) in enumerate(seq):
        req = dict(
            id=str(i), conversation="test", input=text, model_frames=frames, state=state
        )
        if checkpoint:
            req.pop("model_frames")
            prompt = {k: v for k, v in req.items() if k != "state"}
            result = submit(path, "owner", prompt, run=run, apply=commit)
            req["conversation"] = gate_scope_digest(["owner", prompt["conversation"]])

            def unexpected(*args):
                raise AssertionError("Duplicate reached the worker or commit")

            # Deliver again after closing the database and discarding the input state.
            assert (
                submit(path, "owner", prompt, run=unexpected, apply=unexpected)
                == result
            )
            try:
                submit(
                    path,
                    "owner",
                    dict(prompt, input="changed"),
                    run=unexpected,
                    apply=unexpected,
                )
            except TurnError as exc:
                assert exc.status == 409
            else:
                raise AssertionError("Changed retry accepted")
        else:
            result = run(req)
        state = result["state"]
        if checkpoint and not result["pending"]:
            assert state["memory"] and not state["steps"] and not state["checks"]
        assert run(dict(req, state=state)) == result
        for bad in (
            dict(req, state=state, input="different"),
            dict(req, state=state, conversation="other"),
            dict(req, state=dict(state, checks=["bad"])),
        ):
            try:
                run(bad)
            except TurnError as e:
                assert e.status == 409
            else:
                raise AssertionError("Invalid retry accepted")
        if name == "frontdesk" and i == 0:
            slot = result["application"]["available"][0]
            assert any(
                e["type"] == "tool_output" and slot in e["output"]
                for e in result["events"]
            )
            seq[1][1][0]["args"]["slot_id"] = slot
        rows.append(result)
        print(name, i, result["agent"], result["pending"], "completed", flush=True)
    with tempfile.TemporaryDirectory() as folder:
        live = subprocess.check_output(
            [sys.executable, __file__, "reference", str(file)],
            input=json.dumps([seq, state["initial"]]),
            text=True,
            timeout=60,
            cwd=file.parent,
            env=dict(
                os.environ,
                PYTHONHASHSEED="0",
                ORACLE_OUTPUT=str(Path(folder) / "output"),
            ),
        )
    expected = json.loads(live.split("\nORACLE ")[-1])
    assert len(expected) == len(seq)
    for row, reference in zip(rows, expected, strict=True):
        compare(row, reference)
    assert all(f.read_bytes() == source for f, source in before.items())
    if checkpoint:
        assert calls == [
            (str(j), n) for j, (_, script) in enumerate(seq) for n in range(len(script))
        ]
        print("New model calls", name, len(calls), flush=True)
        with sqlite3.connect(path) as db:
            (stored,) = db.execute(
                "SELECT request_id,body FROM appointments"
            ).fetchall()
            assert stored[0] == str(len(rows) - 2)
            assert [json.loads(stored[1])] == bookings(rows[-1]["application"])
    if name == "frontdesk":
        assert rows[1]["pending"] and not rows[2]["pending"]
        available = rows[0]["application"]["available"]
        assert (
            rows[-1]["application"]
            == rows[2]["application"]
            == dict(
                available=available[1:], booked=[[available[0], "alex@example.org"]]
            )
        )
    elif name == "healthcare":
        assert rows[4]["pending"] and not rows[5]["pending"]
        final = rows[-1]["application"]
        assert final == rows[5]["application"]
        assert final["profile"] == final["patients"][0]
        assert final["profile"]["appointments"] == [
            dict(
                doctor_name="Dr. Henry Jekyll",
                appointment_time=seq[4][1][0]["args"]["appointment_time"],
                visit_reason="Checkup",
            )
        ]
        assert (
            final["doctors"][0]["availability"]
            == rows[0]["application"]["doctors"][0]["availability"][1:]
        )
    elif name == "survey":
        assert (
            rows[1]["agent"] == "GetEmailTask"
            and rows[-1]["application"]["name"] == "Ada"
        )
        assert rows[-1]["agent"] == "SurveyAgent" and not rows[-1]["pending"]
        (record,) = rows[-1]["application"]["rows"]
        assert (
            record["name"] == "Ada"
            and record["evaluation"] == "Assessment"
            and "alex@example.org" in record["get_email_task"]
        )
    else:
        assert rows[-1]["agent"] == "DataCaptureAgent" and not rows[-1]["pending"]
    print(
        "MATCH",
        version("livekit-agents"),
        name,
        len(rows),
        hashlib.sha256(before[file]).hexdigest(),
        flush=True,
    )


if __name__ == "__main__" and sys.argv[1] == "reference":
    file = Path(sys.argv[2])
    sys.path.insert(0, str(file.parent))
    oracle(file, json.load(sys.stdin))
if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run with assertions enabled")
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        gate.unpack(Path(sys.argv[1]), base)
        for name in sys.argv[2:] or [
            "frontdesk",
            "healthcare",
            "data_capture_sim",
            "survey",
        ]:
            verify(base / name / "agent.py")
