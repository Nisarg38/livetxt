import json
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

from livetxt.core import TurnError, run_turn
from livetxt.core.check import diagnose

ROOT = Path(__file__).resolve().parents[2]


def test_check_drift(tmp_path):
    worker = tmp_path / "worker.py"
    worker.write_text("from flow import app\n")
    flow = tmp_path / "flow.py"
    flow.write_text("raise Exception('must not import')\n")
    assert not diagnose(worker)
    flow.write_text(
        "async def app():\n    await GetEmailTask()\n    session=AgentSession(userdata=object())\n    m=RealtimeModel()\n"
    )
    command = [sys.executable, "-m", "livetxt.cli", "check", str(worker), "--json"]
    runs = [subprocess.run(command, capture_output=True) for _ in range(2)]
    assert runs[0].returncode == 1 and runs[0].stdout == runs[1].stdout
    assert [
        (r["file"], r["line"], r["code"])
        for r in json.loads(runs[0].stdout)["diagnostics"]
    ] == [("flow.py", 2, "LT101"), ("flow.py", 3, "LT102"), ("flow.py", 4, "LT202")]


def test_channel_policy(tmp_path):
    worker = tmp_path / "worker.py"
    worker.write_text(
        (ROOT / "examples/local/worker.py")
        .read_text()
        .replace(
            "    async def llm_node",
            '''    @llm.function_tool
    async def phone(self):
        """Phone."""
        WarmTransferTask()

    async def llm_node''',
        )
        .replace(
            "        last = chat_ctx.items[-1]",
            """        yield ",".join(t.id for t in tools)+"|"+self.instructions
        return
        last = chat_ctx.items[-1]""",
        )
    )
    policy = tmp_path / "policy.json"
    obj = dict(omit=["phone"], guidance="Offer a callback.")
    policy.write_text(json.dumps(obj))
    assert not diagnose(worker, obj)
    key = secrets.token_bytes(32)
    request = dict(id="1", input="hello", conversation="a")
    with pytest.raises(TurnError) as err:
        run_turn(worker, request, key=key)
    assert err.value.status == 422
    for i in range(2):
        result = run_turn(worker, request, key=key, text_policy=policy)
        assert result["messages"] == ["increment|Count messages\n\nOffer a callback."]
        request.update(id="2", state=result["state"])
    policy.write_text(json.dumps(dict(obj, guidance="Changed")))
    with pytest.raises(TurnError) as err:
        run_turn(worker, request, key=key, text_policy=policy)
    assert err.value.status == 409


def test_fix_requires_blockers_and_verified_outputs(tmp_path, monkeypatch):
    file = tmp_path / "worker.py"
    file.write_text("pass\n")

    def invoke(*args):
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "livetxt.cli",
                "fix",
                str(file),
                "--json",
                *map(str, args),
            ],
            capture_output=True,
            text=True,
        )

    assert json.loads(invoke("--agent", "codex").stdout)["ok"]
    original = "async def ask():\n    await GetEmailTask()\n"
    file.write_text(original)
    response = invoke()
    assert response.returncode == 1 and "LT101" in json.loads(response.stdout)["prompt"]
    stub = tmp_path / "codex"
    stub.write_text("""#!/bin/sh
grep -q LT101 || exit 2
echo 'pass' >worker.py
""")
    stub.chmod(0o700)
    import os

    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    test = tmp_path / "check.py"
    test.write_text("""import json
print(json.dumps(dict(messages=['ok'],outcome='ok',cold_turns=2,audio_frames=10)))
""")
    out = tmp_path / "review"
    args = ["--agent", "codex", "--voice-test", test, "--text-test", test, "--out", out]
    bad = tmp_path / "bad.py"
    bad.write_text(test.read_text().replace("cold_turns=2", "cold_turns=1"))
    assert invoke(*args, "--text-test", bad).returncode and not out.exists()
    result = invoke(*args)
    assert result.returncode == 0, result.stderr
    assert "GetEmailTask" in (out / "migration.diff").read_text()
    assert file.read_text() == original


def test_stream_completion_and_failure(monkeypatch):
    import asyncio

    from livetxt.core import http

    def call(worker, data, *, on_event, **kwargs):
        if data.get("invalid"):
            raise TurnError(409, "conflict")
        on_event(dict(type="message", text="first"))
        if data.get("fail"):
            raise TurnError(500, "failed")
        return dict(messages=["first"], state=dict(version=1))

    monkeypatch.setattr(http, "run_turn", call)
    app = http.application(ROOT / "worker.py", secrets.token_bytes(32))

    async def send_request(**data):
        output = []

        async def receive():
            return dict(type="http.request", body=json.dumps(data).encode())

        async def send(message):
            output.append(message)

        await app(
            dict(
                type="http",
                method="POST",
                path="/v1/run",
                headers=[(b"accept", b"text/event-stream")],
            ),
            receive,
            send,
        )
        return output

    for fail in (True, False):
        start, preview, end = asyncio.run(send_request(fail=fail))
        assert start["status"] == 200 and preview["more_body"] and not end["more_body"]
        assert preview["body"].startswith(b"event: preview")
        assert end["body"].startswith(b"event: error" if fail else b"event: result")
        assert (b'"state"' in end["body"]) != fail
    assert asyncio.run(send_request(invalid=True))[0]["status"] == 409


def test_check_nested_imports_and_opaque_protocol(tmp_path):
    (tmp_path / "first.py").write_text("pass")
    (tmp_path / "second.py").write_text("class Store(Protocol): pass\n")
    worker = tmp_path / "worker.py"
    worker.write_text("""import first, second
@dataclass
class State:
    db: second.Store
session = AgentSession(userdata=State())
""")
    (row,) = diagnose(worker)
    assert row["code"] == "LT102" and row["line"] == 4
    assert not diagnose(worker, codec=True)


def test_resources_and_private_drift(tmp_path):
    file = tmp_path / "worker.py"
    file.write_text("""
from livekit.agents import Agent as AgentBase
class Client:
    def serialize(self): return b"data"
    @classmethod
    def from_bytes(cls, data): return cls()
session=AgentSession(userdata=Client())
class Worker(AgentBase):
    def __init__(self):
        self._history: list[str]=[]
        self._slots={}
""")
    assert [(d["code"], d["line"]) for d in diagnose(file)] == [
        ("LT103", 10),
        ("LT103", 11),
    ]


def test_structured_escalation(tmp_path):
    worker = tmp_path / "worker.py"
    worker.write_text(
        (ROOT / "examples/local/worker.py")
        .read_text()
        .replace(
            'instructions="Count messages"',
            'instructions=llm.chat_context.Instructions("Common",audio="Speak",text="Type",dynamic="Context")',
        )
        .replace(
            "    async def llm_node",
            '''    @llm.function_tool
    async def phone(self):
        """Call the desk."""
        WarmTransferTask()

    async def llm_node''',
        )
        .replace('name="increment"', 'name="request_phone"')
        .replace(
            "        last = chat_ctx",
            """        assert {t.id for t in tools} == {"request_phone","increment"}
        assert self.instructions.common.count("No calling")==1
        assert self.instructions.text=="Type" and self.instructions.dynamic=="Context"
        last = chat_ctx""",
        )
    )
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            dict(omit=["phone"], guidance="No calling", escalate={"phone": "desk"})
        )
    )
    key = secrets.token_bytes(32)
    state = None
    for i in range(2):
        result = run_turn(
            worker,
            dict(conversation="a", id=str(i), input="Help", state=state),
            key=key,
            text_policy=policy,
        )
        state = result["state"]
        (event,) = [e for e in result["events"] if e["type"] == "escalation"]
        assert event["destination"] == "desk" and event["tool"] == "phone"
        if not i:
            first = result["events"]
    historical = run_turn(
        worker,
        dict(conversation="a", id="0", input="Help", state=state),
        key=key,
        text_policy=policy,
    )
    assert historical["events"] == first


@pytest.mark.parametrize("agent", ["codex", "claude"])
def test_standalone_fix(tmp_path, monkeypatch, agent):
    import os

    worker = tmp_path / "worker.py"
    worker.write_text("async def task(): await GetEmailTask()\n")
    stub = tmp_path / agent
    stub.write_text("""#!/bin/sh
grep -q LT101 || exit 1
cat >worker.py <<'APP'
from livekit.agents import Agent, AgentSession, inference, cli, AgentServer
server=AgentServer()
@server.rtc_session()
async def entrypoint(ctx):
    session=AgentSession(llm=inference.LLM(model='openai/gpt-4.1-mini'))
    await session.start(agent=Agent(instructions="Hello"))
cli.run_app(server)
APP
""")
    stub.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "livetxt.cli",
            "fix",
            str(worker),
            "--json",
            "--agent",
            agent,
            "--out",
            str(tmp_path / "review"),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert not report["parity"] and report["text"]["messages"] == ["Ready.", "Ready."]
    assert "GetEmailTask" in worker.read_text()


def test_reject_channel_fork(tmp_path):
    from livetxt.core.fix import shared_flow

    file = tmp_path / "agent.py"
    file.write_text("""if os.getenv("LIVETXT_CHANNEL") != "text":
    class Voice(Agent): pass
else:
    from text_flow import Agent
""")
    with pytest.raises(ValueError, match="shared Agent"):
        shared_flow(file)


def test_package_entrypoint_follows_absolute_imports(tmp_path):
    package = tmp_path / "src" / "service" / "voice"
    package.mkdir(parents=True)
    (package.parent / "__init__.py").touch()
    (package / "__init__.py").write_text("raise AssertionError('never import')\n")
    worker = package / "worker.py"
    worker.write_text("from service.voice.agent import server\n")
    (package / "agent.py").write_text("import service.voice.tools\n")
    (package / "tools.py").write_text("async def call():\n    await GetNameTask()\n")
    assert [(r["file"], r["line"], r["code"]) for r in diagnose(worker)] == [
        ("tools.py", 2, "LT101")
    ]
