"""Black-box release tests using the actual CLI, processes and SDK, offline."""

import json
import os
import secrets
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from livetxt.core.cli import package, preflight

ROOT = Path(__file__).resolve().parents[2]
WORKER = ROOT / "worker.py"


@contextmanager
def server(worker):
    cmd = [sys.executable, "-m", "livetxt.cli", "dev", str(worker), "--port", "0"]
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            "LIVETXT_TOKEN",
            "LIVEKIT_API_KEY",
            "LIVEKIT_API_SECRET",
            "OPENAI_API_KEY",
        )
    }
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, env=env, text=True)
    try:
        line = proc.stdout.readline()
        assert line.startswith("LiveKit SDK | http://127.0.0.1:"), line
        url = line.strip().split(" | ")[1]

        def send(request, status=200):
            response = httpx.post(url, json=request, trust_env=False, timeout=100)
            assert response.status_code == status, response.text[:500]
            result = response.json()
            if status != 200:
                assert "state" not in result
            return result

        yield send
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_cli_cold_restart_concurrency_handoff(monkeypatch):
    monkeypatch.setenv("LIVETXT_KEY", secrets.token_hex(32))
    original = WORKER.read_bytes()
    alice = dict(conversation="Alice", id="one", input="add 2")
    bob = dict(alice, conversation="Bob", input="add 8")
    with server(WORKER) as send, ThreadPoolExecutor(3) as pool:
        a, b, duplicate = pool.map(send, [alice, bob, alice])
        assert a == duplicate
        assert a["messages"] == ["Welcome to the shop", "Result 2"]
        assert b["messages"] == ["Welcome to the shop", "Result 8"]
        send(dict(alice, input="add 3"), 409)
    with server(WORKER) as send:
        assert send(dict(alice, state=a["state"])) == a
        send(dict(bob, state=a["state"]), 409)
        tampered = json.loads(json.dumps(a["state"]))
        tampered["memory"]["userdata"]["count"] = 999
        send(dict(alice, state=tampered), 409)
        failure = send(dict(alice, id="failed", input="fail", state=a["state"]), 500)
        assert failure["error"] == "Agent failed"
        error = send(dict(alice, id="two", input="add -1", state=a["state"]))
        assert error["messages"] == ["Result Negative amount"]
        assert any(e.get("error") for e in error["events"])
        handoff = send(dict(alice, id="three", input="account", state=error["state"]))
        assert handoff["messages"] == ["Specialist joined"]
        assert any(
            e["type"] == "handoff" and e["agent"] == "specialist"
            for e in handoff["events"]
        )
    with server(WORKER) as send:
        last = send(dict(alice, id="four", input="check", state=handoff["state"]))
        assert last["messages"] == ["Account for Alice"]
        assert last["state"]["memory"]["userdata"]["count"] == 2
        assert last["state"]["memory"]["agent"].endswith(":Specialist")
    assert original == WORKER.read_bytes()


def test_request_id_and_process_boundary(tmp_path, monkeypatch):
    monkeypatch.setenv("LIVETXT_KEY", secrets.token_hex(32))
    file = tmp_path / "worker.py"
    source = (ROOT / "examples/local/worker.py").read_text()
    file.write_text(
        source.replace(
            "return ctx.userdata.count",
            '''import os, livetxt
        from livekit.agents import get_job_context
        job=get_job_context(required=False)
        assert job is get_job_context() and job.job.id==livetxt.request_id()
        assert not job.room.isconnected()
        header=job.inference_headers["X-LiveKit-Job-ID"]
        assert len(header)==64 and header.isascii() and job.job.id not in header
        from livekit import rtc
        sender=await job.wait_for_participant()
        assert sender is job.room.remote_participants[sender.identity]
        assert sender.kind==rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD
        assert not sender.attributes
        local=job.room.local_participant
        assert local.kind==rtc.ParticipantKind.PARTICIPANT_KIND_AGENT
        await local.set_attributes({"role":"tester"})
        assert local.attributes["role"]=="tester"
        assert "LIVETXT_KEY" not in os.environ
        assert "livetxt.runtime" not in __import__("sys").modules
        return f"{livetxt.request_id()}/{os.getpid()}"''',
        ).replace("-> int:", "-> str:")
    )
    with server(file) as send:
        first = send(dict(conversation="a", id="r1-λ", input="hi"))
        second = send(
            dict(conversation="a", id="r2-λ", input="again", state=first["state"])
        )
    x, y = [
        next(e["output"] for e in row["events"] if e["type"] == "tool_output")
        for row in (first, second)
    ]
    assert (
        x.startswith("r1-λ/")
        and y.startswith("r2-λ/")
        and x.split("/")[1] != y.split("/")[1]
    )


def test_build_boundary(tmp_path):
    worker = tmp_path / "appsrc/agent.py"
    worker.parent.mkdir()
    worker.write_text("from pkg import Router\n")
    (worker.parent / "pkg.py").write_text("class Router: pass")
    (worker.parent / ".env").write_text("SECRET=no")
    root = tmp_path / "bundle"
    root.mkdir()
    package(worker, root)
    assert (root / "app/pkg.py").exists() and not (root / "app/.env").exists()
    assert sorted(p.name for p in (root / "livetxt/core").iterdir()) == [
        "__init__.py",
        "api.py",
        "check.py",
        "compat.py",
        "http.py",
        "policy.py",
        "pool.py",
        "runner.py",
        "state.py",
    ]
    assert "livekit-agents==1.9.2" in (root / "requirements.txt").read_text()
    assert (
        json.loads((root / "wrangler.jsonc").read_text())["containers"][0]["class_name"]
        == "LiveTxt"
    )
    worker.write_text("model = openai.realtime.RealtimeModel()")
    with pytest.raises(ValueError, match="Realtime"):
        preflight(worker)


@pytest.mark.parametrize(
    "source,reason",
    [
        ("rtc.AudioStream(stream)", "audio"),
        ("ctx.api.sip.transfer_sip_participant(request)", "SIP"),
        ("session.start(agent=a,record=True)", "Recording"),
        ("WarmTransferTask(sip_call_to='')", "SIP"),
        ("RealtimeModel()", "Realtime"),
    ],
)
def test_media_refusal(tmp_path, source, reason):
    from livetxt.core import TurnError, run_turn

    path = tmp_path / "worker.py"
    path.write_text(source)
    with pytest.raises(TurnError, match=reason) as err:
        run_turn(
            path,
            dict(conversation="Demo", id="1", input="hi"),
            key=secrets.token_bytes(32),
        )
    assert err.value.status == 422


def test_v1_schema_and_state_version():
    import jsonschema

    from livetxt.core import TurnError, run_turn

    schema = json.loads((ROOT / "docs/v1-run.schema.json").read_bytes())
    key = secrets.token_bytes(32)
    req = dict(conversation="Demo", id="1", input="add 3")
    result = run_turn(WORKER, req, key=key)
    retry = dict(req, state=result["state"])
    assert result["state"]["version"] == 1
    for payload in (req, result, retry, {"error": "test"}):
        jsonschema.validate(payload, schema)
    assert result == run_turn(WORKER, retry, key=key)
    retry["state"]["version"] = 2
    with pytest.raises(TurnError, match="version") as err:
        run_turn(WORKER, retry, key=key)
    assert err.value.status == 409


def test_optional_dataclass_roundtrip():
    from dataclasses import dataclass, field

    from livetxt.core.state import userdata

    @dataclass
    class Child:
        n: int = 1

    @dataclass
    class Parent:
        child: Child | None = field(default_factory=Child)

    assert userdata(Parent(), userdata(Parent(None))).child is None


def test_sdk_private_access_is_quarantined():
    """Guard the library against reintroducing direct private SDK calls."""
    import ast

    core = ROOT / "src/livetxt/core"
    for path in core.glob("*.py"):
        if path.name == "compat.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Attribute):
                attr = node.attr
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"getattr", "setattr", "hasattr"}
                and len(node.args) > 1
                and isinstance(node.args[1], ast.Constant)
            ):
                attr = node.args[1].value
            else:
                continue
            if (
                isinstance(attr, str)
                and attr.startswith("_")
                and not attr.endswith("__")
            ):
                assert ast.unparse(node) == "os._exit", (path.name, ast.unparse(node))


def test_rebuilt_readonly_dependency(tmp_path):
    from livetxt.core import TurnError, run_turn

    worker = tmp_path / "worker.py"
    source = (ROOT / "examples/local/worker.py").read_text()
    worker.write_text(
        source.replace(
            "@dataclass\nclass Counter:",
            """
import os
from dataclasses import field
class Catalog:
    def __init__(self):
        self.contents=os.environ["CATALOG"]
    @classmethod
    def from_bytes(cls,data):
        raise AssertionError("Use the newly initialized instance")
    def serialize(self):
        return self.contents.encode()
@dataclass
class Counter:
    catalog:Catalog=field(default_factory=Catalog)""",
        ).replace(
            "ctx.userdata.count += 1",
            '''ctx.userdata.count += 1
        if os.getenv("MUTATE"): ctx.userdata.catalog.contents="changed"''',
        )
    )
    key = secrets.token_bytes()
    first = dict(id="one", conversation="a", input="read")
    with pytest.MonkeyPatch.context() as env:
        env.setenv("CATALOG", "sensitive catalog data")
        result = run_turn(worker, first, key=key)
        assert "sensitive catalog data" not in json.dumps(result)
        second = dict(first, id="two", state=result["state"])
        assert (
            run_turn(worker, second, key=key)["state"]["memory"]["userdata"]["count"]
            == 2
        )
        env.setenv("MUTATE", "1")
        with pytest.raises(TurnError, match="changed during") as error:
            run_turn(worker, second, key=key)
        assert error.value.status == 422
        env.delenv("MUTATE")
        env.setenv("CATALOG", "different")
        with pytest.raises(TurnError, match="differs from signed") as error:
            run_turn(worker, second, key=key)
        assert error.value.status == 422


def test_recording_options_are_refused(tmp_path):
    from livetxt.core import TurnError, run_turn

    path = tmp_path / "worker.py"
    path.write_text(
        (ROOT / "examples/local/worker.py")
        .read_text()
        .replace("room=ctx.room", "room=ctx.room,record={'audio':True}")
    )
    with pytest.raises(TurnError, match="Recording") as err:
        run_turn(
            path, dict(id="a", conversation="b", input="hi"), key=secrets.token_bytes()
        )
    assert err.value.status == 422


def test_callable_resource_requires_rebuild():
    from dataclasses import dataclass
    from typing import Any

    from livetxt.core.state import Unsupported, userdata

    class Catalog:
        def __call__(self):
            return "lookup"

        @classmethod
        def from_bytes(cls, raw):
            return cls()

        def serialize(self):
            return b"read-only"

    @dataclass
    class Data:
        catalog: Any

    saved = userdata(Data(Catalog()))
    assert saved["catalog"]["sha256"]
    assert userdata(Data(Catalog()), saved).catalog() == "lookup"
    for replacement in (None, {}, {"nested": 0}):
        with pytest.raises(Unsupported, match="initializer"):
            userdata(Data(replacement), saved)


@pytest.mark.parametrize(
    "suspend, mutate", [(True, False), (False, False), (False, True)]
)
def test_nested_task_turn_boundary(tmp_path, suspend, mutate):
    from livetxt.core import TurnError, run_turn

    worker = tmp_path / "worker.py"
    source = (ROOT / "examples/local/worker.py").read_text()
    worker.write_text(
        source.replace(
            "class Assistant(Agent):",
            """from livekit.agents import AgentTask

class Check(AgentTask[int]):
    def __init__(self):
        super().__init__(instructions="Check")

    async def on_enter(self):
        if SUSPEND:
            await self.session.say("Waiting for more input")
        else:
            self.complete(1)

class Assistant(Agent):""".replace("SUSPEND", str(suspend)),
        )
        .replace("ctx.userdata.count += 1", "ctx.userdata.count += await Check()")
        .replace(
            'if last.type == "function_call_output":',
            """if last.type == "function_call_output":
            from pathlib import Path
            Path("followup").touch()""",
        )
    )
    if mutate:
        worker.write_text(
            worker.read_text().replace(
                "ctx.userdata.count += await Check()",
                "self.visits = 1\n        ctx.userdata.count += await Check()",
            )
        )
    request = dict(id="1", conversation="task", input="count")
    key = secrets.token_bytes(32)
    if mutate:
        with pytest.raises(TurnError, match="Agent fields changed") as error:
            run_turn(worker, request, key=key)
        assert error.value.status == 422
    elif suspend:
        with pytest.raises(TurnError, match="suspended AgentTask") as error:
            run_turn(worker, request, key=key)
        assert error.value.status == 422
    else:
        result = run_turn(worker, request, key=key)
        assert result["state"]["memory"]["userdata"] == {"count": 1}
        assert result["messages"] == ["1. count"]
        resumed = run_turn(
            worker, dict(request, id="2", state=result["state"]), key=key
        )
        assert resumed["state"]["memory"]["userdata"] == {"count": 2}
        assert resumed["messages"] == ["2. count"]
    assert (tmp_path / "followup").exists() is not suspend


def test_startup_task_stops_before_post_start_effect(tmp_path):
    from livetxt.core import TurnError, run_turn

    path = tmp_path / "worker.py"
    source = (ROOT / "examples/local/worker.py").read_text()
    path.write_text(
        source.replace(
            "class Assistant(Agent):",
            """from livekit.agents import AgentTask

class Intro(AgentTask[str]):
    async def on_enter(self):
        await self.session.say("Name?")

class Assistant(Agent):
    async def on_enter(self):
        await Intro(instructions="Ask for a name")
""",
        ).replace(
            "room=ctx.room)",
            'room=ctx.room)\n    from pathlib import Path\n    Path("started").touch()',
        )
    )
    with pytest.raises(TurnError, match="suspended AgentTask") as err:
        run_turn(
            path,
            dict(id="1", conversation="task", input="hi"),
            key=secrets.token_bytes(),
        )
    assert err.value.status == 422
    assert not (tmp_path / "started").exists()


def test_restore_keeps_entrypoint_references(tmp_path):
    """Handlers may close over the same userdata containers as session tools."""
    from livetxt.core import run_turn

    worker = tmp_path / "worker.py"
    source = (ROOT / "examples/local/worker.py").read_text()
    source = source.replace(
        "session = AgentSession[Counter](llm=Offline(), userdata=Counter())",
        """seen = []
    data = {"turns": seen}
    session = AgentSession(llm=Offline(), userdata=data)

    @session.on("function_tools_executed")
    def observed(event):
        seen.append("callback")
        data["callbacks"] = data.get("callbacks", 0) + 1""",
    ).replace(
        "ctx.userdata.count += 1\n        return ctx.userdata.count",
        'ctx.userdata["turns"].append("tool")\n        return len(ctx.userdata["turns"])',
    )
    worker.write_text(source)
    key = secrets.token_bytes(32)
    first = dict(id="one", conversation="test", input="count")
    result = run_turn(worker, first, key=key)
    assert result["state"]["memory"]["userdata"] == {
        "turns": ["tool", "callback"],
        "callbacks": 1,
    }
    second = dict(first, id="two", state=result["state"])
    result = run_turn(worker, second, key=key)
    assert result["state"]["memory"]["userdata"] == {
        "turns": ["tool", "callback"] * 2,
        "callbacks": 2,
    }


def test_restore_rebinds_typed_collections():
    from dataclasses import dataclass

    from livetxt.core.state import userdata

    @dataclass
    class Data:
        items: dict[str, list[int]]

    counts = [0, 0, 0]
    items = {"counts": counts, "deleted": []}
    fresh = Data(items)
    previous = Data({"counts": [4], "extra": [5]})
    restored = userdata(fresh, userdata(previous))
    assert restored is fresh and restored.items is items
    assert items["counts"] is counts
    assert restored == previous


def test_restore_cleared_userdata(tmp_path):
    from livetxt.core import run_turn

    worker = tmp_path / "worker.py"
    worker.write_text(
        (ROOT / "examples/local/worker.py")
        .read_text()
        .replace(
            "ctx.userdata.count += 1\n        return ctx.userdata.count",
            """try:
            data = self.session.userdata
        except ValueError:
            return 2
        if data is None:
            return 2
        self.session.userdata = None
        return 1""",
        )
    )
    key = secrets.token_bytes(32)
    req = dict(id="one", conversation="cleared", input="count")
    first = run_turn(worker, req, key=key)
    assert first["messages"] == ["1. count"]
    assert first["state"]["memory"]["userdata"] is None
    second = run_turn(worker, dict(req, id="two", state=first["state"]), key=key)
    assert second["messages"] == ["2. count"]


def test_conflicting_entrypoint_aliases_are_refused():
    import asyncio

    from livetxt.core.compat import restore
    from livetxt.core.state import Unsupported

    shared = []
    data = {"first": shared, "second": shared}
    prior = {"userdata": {"first": ["a"], "second": ["b"]}}
    with pytest.raises(Unsupported, match="does not match"):
        asyncio.run(restore(None, data, prior, ctx=None, config_key=b"test"))


@pytest.mark.parametrize("owner", ["Agent", "AgentSession"])
def test_factory_string_model_and_voice_refusal(tmp_path, monkeypatch, owner):
    from livetxt.core import TurnError, run_turn

    for key in ("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    worker = tmp_path / "worker.py"
    factory = tmp_path / "factory.py"
    factory.write_text(
        f"""import runpy
def create_model(model):
    assert model == "openai/gpt-4.1-mini"
    llm = runpy.run_path({str(ROOT / "demo.py")!r})["script"]()
    llm.frames = ["factory answer"]
    return llm
"""
    )
    source = """from livekit.agents import Agent, AgentServer, AgentSession, cli
import os
server = AgentServer()
@server.rtc_session()
async def job(ctx):
    model = os.environ["TEST_MODEL"]
    session = AgentSession(SESSION_MODEL)
    await session.start(agent=Agent(instructions="Answer" AGENT_MODEL), room=ctx.room)
if __name__ == "__main__":
    cli.run_app(server)
"""
    source = source.replace(
        "SESSION_MODEL", "llm=model" if owner == "AgentSession" else ""
    )
    source = source.replace("AGENT_MODEL", ", llm=model" if owner == "Agent" else "")
    worker.write_text(source)
    request = dict(conversation="demo", id="one", input="hi")
    key = secrets.token_bytes(32)
    monkeypatch.setenv("TEST_MODEL", "openai/gpt-4.1-mini")
    result = run_turn(worker, request, key=key, model_factory=factory)
    assert result["messages"] == ["factory answer"]
    monkeypatch.setenv("TEST_MODEL", "openai/gpt-realtime")
    with pytest.raises(TurnError, match="Realtime") as err:
        run_turn(worker, request, key=key, model_factory=factory)
    assert err.value.status == 422


@pytest.mark.parametrize("model", ["openai/gpt-realtime", "openai/gpt-live-1"])
def test_cli_refuses_voice_model_strings(tmp_path, model):
    worker = tmp_path / "worker.py"
    worker.write_text(f"AgentSession(llm={model!r})")
    with pytest.raises(ValueError, match="text LLM"):
        preflight(worker)


def test_session_history_after_cross_class_handoff(tmp_path):
    """A specialist can read prior assistant turns outside its own context."""
    from livetxt.core import run_turn

    worker = tmp_path / "worker.py"
    worker.write_text(
        (ROOT / "worker.py")
        .read_text()
        .replace(
            'yield "Account for "',
            '''items = self.session.history.items
        assert sum(i.type == "agent_handoff" for i in items) == 2
        assert sum(i.type == "agent_config_update" for i in items) == 2
        assert sum(i.type == "agent_config_update" for i in self.chat_ctx.items) == 1
        assert [i.name for i in items if i.type == "function_call"] == ["add", "transfer"]
        assert not any(i.type == "function_call" and i.name == "add" for i in self.chat_ctx.items)
        yield "Previously: " + next(i.output for i in items if i.type == "function_call_output" and i.name == "add")
        yield " for "''',
        )
    )
    key = secrets.token_bytes(32)
    state = None
    for n, text in enumerate(("add 5", "account", "recap", "again")):
        request = dict(id=str(n), conversation="test", input=text, state=state)
        request["from"] = "Alice"
        result = run_turn(worker, request, key=key)
        state = result["state"]
        if n >= 2:
            assert result["messages"] == ["Previously: 5 for Alice"]
            assert all(event["type"] == "message" for event in result["events"])


def test_restore_hides_startup_from_session_listeners(tmp_path):
    from livetxt.core import run_turn

    worker = tmp_path / "worker.py"
    worker.write_text("""
from livekit import agents

class Local(agents.Agent):
    def __init__(self):
        super().__init__(instructions="Use local responses")

    async def llm_node(self, chat_ctx, tools, model_settings):
        yield "ok"

async def entrypoint(ctx):
    session = agents.AgentSession(llm="openai/gpt-4o-mini", userdata={"starts": 0})
    items = session.history.items
    @session.on("conversation_item_added")
    def on_item(event):
        if event.item.type == "agent_handoff":
            session.userdata["starts"] += 1

    await session.start(agent=Local())
    session.userdata["same_list"] = items is session.history.items

agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
""")
    req = dict(id="first", conversation="test", input="one")
    key = secrets.token_bytes(32)
    first = run_turn(worker, req, key=key)["state"]
    second = run_turn(worker, dict(req, id="next", state=first), key=key)["state"]
    assert first["memory"]["userdata"] == {"starts": 1, "same_list": True}
    assert second["memory"]["userdata"] == first["memory"]["userdata"]
    for state in (first, second):
        items = state["memory"]["chat_ctx"]["items"]
        assert sum(i.get("role") == "system" for i in items) == 1


@pytest.mark.parametrize("same_class", [False, True])
def test_optional_handoff_argument_and_tool_subset(tmp_path, same_class):
    from livetxt.core import run_turn

    worker = tmp_path / "worker.py"
    source = (
        WORKER.read_text()
        .replace(
            'def __init__(self):\n        super().__init__(instructions="Handle account enquiries")',
            'def __init__(self, store="standard", *, chat_ctx=None):\n        self.store = store\n        super().__init__(id=store, instructions="Handle account enquiries")',
        )
        .replace('yield "Account for "', 'yield self.store + " for "')
    )
    if same_class:
        source = (
            source.replace(
                'def __init__(self):\n        super().__init__(instructions="Count items or route account questions")',
                'def __init__(self, store="standard", *, chat_ctx=None):\n        self.store = store\n        super().__init__(id=store, instructions="Count items or route account questions")',
            )
            .replace(
                "return Specialist()", "return Assistant(self.session.userdata.store)"
            )
            .replace(
                "text = last.text_content",
                """text = last.text_content
        if text == "reduce":
            await self.update_tools([t for t in self.tools if t.id == "add"])
        if text != "account":
            yield self.store + ":" + ",".join(t.id for t in tools)
            return""",
            )
        )
    else:
        source = source.replace(
            "return Specialist()", "return Specialist(self.session.userdata.store)"
        )
    worker.write_text(source)
    key = secrets.token_bytes(32)
    state = None
    for i, text in enumerate(("account", "reduce", "check")):
        request = {
            "conversation": "Alice",
            "input": text,
            "id": str(i),
            "metadata": {"store": "vip"},
            "state": state,
        }
        result = run_turn(worker, request, key=key)
        state = result["state"]
    assert result["messages"] == (["vip:add"] if same_class else ["vip for Alice"])


@pytest.mark.parametrize("mutation", ["collision", "counter", "replacement"])
def test_unreconstructible_agent_refuses_on_original_turn(tmp_path, mutation):
    from livetxt.core import TurnError, run_turn

    source = WORKER.read_text()
    if mutation == "collision":
        source = source.replace(
            'def __init__(self):\n        super().__init__(instructions="Handle account enquiries")',
            'def __init__(self, store):\n        self.store = store\n        super().__init__(instructions="Handle account enquiries")',
        ).replace("return Specialist()", 'return Specialist("wrong-private-value")')
        text, reason = "account", "Handoff argument store"
    else:
        action = {
            "counter": "self.visits = 1",
            "replacement": "await self.update_tools(Assistant().tools)",
        }[mutation]
        source = source.replace(
            "text = last.text_content", action + "\n        text = last.text_content"
        )
        text = "hello"
        reason = "Agent fields changed" if mutation == "counter" else "replaced tools"
    worker = tmp_path / "worker.py"
    worker.write_text(source)
    with pytest.raises(TurnError, match=reason) as error:
        run_turn(
            worker,
            {"conversation": "A", "id": "one", "input": text},
            key=secrets.token_bytes(32),
        )
    assert error.value.status == 422
    assert "wrong-private-value" not in str(error.value)


def test_scalar_drift_is_private_and_checked_before_tools(tmp_path, monkeypatch):
    from livetxt.core import TurnError, run_turn

    worker = tmp_path / "worker.py"
    worker.write_text(
        WORKER.read_text()
        .replace(
            'super().__init__(instructions="Count items or route account questions")',
            """import os
        self.region = os.environ["TEST_ROUTE"]
        super().__init__(instructions="Count items or route account questions")""",
        )
        .replace(
            "context.userdata.count += amount",
            'open("executed", "w").close()\n        context.userdata.count += amount',
        )
    )
    secret = secrets.token_hex()
    monkeypatch.setenv("TEST_ROUTE", secret)
    key = secrets.token_bytes(32)
    req = {"id": "1", "conversation": "a", "input": "start"}
    state = run_turn(worker, req, key=key)["state"]
    assert secret not in json.dumps(state)
    other = run_turn(worker, dict(req, conversation="b"), key=key)["state"]
    assert (
        state["memory"]["chat_ctx"]["current"]["config"]
        != other["memory"]["chat_ctx"]["current"]["config"]
    )
    monkeypatch.setenv("TEST_ROUTE", "different")
    with pytest.raises(TurnError, match="settings differ") as exc:
        run_turn(worker, dict(req, id="2", state=state, input="add 2"), key=key)
    assert exc.value.status == 422
    assert not (tmp_path / "executed").exists()


def test_post_start_scalar_defaults_and_callbacks(tmp_path):
    from livetxt.core import run_turn

    worker = tmp_path / "worker.py"
    worker.write_text(
        (ROOT / "examples/local/worker.py")
        .read_text()
        .replace("count: int = 0", "count: int = 0\n    callbacks: int = 0")
        .replace(
            "room=ctx.room)",
            """room=ctx.room)
    data = session.userdata
    data.count = 10
    data.callbacks = 0
    @session.on("function_tools_executed")
    def count_tools(event):
        data.callbacks += 1""",
        )
    )
    state = None
    key = secrets.token_bytes(32)
    for i in range(1, 4):
        request = {
            "id": str(i),
            "conversation": "test",
            "input": "count",
            "state": state,
        }
        result = run_turn(worker, request, key=key)
        state = result["state"]
        assert result["messages"] == [f"{10 + i}. count"]
        assert state["memory"]["userdata"] == {"count": 10 + i, "callbacks": i}


@pytest.mark.parametrize(
    "change",
    [
        "session.userdata = Counter()",
        "session.userdata.count = 6789",
        'await session.run(user_input="second run")',
        "session.history.items.clear()",
        'await session.current_agent.update_instructions("changed")',
        "session.update_agent(Assistant())",
    ],
)
def test_post_start_conflict_refused_before_input(tmp_path, change):
    from livetxt.core import TurnError, run_turn

    worker = tmp_path / "worker.py"
    worker.write_text(
        (ROOT / "examples/local/worker.py")
        .read_text()
        .replace(
            "ctx.userdata.count += 1",
            """from pathlib import Path
        Path("tool-ran").touch()
        ctx.userdata.count += 1""",
        )
        .replace(
            "room=ctx.room)",
            f"""room=ctx.room)
    if ctx.job.id == "two":
        try:
            {change}
        except Exception:
            pass""",
        )
    )
    key = secrets.token_bytes(32)
    request = {"id": "one", "conversation": "test", "input": "count"}
    first = run_turn(worker, request, key=key)
    marker = tmp_path / "tool-ran"
    marker.unlink()
    with pytest.raises(TurnError, match="Entrypoint") as error:
        run_turn(worker, dict(request, id="two", state=first["state"]), key=key)
    assert error.value.status == 422
    assert not marker.exists()


def test_equal_nested_replacement_cannot_detach_handler(tmp_path):
    from livetxt.core import TurnError, run_turn

    worker = tmp_path / "worker.py"
    worker.write_text(
        (ROOT / "examples/local/worker.py")
        .read_text()
        .replace(
            "session = AgentSession[Counter](llm=Offline(), userdata=Counter())",
            """seen = []
    session = AgentSession(llm=Offline(), userdata={"history": {"items": seen}})
    @session.on("function_tools_executed")
    def record(event):
        seen.append("observed")""",
        )
        .replace(
            "ctx.userdata.count += 1\n        return ctx.userdata.count",
            'return len(ctx.userdata["history"]["items"])',
        )
        .replace(
            "room=ctx.room)",
            """room=ctx.room)
    if ctx.job.id == "two":
        history = session.userdata["history"]
        history["items"] = list(history["items"])""",
        )
    )
    key = secrets.token_bytes(32)
    req = {"conversation": "A", "input": "count", "id": "one"}
    state = run_turn(worker, req, key=key)["state"]
    assert state["memory"]["userdata"]["history"]["items"] == ["observed"]
    with pytest.raises(TurnError, match="references") as error:
        run_turn(worker, dict(req, id="two", state=state), key=key)
    assert error.value.status == 422


def test_sdk_error_recovery_and_fatal_failure(tmp_path):
    worker = tmp_path / "worker.py"
    worker.write_text(
        WORKER.read_text().replace(
            'if text == "fail":',
            """if text in ("retry", "fatal"):
            error = llm.LLMError(
                timestamp=0, label="test", error=RuntimeError("sensitive detail"),
                recoverable=text == "retry",
            )
            self.session.emit("error", agents.ErrorEvent(error=error, source=self))
        if text == "fail":""",
        )
    )
    with server(worker) as send:
        request = {"conversation": "errors", "id": "one", "input": "retry"}
        first = send(request)
        assert first["messages"][-1].endswith("said retry")
        follow = dict(request, id="two", input="fatal", state=first["state"])
        assert send(follow, 500) == {"error": "Agent failed"}
        assert send(dict(follow, input="retry"))["messages"] == [first["messages"][-1]]


def test_realtime_secondary_agent_warning_and_primary_refusal(tmp_path):
    worker = tmp_path / "worker.py"
    source = """
from livekit.plugins import openai
from livekit.agents import Agent

class TextAgent(Agent):
    pass

class VoiceAgent(Agent):
    def __init__(self):
        super().__init__(instructions="Voice only", llm=openai.realtime.RealtimeModel())

async def job(ctx):
    await session.start(agent=TextAgent())
"""
    worker.write_text(source)
    with pytest.warns(UserWarning, match="Realtime model on VoiceAgent"):
        preflight(worker)
    for startup in (
        "agent=VoiceAgent()",
        "agent=pick()",
        "VoiceAgent()",
        "agent=agent",
    ):
        worker.write_text(source.replace("agent=TextAgent()", startup))
        with pytest.raises(ValueError, match="Realtime model"):
            preflight(worker)
    worker.write_text(source.replace("llm=openai.realtime.", "llm=plugin."))
    with pytest.raises(ValueError, match="Realtime model"):
        preflight(worker)


def test_package_openai_agent_dependency(tmp_path):
    worker = tmp_path / "worker.py"
    worker.write_text("from livekit.plugins import openai\n")
    for name, requirement in [
        ("auto", "livekit-plugins-openai==1.9.2"),
        ("custom", "livekit-plugins-openai>=1.8.11"),
    ]:
        if name == "custom":
            (tmp_path / "requirements.txt").write_text(requirement + "\n")
        out = tmp_path / name
        out.mkdir()
        package(worker, out)
        lines = (out / "requirements.txt").read_text().splitlines()
        assert [s for s in lines if s.startswith("livekit-plugins-openai")] == [
            requirement
        ]


@pytest.mark.parametrize("model", ["RealtimeModel", "DuplexModel"])
def test_voice_constructor_alias_is_sticky(tmp_path, model, monkeypatch):
    monkeypatch.delenv("LIVEKIT_API_KEY", raising=False)
    from livetxt.core import TurnError, run_turn

    worker = tmp_path / "worker.py"
    worker.write_text(f"""
from livekit.agents import Agent, AgentSession, AgentServer, cli
from livekit.agents.inference import {model} as Voice

class Example(Agent):
    async def llm_node(self, chat_ctx, tools, model_settings):
        try:
            Voice("unused")
        except Exception:
            yield "No voice available"

server = AgentServer()

@server.rtc_session()
async def job(ctx):
    session = AgentSession(llm="openai/gpt-4.1-mini")
    await session.start(agent=Example(instructions="Example"))

if __name__ == "__main__":
    cli.run_app(server)
""")
    with pytest.raises(TurnError, match="Realtime model unavailable") as error:
        run_turn(
            worker,
            {"conversation": "alias", "id": "1", "input": "hello"},
            key=secrets.token_bytes(32),
        )
    assert error.value.status == 422


def test_host_userdata_codec(tmp_path):
    from livetxt.core import TurnError, run_turn
    from livetxt.core.api import Responses

    worker = tmp_path / "worker.py"
    worker.write_text(
        (ROOT / "examples/local/worker.py")
        .read_text()
        .replace("@dataclass\nclass Counter", "class Counter")
    )
    codec = tmp_path / "storage.py"
    codec.write_text(
        "def dump(data): return [data.count]\ndef restore(data, saved): data.count = saved[0]\n"
    )
    options = dict(key=secrets.token_bytes(32), cache=Responses(), userdata_codec=codec)
    req = dict(id="a", conversation="demo", input="hi")
    first = run_turn(worker, req, **options)
    assert first["state"]["memory"]["userdata"] == [1]
    again = dict(req, id="b", state=first["state"])
    assert run_turn(worker, again, **options)["state"]["memory"]["userdata"] == [2]
    with pytest.raises(TurnError) as err:
        run_turn(worker, dict(req, userdata_codec="storage.py"), **options)
    assert err.value.status == 400
    codec.write_text(codec.read_text() + "# changed\n")
    with pytest.raises(TurnError) as err:
        run_turn(worker, again, **options)
    assert err.value.status == 409
    root = tmp_path / "context"
    root.mkdir()
    package(worker, root, codec)
    assert (root / "app/.livetxt-userdata.py").read_bytes() == codec.read_bytes()
    assert "userdata_codec=" in (root / "Dockerfile").read_text()


def test_codec_refuses_inexact_roundtrip_and_invalid_output():
    from livetxt.core.state import Codec, Unsupported

    for expression in ("True", "float('nan')", "(1,)", "{1: 'a'}"):
        codec = Codec(
            f"def dump(data): return {expression}\ndef restore(data, saved): pass"
        )
        with pytest.raises(Unsupported):
            codec({}, 1)
    for body in ("return {}", "raise RuntimeError('secret')", "saved[0] = 2"):
        codec = Codec(f"def dump(data): return [2]\ndef restore(data, saved): {body}")
        with pytest.raises(Unsupported, match="codec failed") as err:
            codec({}, [1])
        assert "secret" not in str(err.value)


def test_warm_transfer_constructor_is_sticky(tmp_path):
    from livetxt.core import TurnError, run_turn

    worker = tmp_path / "worker.py"
    worker.write_text(
        (ROOT / "examples/local/worker.py")
        .read_text()
        .replace(
            "ctx.userdata.count += 1",
            """from livekit.agents.beta.workflows import WarmTransferTask as Transfer
        try:
            Transfer(target_phone_number="unused", sip_trunk_id="unused")
        except Exception:
            pass
        ctx.userdata.count += 1""",
        )
    )
    with pytest.raises(TurnError, match="WarmTransferTask") as err:
        run_turn(
            worker,
            dict(id="a", conversation="test", input="go"),
            key=secrets.token_bytes(32),
        )
    assert err.value.status == 422


def test_nested_dataclass_reference_across_cold_turns(tmp_path):
    from livetxt.core import run_turn

    worker = tmp_path / "worker.py"
    source = (
        (ROOT / "examples/local/worker.py")
        .read_text()
        .replace(
            "class Counter:\n    count: int = 0",
            """class Item:
    count: int = 0


@dataclass
class Counter:
    items: list[Item]
    observed: int = 0""",
        )
        .replace(
            "userdata=Counter())",
            """userdata=Counter([Item()]))
    original = session.userdata.items[0]

    @session.on("function_tools_executed")
    def observed(event):
        session.userdata.observed = original.count""",
        )
        .replace("ctx.userdata.count", "ctx.userdata.items[0].count")
    )
    worker.write_text(source)
    key = secrets.token_bytes(32)
    state = None
    for turn in (1, 2):
        req = dict(id=str(turn), conversation="shop", input="increment", state=state)
        state = run_turn(worker, req, key=key)["state"]
        assert state["memory"]["userdata"] == {
            "items": [{"count": turn}],
            "observed": turn,
        }


def test_userdata_type_and_reference_drift(tmp_path):
    from livetxt.core import TurnError, run_turn

    worker = tmp_path / "worker.py"
    worker.write_text(
        (ROOT / "examples/local/worker.py")
        .read_text()
        .replace("userdata=Counter())", "userdata={})")
        .replace(
            "ctx.userdata.count += 1\n        return ctx.userdata.count",
            """ctx.userdata["line"] = Counter()
        return 1""",
        )
    )
    key = secrets.token_bytes(32)
    req = dict(id="a", conversation="test", input="add")
    first = run_turn(worker, req, key=key)
    with pytest.raises(TurnError, match="Userdata types") as err:
        run_turn(worker, dict(req, id="b", state=first["state"]), key=key)
    assert err.value.status == 422


def test_opaque_container_reuses_known_record_and_detects_detachment():
    from dataclasses import dataclass

    from livetxt.core.state import userdata, userdata_tag

    @dataclass
    class Item:
        count: int

    key = b"s" * 32
    item = Item(0)
    data = {"a": [item], "b": item}
    signed = userdata_tag(data, key)
    restored = userdata(data, {"b": {"count": 3}, "a": [{"count": 3}]})
    assert item.count == 3
    assert restored["b"] is restored["a"][0] is item
    assert userdata_tag(restored, key) == signed
    restored["b"] = Item(3)
    assert userdata_tag(restored, key) != signed


def test_dynamic_instruction_age_survives_restart(tmp_path):
    """The custom node reads stored context, not the model's per-call copy."""
    import asyncio
    import runpy

    from livekit import agents

    from livetxt.core import run_turn

    worker = tmp_path / "dynamic.py"
    worker.write_text("""
from livekit import agents
from livekit.agents.llm.chat_context import Instructions

class Offline(agents.llm.LLM):
    def chat(self, **kwargs):
        raise AssertionError("custom node only")

class Local(agents.Agent):
    def __init__(self):
        super().__init__(instructions=Instructions("Help", dynamic="Current shift"))

    async def llm_node(self, chat_ctx, tools, model_settings):
        item = next(i for i in self.chat_ctx.items
                    if i.type == "message" and i.text_content == "Current shift")
        yield str(item.created_at)

async def entrypoint(ctx):
    session = agents.AgentSession(llm=Offline())
    await session.start(agent=Local())

if __name__ == "__main__":
    agents.cli.run_app(agents.WorkerOptions(entrypoint_fnc=entrypoint))
""")
    namespace = runpy.run_path(str(worker))

    async def continuous():
        async with agents.AgentSession(llm=namespace["Offline"]()) as session:
            await session.start(agent=namespace["Local"](), record=False)
            await session.run(user_input="one")
            first = session.history.items[-1].text_content
            await session.run(user_input="two")
            assert first and first == session.history.items[-1].text_content

    asyncio.run(continuous())
    key = secrets.token_bytes(32)
    req = dict(id="1", input="one", conversation="shift")
    first = run_turn(worker, req, key=key)
    second = run_turn(
        worker, dict(req, id="2", input="two", state=first["state"]), key=key
    )
    assert first["messages"] and first["messages"] == second["messages"]


def test_agent_codec_preserves_references_and_refuses_drift(tmp_path):
    from livetxt.core import TurnError, run_turn

    worker = tmp_path / "worker.py"
    worker.write_text(
        (ROOT / "examples/local/worker.py")
        .read_text()
        .replace("super().__init__(", "self._previous = []\n        super().__init__(")
        .replace(
            "ctx.userdata.count += 1",
            """if len(self._previous) != ctx.userdata.count or any(
            record is not ctx.userdata for record in self._previous
        ):
            raise AssertionError("detached state")
        self._previous.append(ctx.userdata)
        ctx.userdata.count += 1""",
        )
    )
    codec = tmp_path / "codec.py"
    base = """def dump(data): return data.count
def restore(data, saved): data.count = saved
def dump_agent(agent, data): return len(agent._previous)
"""
    req = dict(id="one", input="hello", conversation="demo")
    options = dict(key=secrets.token_bytes(32), userdata_codec=codec)
    for valid, body in (
        (True, "agent._previous.extend([data] * saved)"),
        (False, "pass"),
        (False, "agent._previous.extend([data] * saved); data.count = 0"),
    ):
        codec.write_text(base + "def restore_agent(agent, data, saved): " + body)
        first = run_turn(worker, req, **options)
        state = first["state"]
        assert state["memory"]["chat_ctx"]["current"]["data"] == 1
        following = dict(req, id="two", state=state)
        if valid:
            assert run_turn(worker, following, **options)["messages"] == ["2. hello"]
        else:
            with pytest.raises(TurnError) as error:
                run_turn(worker, following, **options)
            assert error.value.status == 422


def test_agent_codec_requires_a_synchronous_pair():
    from livetxt.core.state import Codec, Unsupported

    base = "def dump(data): return {}\ndef restore(data, saved): pass\n"
    for suffix in (
        "def dump_agent(agent, data): return 1",
        "def restore_agent(agent, data, saved): pass",
        "def dump_agent(agent, data): return 1\nasync def restore_agent(agent, data, saved): pass",
    ):
        with pytest.raises(Unsupported):
            Codec(base + suffix)


@pytest.mark.parametrize("bound", [False, True])
def test_agent_list_requires_persistent_owner(tmp_path, bound):
    from livetxt.core import TurnError, run_turn

    worker = tmp_path / "worker.py"
    worker.write_text(
        (ROOT / "examples/local/worker.py")
        .read_text()
        .replace("import dataclass", "import dataclass, field")
        .replace(
            "count: int = 0",
            "count: int = 0\n    cart: list[int] = field(default_factory=list)",
        )
        .replace(
            "def __init__(self):",
            "def __init__(self, cart):\n        self.options = {'lines': cart}",
        )
        .replace(
            "session = AgentSession", "data = Counter()\n    session = AgentSession"
        )
        .replace("userdata=Counter()", "userdata=data")
        .replace(
            "agent=Assistant()",
            "agent=Assistant(data.cart)" if bound else "agent=Assistant([])",
        )
        .replace(
            "ctx.userdata.count += 1",
            """self.options['lines'].append(1)
        ctx.userdata.count = len(self.options['lines'])""",
        )
    )
    key = secrets.token_bytes(32)
    req = dict(id="1", input="check", conversation="cart")
    if not bound:
        with pytest.raises(TurnError, match="Agent fields changed") as err:
            run_turn(worker, req, key=key)
        assert err.value.status == 422
        return
    first = run_turn(worker, req, key=key)
    assert first["messages"] == ["1. check"]
    second = run_turn(worker, dict(req, id="2", state=first["state"]), key=key)
    assert second["messages"] == ["2. check"]


def test_agent_collection_tracks_aliases_and_order():
    from types import SimpleNamespace

    from livetxt.core.state import Unsupported, agent_tag, userdata

    key = secrets.token_bytes(32)
    cart = []
    data = {"cart": cart}
    agent = SimpleNamespace(settings={"z": cart, "a": [1]})

    def tag():
        return agent_tag(agent, key, data, userdata)

    initial = tag()
    cart.append(2)
    assert tag() == initial
    agent.settings["z"] = cart.copy()
    assert tag() != initial
    agent.settings = {"a": [1], "z": cart}
    assert tag() != initial
    agent.settings = {"z": cart, "a": [object()]}
    with pytest.raises(Unsupported, match="Opaque agent collection"):
        tag()


@pytest.mark.parametrize(
    "operation",
    [
        "await agents.BackgroundAudioPlayer().start(room=ctx.room)",
        "from livekit.agents.voice.background_audio import BackgroundAudioPlayer; BackgroundAudioPlayer().play('sound.mp3')",
        "session.say('voice', audio=object())",
        "session.input.audio = object()",
        "session.output.audio = object()",
        "session.input.video = object()",
        "session.output.video = object()",
    ],
)
def test_caught_media_operation_refuses_turn(tmp_path, operation):
    from livetxt.core import TurnError, run_turn

    file = tmp_path / "worker.py"
    file.write_text(
        WORKER.read_text()
        .replace(
            'await self.session.say("Welcome to "',
            'open("entered", "w").close()\n        await self.session.say("Welcome to "',
        )
        .replace(
            "    await session.start(agent=Assistant(), room=ctx.room)",
            f"""    try:
        {operation}
    except Exception:
        pass
    await session.start(agent=Assistant(), room=ctx.room)""",
        )
    )
    with pytest.raises(TurnError, match="requires a live room") as err:
        run_turn(
            file,
            dict(conversation="a", id="1", input="hi"),
            key=secrets.token_bytes(32),
        )
    assert err.value.status == 422
    assert not (tmp_path / "entered").exists()


def test_sdk_unspecified_audio_is_text(tmp_path):
    from livetxt.core import run_turn

    file = tmp_path / "worker.py"
    file.write_text(
        WORKER.read_text().replace(
            'self.session.say("Welcome to " + self.session.userdata.store)',
            'self.session.say("Welcome", audio=agents.NOT_GIVEN)',
        )
    )
    result = run_turn(
        file, dict(conversation="a", id="1", input="hi"), key=secrets.token_bytes(32)
    )
    assert result["messages"] == ["Welcome", "a said hi"]


def test_packaged_project_dependencies(tmp_path):
    worker = tmp_path / "agent.py"
    worker.write_text("from livekit.plugins import openai\nimport apsw\n")
    metadata = tmp_path / "pyproject.toml"
    metadata.write_text("""[project]
name = "demo"
dependencies = [
    "livekit-agents>=1.6",
    "apsw>=3.46",
    "livekit_plugins_openai>=1.8",
    "httpx[http2]; python_version >= '3.12'",
]
[project.optional-dependencies]
test = ["pytest"]
[tool.demo]
secret = "unrelated"
""")
    out = tmp_path / "out"
    out.mkdir()
    package(worker, out)
    assert not (out / "app/pyproject.toml").exists()
    lines = (out / "requirements.txt").read_text().splitlines()
    assert lines == [
        "livekit-agents==1.9.2",
        "python-dotenv",
        "uvicorn>=0.30",
        "livekit-agents>=1.6",
        "apsw>=3.46",
        "livekit_plugins_openai>=1.8",
        'httpx[http2]; python_version >= "3.12"',
    ]


@pytest.mark.parametrize(
    "config",
    [
        'dynamic = ["dependencies"]',
        'dependencies = "bad"',
        'dependencies = ["private @ https://private.invalid/token"]',
        'dependencies = ["bad\\n--index-url private"]',
        'dependencies = ["bad", 2]',
        'dependencies = ["--index-url private"]',
        'dependencies = ["demo-agent"]\n[tool.uv.sources]\ndemo_agent = {path="private"}',
        'dependencies = ["private"',
    ],
)
def test_invalid_project_requires_explicit_dependencies(tmp_path, config):
    from livetxt.core.cli import dependencies

    (tmp_path / "pyproject.toml").write_text("[project]\n" + config)
    with pytest.raises(ValueError) as exc:
        dependencies(tmp_path, False)
    assert "private" not in str(exc.value)
    (tmp_path / "requirements.txt").write_text("explicit==1\n")
    assert dependencies(tmp_path, True) == "explicit==1\n"


@pytest.mark.parametrize("await_reply", [True, False])
@pytest.mark.parametrize("suspend", [True, False])
def test_entrypoint_speech_suspension(tmp_path, await_reply, suspend):
    from livetxt.core import TurnError, run_turn

    worker = tmp_path / "worker.py"
    source = (ROOT / "examples/local/worker.py").read_text()
    worker.write_text(
        source.replace(
            "class Assistant(Agent):",
            """from pathlib import Path
from livekit.agents import AgentTask

class Check(AgentTask[int]):
    def __init__(self):
        super().__init__(instructions="Check")

    async def on_enter(self):
        if SUSPEND:
            await self.session.say("Waiting for more input")
        else:
            self.complete(1)

class Assistant(Agent):""".replace("SUSPEND", str(suspend)),
        )
        .replace(
            "ctx.userdata.count += 1",
            """with Path("effects").open("a") as f:
            f.write("once")
        ctx.userdata.count += await Check()""",
        )
        .replace(
            "room=ctx.room)",
            "room=ctx.room)\n    "
            + ("await " if await_reply else "")
            + 'session.generate_reply(user_input="count")',
        )
    )
    request = dict(id="1", conversation="task", input="hello")
    key = secrets.token_bytes(32)
    if suspend:
        with pytest.raises(TurnError, match="suspended AgentTask") as error:
            run_turn(worker, request, key=key)
        assert error.value.status == 422
        assert (tmp_path / "effects").read_text() == "once"
    else:
        result = run_turn(worker, request, key=key)
        assert result["messages"] == ["1. count", "2. hello"]
        assert (tmp_path / "effects").read_text() == "onceonce"


@pytest.mark.parametrize(
    "declaration",
    [
        '@function_tool(description=os.environ["TOOL_SETTING"])',
        '@function_tool(raw_schema={"name":"add", "parameters":{"type":"object", "properties":{"amount":{"type":"integer", "description":os.environ["TOOL_SETTING"]}}}})',
    ],
)
def test_same_id_schema_drift_precedes_tool_execution(
    tmp_path, monkeypatch, declaration
):
    from livetxt.core import TurnError, run_turn

    worker = tmp_path / "worker.py"
    worker.write_text(
        "import os\n"
        + WORKER.read_text()
        .replace("@function_tool()", declaration)
        .replace(
            "context.userdata.count += amount",
            'open("executed", "w").close()\n        context.userdata.count += amount',
        )
    )
    if "raw_schema" in declaration:
        worker.write_text(
            worker.read_text().replace(
                "amount: int) -> str:",
                'raw_arguments: dict) -> str:\n        amount = raw_arguments["amount"]',
            )
        )
    key = secrets.token_bytes(32)
    req = dict(id="1", conversation="same", input="hello")
    value = secrets.token_hex()
    monkeypatch.setenv("TOOL_SETTING", value)
    state = run_turn(worker, req, key=key)["state"]
    assert value not in json.dumps(state)
    req.update(id="2", input="add 1", state=state)
    monkeypatch.setenv("TOOL_SETTING", "changed")
    with pytest.raises(TurnError, match="tool contract") as exc:
        run_turn(worker, req, key=key)
    assert exc.value.status == 422
    assert not (tmp_path / "executed").exists()
    monkeypatch.setenv("TOOL_SETTING", value)
    assert run_turn(worker, req, key=key)["messages"] == ["Result 1"]


def test_codec_rebuilds_dynamic_tool_before_execution(tmp_path, monkeypatch):
    from livetxt.core import TurnError, run_turn

    worker = tmp_path / "worker.py"
    source = (
        (ROOT / "examples/local/worker.py")
        .read_text()
        .replace(
            "class Assistant(Agent):",
            """def extra(description):
    @llm.function_tool(description=description)
    async def report() -> str:
        open("executed","w").close()
        return "available"
    return report

class Assistant(Agent):""",
        )
        .replace(
            "        ctx.userdata.count += 1",
            """        await self.update_tools([*self.tools, extra("Read availability")])
        ctx.userdata.count += 1""",
        )
        .replace(
            'name="increment",',
            'name="report" if last.text_content=="check" else "increment",',
        )
    )
    worker.write_text(source)
    codec = tmp_path / "codec.py"
    codec.write_text("""import os
def dump(data):
    return data.count
def restore(data, saved):
    data.count=saved
def build_tool(agent, tool_id):
    from __main__ import extra
    assert tool_id=="report"
    return extra(os.environ["DESCRIPTION"])
""")
    req = dict(id="1", conversation="x", input="start")
    opts = dict(key=secrets.token_bytes(32), userdata_codec=codec)
    with pytest.raises(TurnError, match="Added or replaced"):
        run_turn(worker, req, key=opts["key"])
    monkeypatch.setenv("DESCRIPTION", "changed")
    with pytest.raises(TurnError, match="Tool factory changed"):
        run_turn(worker, req, **opts)
    monkeypatch.setenv("DESCRIPTION", "Read availability")
    state = run_turn(worker, req, **opts)["state"]
    req.update(id="2", state=state, input="check")
    monkeypatch.setenv("DESCRIPTION", "changed")
    with pytest.raises(TurnError, match="tool contract"):
        run_turn(worker, req, **opts)
    assert not (tmp_path / "executed").exists()
    monkeypatch.setenv("DESCRIPTION", "Read availability")
    assert run_turn(worker, req, **opts)["messages"] == ["available. check"]
    assert (tmp_path / "executed").exists()
