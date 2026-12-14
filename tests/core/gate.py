"""Offline comparison of a continuous SDK session with disposable SDK turns."""

import ast
import asyncio
import dataclasses
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace as NS
from typing import TypeVar

FILES = [
    "data_capture_sim/agent.py",
    "drive_thru/agent.py",
    "expressive_agent/agent.py",
    "frontdesk/agent.py",
    "healthcare/agent.py",
    "homepage/agent.py",
    "hotel_receptionist/agent.py",
    "inference/agent.py",
    "survey/agent.py",
    "voice_agents/basic_agent.py",
    "voice_agents/gpt_live_decisions.py",
    "voice_agents/llamaindex-rag/chat_engine.py",
    "voice_agents/llamaindex-rag/query_engine.py",
    "voice_agents/llamaindex-rag/retrieval.py",
    "voice_agents/mcp/mcp-agent.py",
    "voice_agents/otel_trace.py",
    "warm-transfer/twilio_connector_warm_transfer.py",
    "warm-transfer/warm_transfer.py",
]
EXCLUDED = {
    "avatar/agent.py": "live avatar session",
    "avatar/inference_agent.py": "live avatar session",
    "browser_agent.py": "browser playback and room tracks",
    "other/transcription/multi-user-transcriber.py": "participant audio transcription",
    "other/translation/multi-user-translator.py": "participant audio translation",
    "primitives/echo-agent.py": "echoes audio frames",
    "primitives/room_stats.py": "realtime model and RTC stats",
    "telephony/amd.py": "SIP answering machine detection",
    "telephony/bank-ivr/ivr_navigator_agent.py": "IVR keypad navigation",
    "telephony/bank-ivr/ivr_system_agent.py": "IVR keypad input",
    "telephony/basic_dtmf_agent.py": "DTMF input",
}


def inventory(base):
    """Account for every run_app worker in the hash-pinned examples tree."""
    files = list(base.rglob("*.py"))
    workers = {
        path.relative_to(base).as_posix()
        for path in files
        if any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "run_app"
            for node in ast.walk(ast.parse(path.read_bytes()))
        )
    }
    expected = set(FILES) | set(EXCLUDED)
    assert len(files) == 83 and len(workers) == 29
    assert len(set(FILES)) == len(FILES) == 18 and not set(FILES).intersection(EXCLUDED)
    assert workers == expected, sorted(workers ^ expected)
    print(
        f"Inventory: {len(files)} Python files, {len(workers)} workers, "
        f"{len(FILES)} candidates, {len(EXCLUDED)} excluded"
    )


def tool(fn, **args):
    return {"name": fn, "args": args}


def steps(key):
    first = ["Welcome", "One"]
    second = ["Two"]
    if key.endswith("basic_agent.py"):
        first = [
            "Welcome",
            tool("lookup_weather", location="London", latitude="51", longitude="0"),
            "Sunny",
        ]
        second = [tool("lookup_weather", location="Bad"), "Missing coordinates"]
    if key.endswith("otel_trace.py"):
        return [
            [
                "Weather in Paris?",
                ["Welcome", tool("lookup_weather", location="Paris"), "Sunny"],
            ],
            ["What was the temperature?", ["70 degrees."]],
        ]
    if key.startswith("drive_thru"):
        first = [tool("order_regular_item", item_id="fries", size="M"), "Added"]
        second = [tool("list_order_items"), "Cart"]
    if key.startswith("frontdesk"):
        first = ["Welcome", tool("get_current_time"), "Today"]
    if key.startswith("hotel_"):
        first = [
            "Welcome",
            "[]",
            tool("lookup_policy", topic="cancellation"),
            "Policy",
            "[]",
        ]
        second = ["Follow up", "[]"]
    if key.startswith("data_capture"):
        first = ["Hello", tool("collect_name"), "Name?"]
        second = [
            tool("update_name", first_name="Ada", last_name="Example"),
            "Correct?",
        ]
        return [
            ["hello", first],
            ["Ada Example", second],
            ["yes", [tool("confirm_name"), "Captured"]],
            ["thanks", ["OK"]],
        ]
    if key.startswith("survey"):
        second = [tool("record_intro", name="Ada", intro_notes="Engineer"), "Email?"]
        return [["hello", first], ["Ada, engineer", second]]
    if key.startswith("healthcare"):
        return [
            ["hello", ["Welcome", tool("retrieve_available_doctors"), "Doctors"]],
            ["again", [tool("retrieve_available_doctors"), "Doctors again"]],
        ]
    if "/mcp/" in key:
        first = ["Hello", tool("get_weather", location="Paris"), "Sunny"]
    if "llamaindex" in key:
        first = (
            [tool("query_info", query="LiveKit"), "Context"]
            if "query_engine" in key
            else []
        )
        if "chat_engine" in key:
            second = []
        if "retrieval" in key:
            first = ["Context"]
    if key == "agent_transfer.py":
        return [
            ["Please be verbose", [tool("change_agent")]],
            ["Describe the ocean", ["The ocean is a vast expanse of water."]],
            ["Be brief again", [tool("change_agent")]],
            ["Describe the sky", ["Blue."]],
        ]
    if key == "state_tracking.py":
        return [
            ["hello", ["Welcome", tool("adjust_rapport", delta=12), "Greetings"]],
            ["start over", [tool("return_to_main"), "Again"]],
            ["continue", ["OK"]],
        ]
    if key.startswith("warm-transfer"):
        first = ["Hello", tool("transfer_to_human"), "Follow up"]
    return [["hello", first], ["again", second]]


def script():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from demo import script as make_model
    from livekit.agents import NOT_GIVEN
    from livekit.agents.llm.utils import build_legacy_openai_schema

    def describe(tool):
        if hasattr(tool.info, "raw_schema"):
            return tool.info.raw_schema
        return build_legacy_openai_schema(tool, internally_tagged=True)

    model = make_model()
    model.inputs = []
    chat = model.chat

    def observe(*, chat_ctx, tools=None, **kwargs):
        model.inputs.append(
            dict(
                history=history(chat_ctx.to_dict()),
                tools=sorted(tool.info.name for tool in tools or []),
                schemas=json.loads(
                    json.dumps([describe(tool) for tool in tools or []])
                ),
                choice="(unset)"
                if kwargs.get("tool_choice") is NOT_GIVEN
                else kwargs.get("tool_choice"),
            )
        )
        return chat(chat_ctx=chat_ctx, tools=tools, **kwargs)

    model.chat = observe
    return model


def offline_model(file):
    """Install only test providers and local network limits in this child."""

    def guard(event, args):
        if event == "socket.connect" and args[1][0] not in ("127.0.0.1", "::1"):
            raise PermissionError("nonlocal IO")
        if event == "socket.getaddrinfo" and args[0] not in (
            "localhost",
            "127.0.0.1",
            "::1",
            b"localhost",
            b"::1",
            b"127.0.0.1",
        ):
            raise PermissionError("nonlocal name")

    sys.addaudithook(guard)
    for key in ("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "OPENAI_API_KEY"):
        os.environ.pop(key, None)
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    os.environ.pop("CAL_API_KEY", None)
    model = script()
    if str(file).endswith("/llamaindex-rag/retrieval.py"):
        from livekit.plugins import openai

        os.environ["OPENAI_API_KEY"] = "local"  # eager, unused TTS constructor
        openai.LLM = lambda *a, **kw: model
    if "llamaindex-rag" in str(file):
        os.environ["IS_TESTING"] = "1"
        from llama_index.core import Settings
        from llama_index.core.embeddings import MockEmbedding
        from llama_index.core.llms import MockLLM

        Settings.embed_model = MockEmbedding(embed_dim=16)
        Settings.llm = MockLLM(max_tokens=12)
        Settings.tokenizer = lambda s: s.split()
    return model


def fixture(folder):
    """Load a single turn's script in the real worker subprocess."""
    folder = Path(folder)
    key, frames = json.loads((folder / "script.json").read_text())
    model = offline_model(key)

    class Frames(list):
        def pop(self, index=-1):
            frame = super().pop(index)
            (folder / "remaining").write_text(str(len(self)))
            return frame

    model.frames = Frames(frames)
    (folder / "remaining").write_text(str(len(frames)))
    chat = model.chat

    def record(**kwargs):
        stream = chat(**kwargs)
        (folder / "inputs.json").write_text(json.dumps(model.inputs))
        return stream

    model.chat = record
    (folder / "inputs.json").write_text("[]")
    return lambda *args, **kw: model


async def reference(file, seq, model, calendar=None, observer=None):
    # Independent entrypoint harness, continuous session and SDK history.
    import runpy

    from livekit import agents, plugins
    from pydantic import TypeAdapter

    sessions = []
    registered = []

    class Roomless(agents.AgentSession[TypeVar("T")]):
        async def _update_activity(self, agent, **kw):
            agent._tts = agent._stt = agent._vad = agents.NOT_GIVEN
            return await super()._update_activity(agent, **kw)

        def __init__(self, **kw):
            for k in (
                "tts",
                "stt",
                "vad",
                "turn_handling",
                "stt_context_options",
                "expressive",
                "turn_detection",
            ):
                kw.pop(k, None)
            kw["llm"] = model
            super().__init__(turn_handling={"turn_detection": None}, **kw)
            sessions.append(self)

        async def start(self, agent, **kw):
            await (await super().start(agent=agent, record=False, capture_run=True))

    agents.AgentSession = Roomless
    agents.cli.run_app = lambda s: registered.append(s)
    agents.inference.LLM = lambda *a, **kw: model
    agents.inference.llm_from_model_string = lambda *a, **kw: model

    async def noop(*a, **kw):
        pass

    if file.name == "otel_trace.py":
        os.environ["LIVEKIT_API_KEY"] = os.environ["LIVEKIT_API_SECRET"] = "local"
    else:
        agents.inference.STT = agents.inference.TTS = lambda *a, **kw: None

    class Detector:
        def __init__(self, **kwargs):
            pass

    agents.inference.TurnDetector = Detector
    agents.BackgroundAudioPlayer = lambda **kw: NS(start=noop)
    plugins.deepgram = NS(STT=lambda **kw: None)
    plugins.silero = NS(VAD=NS(load=lambda: None))
    agents.get_job_context = agents.job.get_job_context = lambda required=True: (
        ctx if required else None
    )
    plugins.ai_coustics = NS(
        audio_enhancement=lambda **kw: None, EnhancerModel=NS(QUAIL_VF_S="")
    )
    plugins.noise_cancellation = NS(BVCTelephony=lambda: None)
    runpy.run_path(str(file), run_name="__main__")
    (server,) = registered
    entry = getattr(server, "_entrypoint_fnc", None) or server.entrypoint_fnc
    ctx = NS(
        log_context_fields={},
        room=NS(
            name="test",
            local_participant=NS(
                set_attributes=noop, register_rpc_method=lambda *a: lambda f: f
            ),
            remote_participants={},
            on=lambda *a: lambda f: f,
        ),
        job=NS(metadata="{}"),
        connect=noop,
        proc=NS(userdata={}),
        simulation_context=lambda: None,
        add_shutdown_callback=lambda f: None,
    )
    prewarm = getattr(server, "prewarm_fnc", None) or getattr(server, "setup_fnc", None)
    if prewarm:
        prewarm(ctx.proc)
    result = []
    seen = set()
    for i, (text, frames) in enumerate(seq):
        model.inputs = []
        model.frames = frames.copy()
        if i == 0:
            await entry(ctx)
            (session,) = sessions
            if observer:
                observer.seed(session, ctx)
            if calendar is not None:
                # Match the randomized availability input only. The continuous
                # agent builds its own offered-slot map from its real tool.
                from calendar_api import AvailableSlot, FakeCalendar
                from datetime import datetime

                cal = session.userdata.cal
                assert type(cal) is FakeCalendar and cal.tz.key == calendar["zone"]
                cal._slots[:] = [
                    AvailableSlot(datetime.fromisoformat(t).astimezone(cal.tz), d)
                    for t, d in calendar["slots"]
                ]
        await session.run(user_input=text)
        items = [x for x in session.history.items if x.id not in seen]
        seen.update(x.id for x in items)
        data = session._userdata

        def project(v):
            if calendar is not None and v is session.userdata:
                assert not v.cal.scheduled_appointments
                return dict(
                    zone=v.cal.tz.key,
                    slots=[
                        [s.start_time.isoformat(), s.duration_min] for s in v.cal._slots
                    ],
                    unavailable=v.slot_unavailable_count,
                )
            if type(v).__name__ == "FakeDatabase":
                return json.loads(
                    json.dumps(
                        dict(patients=v.patient_records, doctors=v.doctor_records),
                        default=lambda x: x.isoformat(),
                    )
                )
            if dataclasses.is_dataclass(v):
                return {
                    f.name: project(getattr(v, f.name))
                    for f in dataclasses.fields(v)
                    if not callable(getattr(v, f.name))
                }
            if hasattr(v, "serialize") and hasattr(type(v), "from_bytes"):
                return dict(
                    resource=f"{type(v).__module__}:{type(v).__qualname__}",
                    sha256=hashlib.sha256(v.serialize()).hexdigest(),
                )
            return TypeAdapter(type(v)).dump_python(v, mode="json")

        instructions = session.current_agent.instructions
        row = dict(
            agent=type(session.current_agent).__qualname__,
            agent_id=session.current_agent.id,
            active_tools=[tool.id for tool in session.current_agent.tools],
            instructions=instructions
            if isinstance(instructions, str)
            else vars(instructions),
            userdata=observer.project(session) if observer else project(data),
            model_inputs=model.inputs,
            history=history(session.current_agent.chat_ctx.to_dict()),
            session_history=history(session.history.to_dict()),
            events=[],
        )
        if calendar is not None and row["agent"] == "FrontDeskAgent":
            row["offers"] = list(session.current_agent._slots_map)
        for x in items:
            if x.type == "message":
                row["events"].append(["message", x.role, x.text_content])
            if x.type == "function_call":
                row["events"].append(["call", x.name, json.loads(x.arguments)])
            if x.type == "function_call_output":
                row["events"].append(["output", x.name, x.output, x.is_error])
            if x.type == "agent_handoff":
                row["events"].append(["handoff", x.new_agent_id])
        assert not model.frames and not model.missing, (
            "frames",
            model.frames,
            model.missing,
        )
        result.append(row)
    return result


def history(ctx):
    return [
        {
            k: x[k]
            for k in (
                "type",
                "role",
                "content",
                "name",
                "arguments",
                "output",
                "is_error",
                "old_agent_id",
                "new_agent_id",
                "instructions",
                "tools_added",
                "tools_removed",
            )
            if k in x
        }
        for x in ctx["items"]
    ]


def extract(result):
    out = []
    for e in result["events"]:
        if e["type"] == "message":
            out.append(["message", e["role"], e["text"]])
        if e["type"] == "tool_call":
            out.append(["call", e["name"], json.loads(e["arguments"])])
        if e["type"] == "tool_output":
            out.append(["output", e["name"], e["output"], e["error"]])
        if e["type"] == "handoff":
            out.append(["handoff", e["agent"]])
    mem = result["state"]["memory"]
    ctx = mem["chat_ctx"]
    cumulative = [
        ctx["items"][i] if isinstance(i, int) else i for i in ctx["session_items"]
    ]
    assert result["messages"] == [
        e[2] for e in out if e[:2] == ["message", "assistant"]
    ]
    return dict(
        agent=mem["agent"].split(":")[-1],
        agent_id=ctx["current"]["id"],
        active_tools=ctx["current"]["tools"],
        history=history(ctx),
        session_history=history({"items": cumulative}),
        instructions=mem["instructions"],
        userdata=mem["userdata"],
        model_inputs=result["model_inputs"],
        events=out,
    )


def continuous(file, payload):
    p = subprocess.run(
        [sys.executable, __file__, "reference", str(file)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=35,
        cwd=file.parent,
    )
    if os.getenv("GATE_DEBUG"):
        print(p.stderr[-2500:], flush=True)
    if p.returncode or "\nGATE " not in p.stdout:
        raise ValueError(p.stderr.strip()[-480:])
    return json.loads(p.stdout.split("\nGATE ")[-1])


def exercise(file, key, codec=None):
    import secrets

    from jsonschema import Draft202012Validator
    from livetxt.core import TurnError, run_turn

    schema = Path(__file__).resolve().parents[2] / "docs/v1-run.schema.json"
    validator = Draft202012Validator(json.loads(schema.read_text()))
    before = file.read_bytes()
    secret = secrets.token_bytes(32)
    seq = steps(key)
    frontdesk = key.startswith("frontdesk/") and codec is not None
    if frontdesk:
        seq = [
            [
                "What is open next month?",
                ["Welcome", tool("list_available_slots", range="+1month"), "Options"],
            ],
            [
                "Only the next two weeks",
                [tool("list_available_slots", range="+2week"), "Shorter list"],
            ],
            [
                "Try a nonexistent slot",
                [
                    tool("schedule_appointment", slot_id="unknown"),
                    "Please choose a slot.",
                ],
            ],
        ]
    task_inputs = None
    if key.startswith(("survey/", "data_capture_sim/")):
        # A continuous SDK session can finish the suspended parent call later.
        # Verify that path even when LiveTxt must refuse at the first boundary.
        reference = continuous(file, seq)
        agents = [row["agent"] for row in reference]
        outputs = [
            event
            for row in reference
            for event in row["events"]
            if event[0] == "output"
        ]
        assert all(not event[3] for event in outputs), outputs
        if key.startswith("survey/"):
            assert agents == ["IntroTask", "GetEmailTask"], agents
            assert [e[1] for e in outputs] == ["record_intro"], outputs
            # Startup suspends before the first user message is fed to the SDK.
            task_inputs = reference[0]["model_inputs"][:1]
        else:
            assert agents == ["GetNameTask"] * 2 + ["DataCaptureAgent"] * 2, agents
            assert [e[1] for e in outputs] == [
                "update_name",
                "confirm_name",
                "collect_name",
            ], outputs
            assert "Ada Example" in outputs[-1][2], outputs
            assert "confirm_name" not in reference[0]["model_inputs"][-1]["tools"]
            assert "confirm_name" in reference[2]["model_inputs"][0]["tools"]
            # The parent call is only committed after the child completes.
            for i, row in enumerate(reference):
                parent = [
                    item["type"]
                    for item in row["session_history"]
                    if item.get("name") == "collect_name"
                ]
                assert parent == (
                    [] if i < 2 else ["function_call", "function_call_output"]
                ), parent
            task_inputs = reference[0]["model_inputs"]
        assert task_inputs
        print(key, "continuous SDK", " -> ".join(agents), flush=True)

    def conflict(req, factory):
        try:
            run_turn(
                file,
                req,
                key=secret,
                model_factory=factory,
                userdata_codec=codec,
                defer_transfers=codec is not None and not frontdesk,
            )
        except TurnError as exc:
            assert exc.status == 409, exc
            return
        raise AssertionError("Changed retry or foreign state accepted")

    def cold(req, frames=None):
        validator.validate(req)
        if frames is None:
            frames = seq[int(req["id"])][1]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "script.json").write_text(json.dumps([key, frames]))
            factory = folder / "factory.py"
            factory.write_text(
                "from runpy import run_path\n"
                f"create_model = run_path({str(Path(__file__).resolve())!r})"
                f"['fixture']({tmp!r})\n"
            )
            try:
                body = run_turn(
                    file,
                    req,
                    key=secret,
                    model_factory=factory,
                    userdata_codec=codec,
                    defer_transfers=codec is not None and not frontdesk,
                )
            except TurnError as exc:
                if task_inputs and "suspended AgentTask" in str(exc):
                    assert exc.status == 422 and req["id"] == (
                        "3" if frontdesk else "0"
                    )
                    inputs = json.loads((folder / "inputs.json").read_text())
                    assert inputs == task_inputs, "divergence before task suspension"
                    assert int((folder / "remaining").read_text()) == len(frames) - len(
                        inputs
                    )
                if codec is None and req["id"] == "0" and req["conversation"] == "test":
                    check_refusal(key, exc.status, str(exc))
                    raise InitialRefusal(str(exc)) from exc
                raise
            validator.validate(body)
            inputs = json.loads((folder / "inputs.json").read_text())
            assert (folder / "remaining").read_text() == "0"
            assert len(inputs) == len(frames), (len(inputs), len(frames))
            retry = dict(req, state=json.loads(json.dumps(body["state"])))
            # Any accidental re-execution of a retry must fail the gate.
            factory.write_text('raise RuntimeError("Retry started a worker")')
            assert (
                run_turn(
                    file,
                    retry,
                    key=secret,
                    model_factory=factory,
                    userdata_codec=codec,
                    defer_transfers=codec is not None and not frontdesk,
                )
                == body
            )
            conflict(dict(retry, input="changed"), factory)
            conflict(dict(retry, conversation="other"), factory)
            return dict(body, model_inputs=inputs)

    if key.endswith("/basic_agent.py"):
        from concurrent.futures import ThreadPoolExecutor

        def concurrent(user):
            script = [[f"{user} {text}", frames] for text, frames in seq]
            prior = None
            actual = []
            for i, (text, _) in enumerate(script):
                request = dict(input=text, id=str(i), conversation=user, state=prior)
                response = cold(request)
                actual.append(extract(response))
                prior = response["state"]
            assert actual == continuous(file, script), "divergence in concurrent user"

        with ThreadPoolExecutor(2) as pool:
            list(pool.map(concurrent, ["Alice", "Bob"]))
        print("Concurrent SDK comparison passed", flush=True)
    rows = []
    replies = []
    state = None
    for i, (text, frames) in enumerate(seq):
        body = cold(dict(input=text, id=str(i), conversation="test", state=state))
        state = body["state"]
        replies.append(dict(messages=body["messages"], events=body["events"]))
        rows.append(extract(body))
        if frontdesk:
            rows[-1]["offers"] = state["memory"]["chat_ctx"]["current"]["data"]
    # Old IDs must still resolve after a handoff without rolling back state.
    for i, result in enumerate(replies[:-1]):
        retry = dict(input=seq[i][0], id=str(i), conversation="test", state=state)
        assert run_turn(
            file,
            retry,
            key=secret,
            model_factory=Path(__file__),
            userdata_codec=codec,
            defer_transfers=codec is not None and not frontdesk,
        ) == dict(result, state=state), "divergence on delayed retry"
        conflict(dict(retry, input="changed"), Path(__file__))
    for (text, frames), row in zip(seq, rows):
        tools = [f["name"] for f in frames if isinstance(f, dict)]
        assert [e[1] for e in row["events"] if e[0] == "call"] == tools, row["events"]
        if tools:
            outputs = [e for e in row["events"] if e[0] == "output"]
            error_expected = (text == "again" and "basic_agent" in key) or (
                frontdesk and text == "Try a nonexistent slot"
            )
            assert len(outputs) == len(tools) and all(
                e[3] == error_expected for e in outputs
            ), outputs
    if "/mcp/" in key:
        assert any(e[0] == "output" and "70°F" in e[2] for e in rows[0]["events"]), (
            rows[0]["events"]
        )
    if key.startswith("hotel_"):
        policy = (
            (file.parent / "policies/cancellation.md")
            .read_text()
            .partition("\n")[2]
            .strip()
        )
        assert any(e[0] == "output" and e[2] == policy for e in rows[0]["events"])
        assert rows[0]["userdata"]["db"] == rows[1]["userdata"]["db"]
    if key.endswith("otel_trace.py"):
        assert all(row["agent"] == "Kelly" for row in rows)
        assert any(
            e[:3]
            == ["output", "lookup_weather", "sunny with a temperature of 70 degrees."]
            for e in rows[0]["events"]
        )
        try:
            cold(
                dict(
                    input="Transfer me to Alloy",
                    id="2",
                    conversation="test",
                    state=state,
                ),
                [tool("transfer_to_alloy"), "Transfer failed"],
            )
        except TurnError as exc:
            assert exc.status == 422 and "Realtime model unavailable" in str(exc), exc
            print("Realtime handoff refused before initialization", flush=True)
        else:
            raise AssertionError("Realtime transfer unexpectedly succeeded")
    if frontdesk:
        offered = []
        for row in rows[:2]:
            (output,) = [e[2] for e in row["events"] if e[0] == "output"]
            offered.append([line.split()[0] for line in output.splitlines()])
        assert set(offered[1]) < set(offered[0]) and offered[1]
        assert all(row["offers"] == offered[0] for row in rows)
        assert any(
            e[0] == "output" and "slot unknown was not found" in e[2]
            for e in rows[2]["events"]
        )
        old = next(k for k in offered[0] if k not in offered[1])
        attempt = [
            "Book the later option",
            [tool("schedule_appointment", slot_id=old), "Your email?"],
        ]
        expected = continuous(
            file, {"calendar": rows[0]["userdata"], "seq": [*seq, attempt]}
        )
        pending = expected.pop()
        assert pending["agent"] == "GetEmailTask"
        task_inputs = pending["model_inputs"]
        assert len(task_inputs) == 2
        try:
            cold(
                dict(input=attempt[0], id="3", conversation="test", state=state),
                attempt[1],
            )
        except TurnError as exc:
            assert exc.status == 422 and "suspended AgentTask" in str(exc), exc
        else:
            raise AssertionError("Selection failed to reach email collection")
    else:
        expected = continuous(file, seq)
    assert before == file.read_bytes()
    if key.startswith("drive_thru"):
        for group in (rows, expected):
            (uid,) = group[0]["userdata"]["order"]["items"]
            normalized = json.loads(json.dumps(group).replace(uid, "<order>"))
            group[:] = normalized
    if key.startswith("healthcare"):
        rows = json.loads(json.dumps(rows))
        for group in (rows, expected):
            amounts = [
                [
                    row.pop("outstanding_balance")
                    for row in r["userdata"]["database"]["patients"]
                ]
                for r in group
            ]
            assert amounts[0] == amounts[1] and len(amounts[0]) == 2
        try:
            cold(
                dict(input="Transfer", id="2", conversation="test", state=state),
                [tool("transfer_to_human"), "Unavailable"],
            )
        except TurnError as exc:
            assert exc.status == 422 and "WarmTransferTask" in str(exc), exc
        else:
            raise AssertionError("Transfer did not fail closed")
    if rows != expected:
        for i, (a, b) in enumerate(zip(rows, expected, strict=True)):
            assert a.keys() == b.keys(), f"divergence {i} fields"
            for k in a:
                if a[k] != b[k]:
                    raise AssertionError(
                        f"divergence {i} {k} {str(a[k])[:220]} != {str(b[k])[:220]}"
                    )
    assert all(
        any(e[:2] == ["message", "assistant"] and e[2] for e in r["events"])
        for r in rows
    ), "empty answer"
    if key == "agent_transfer.py":
        # update_agent() inside a tool is distinct from returning an Agent.
        # Require an actual class change and an ordinary cold turn in each role.
        assert [row["agent"] for row in rows] == [
            "LongAgent",
            "LongAgent",
            "ShortAgent",
            "ShortAgent",
        ]
        greetings = [
            "Hi. It's Short agent.",
            "Salutations! It is I, your friendly neighborhood long agent.",
        ]
        assert [
            [e[2] for e in row["events"] if e[:2] == ["message", "assistant"]]
            for row in rows
        ] == [greetings, seq[1][1], greetings[:1], seq[3][1]]
        assert [e for row in rows for e in row["events"] if e[0] != "message"] == [
            ["handoff", "short_agent"],
            ["call", "change_agent", {}],
            ["output", "change_agent", "", False],
            ["handoff", "long_agent"],
            ["call", "change_agent", {}],
            ["output", "change_agent", "", False],
            ["handoff", "short_agent"],
        ]
    if key == "state_tracking.py":
        assert (
            any(e[0] == "handoff" for e in rows[1]["events"])
            and rows[-1]["userdata"]["rapport"] == 12
        )
    return rows


REFUSALS = {
    "data_capture_sim/agent.py": "suspended AgentTask",
    "drive_thru/agent.py": "Background audio",
    "frontdesk/agent.py": "FakeCalendar",
    "healthcare/agent.py": "WarmTransferTask",
    "survey/agent.py": "suspended AgentTask",
    "voice_agents/gpt_live_decisions.py": "Realtime model",
    "warm-transfer/twilio_connector_warm_transfer.py": "TwilioConnectorWarmTransferTask",
    "warm-transfer/warm_transfer.py": "WarmTransferTask",
}


# These workers require media even on the first scripted turn. A successful
# text response here would mean the required refusal was lost.
MEDIA = {
    "drive_thru/agent.py",
    "voice_agents/gpt_live_decisions.py",
    "warm-transfer/twilio_connector_warm_transfer.py",
    "warm-transfer/warm_transfer.py",
}


class InitialRefusal(Exception):
    pass


def check_refusal(key, status, message):
    if status != 422 or key not in REFUSALS or REFUSALS[key] not in message:
        raise AssertionError(f"unexpected {status} for {key}: {message}")


def measurements(key, rows):
    if key in MEDIA:
        raise AssertionError(f"Missing required media refusal for {key}")
    events = [e for row in rows for e in row["events"]]
    return {
        "outcome": "matched",
        "turns": len(rows),
        "scripted_calls": sum(len(row["model_inputs"]) for row in rows),
        "tools": sum(e[0] == "call" for e in events),
        "tool_errors": sum(e[0] == "output" and e[3] for e in events),
        "handoffs_after_start": max(0, sum(e[0] == "handoff" for e in events) - 1),
        "rag_doubles": "llamaindex-rag" in key,
    }


def unpack(archive, base):

    assert (
        hashlib.sha256(archive.read_bytes()).hexdigest()
        == "558a416d9eedbf2dc108882fac79c8314c89aececc517f6ea721b7b418b9159b"
    )
    with tarfile.open(archive) as src:
        for m in src:
            bits = Path(m.name).parts
            if m.isfile() and bits[1:2] == ("examples",) and ".." not in bits:
                file = base.joinpath(*bits[2:])
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(src.extractfile(m).read())
    inventory(base)


def gate(archive, select):
    with tempfile.TemporaryDirectory() as folder:
        base = Path(folder)
        unpack(archive, base)
        if select == ["--inventory"]:
            for key in FILES:
                print("candidate", key)
            for key, reason in EXCLUDED.items():
                print("excluded", key, reason)
            return
        extras = {
            "state_tracking.py": (
                os.getenv("LIVETXT_STATE_EXAMPLE"),
                "a5ef7a2ed1d6015412cef628e18beff21b291208f0241a60859493f34f863602",
            ),
            "agent_transfer.py": (
                os.getenv("LIVETXT_TRANSFER_EXAMPLE"),
                "8466d8264a7b671f70795945998d89fd9bd197f0ef499963e8a3319322c60324",
            ),
        }
        original = {
            f: hashlib.sha256(f.read_bytes()).digest() for f in base.rglob("*.py")
        }
        results = {}
        configured = {}
        passed = []
        refused = []
        failures = []
        required = [
            k
            for k in FILES + [k for k, (path, _) in extras.items() if path]
            if not select or any(t in k for t in select)
        ]
        if not required:
            raise SystemExit("No matching upstream examples")
        for key in required:
            file = base / key
            if key in extras:
                path, digest = extras[key]
                file.write_bytes(Path(path).read_bytes())
                assert hashlib.sha256(file.read_bytes()).hexdigest() == digest
            server = None
            try:
                if "/mcp/" in key:
                    import selectors
                    import time

                    server = subprocess.Popen(
                        [sys.executable, "-u", str(file.parent / "server.py")],
                        stderr=subprocess.PIPE,
                        env={
                            **os.environ,
                            "PYTHONPATH": os.getenv("MCP_SERVER_LIB", ""),
                        },
                    )
                    timeout = time.monotonic() + 15
                    with selectors.DefaultSelector() as ready:
                        ready.register(server.stderr, selectors.EVENT_READ)
                        data = b""
                        while b"Uvicorn running" not in data:
                            if server.poll() is not None or not ready.select(
                                max(0, timeout - time.monotonic())
                            ):
                                raise RuntimeError(data[-160:])
                            data += os.read(server.stderr.fileno(), 4096)
                rows = exercise(file, key)
                results[key] = measurements(key, rows)
                passed.append(key)
                print(key, results[key], flush=True)
            except InitialRefusal as exc:
                refused.append(key)
                results[key] = {
                    "outcome": "required_media_refusal"
                    if key in MEDIA
                    else "compatibility_gap",
                    "status": 422,
                    "reason": REFUSALS[key],
                }
                print(key, "refused", 422, str(exc), flush=True)
            except Exception as exc:
                failures.append(key)
                print(
                    key,
                    "divergence" if "divergence" in str(exc) else "failure",
                    type(exc).__name__,
                    str(exc).replace("\n", " ")[-350:],
                    flush=True,
                )
            finally:
                if server is not None:
                    server.terminate()
                    server.wait(timeout=10)
            if key in {"frontdesk/agent.py", "healthcare/agent.py"}:
                codec = Path(__file__).with_name(key.split("/")[0] + "_codec.py")
                try:
                    configured[key] = measurements(key, exercise(file, key, codec))
                    configured[key]["codec_sha256"] = hashlib.sha256(
                        codec.read_bytes()
                    ).hexdigest()
                    print("Configured lookup matched", key, flush=True)
                except Exception as exc:
                    failures.append("configured " + key)
                    print(
                        "Configured failure",
                        key,
                        type(exc).__name__,
                        str(exc)[:250],
                        flush=True,
                    )
        assert all(
            hashlib.sha256(f.read_bytes()).digest() == h for f, h in original.items()
        )
        print("Verified source files", len(original))
        for label, group in (("Archive", FILES), ("Supplemental", extras)):
            selected = set(required).intersection(group)
            if selected:
                print(
                    label,
                    "matched",
                    len(selected.intersection(passed)),
                    "of",
                    len(selected),
                )
        print("Expected refusals", len(refused), "unexpected failures", len(failures))
        report = {
            "sdk": version("livekit-agents"),
            "gate_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            "archive": {k: v for k, v in results.items() if k in FILES},
            "supplemental": {k: v for k, v in results.items() if k in extras},
            "configured": configured,
            "unexpected_failures": failures,
        }
        print("GATE_REPORT", json.dumps(report, sort_keys=True))
        if failures:
            raise SystemExit(2)
        if refused:
            raise SystemExit(1)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Gate requires assertions")
    if sys.argv[1] != "reference":
        gate(Path(sys.argv[1]), sys.argv[2:])
    else:
        file = Path(sys.argv[2])
        sys.path.insert(0, str(file.parent))
        payload = json.load(sys.stdin)
        model = offline_model(file)
        if isinstance(payload, dict):
            coro = reference(file, payload["seq"], model, payload["calendar"])
        else:
            coro = reference(file, payload, model)
        # Observe the live turn before loop shutdown cancels nested tasks and
        # potentially triggers follow-up LLM requests in the parent agent.
        loop = asyncio.new_event_loop()
        result = loop.run_until_complete(asyncio.wait_for(coro, 15))
        assert not model.frames and not model.missing, (
            "frames",
            model.frames,
            model.missing,
        )
        print("\nGATE " + json.dumps(result), flush=True)
        os._exit(0)
