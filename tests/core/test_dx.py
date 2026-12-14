import json
from dataclasses import dataclass

import pytest
from test_doctor import cli

from livetxt.core.state import userdata
from livetxt.selection import Selection


@dataclass
class State:
    pending: Selection | None = None


def test_selection():
    row = {"product": "tea", "price": 2, "handle": "old"}

    def facts(item):
        return {k: item[k] for k in ("product", "price")}

    state = State(Selection.capture(scope="a", facts=facts(row)))
    pending = userdata(State(), json.loads(json.dumps(userdata(state)))).pending
    fresh = dict(row, handle="new")
    assert pending.resolve([fresh], scope="a", facts=facts) is fresh
    for changed in (
        [],
        [fresh, fresh],
        [dict(fresh, price=2.1)],
        [dict(fresh, price=True)],
    ):
        assert pending.resolve(changed, scope="a", facts=facts) is None
    assert pending.resolve([fresh], scope="b", facts=facts) is None
    with pytest.raises(ValueError):
        Selection.capture(scope="", facts=facts(row))


def test_generate(tmp_path):
    src = tmp_path / "voice.py"
    out = tmp_path / "text.py"
    src.write_text("""from livekit.agents import Agent
class Greeter(Agent):
    def __init__(self, ctx, name="Alice"):
        super().__init__(instructions="Welcome "+name)
""")
    cli("scaffold", out, "--from-worker", src)
    assert json.loads(cli("doctor", out, "--probe", "--json"))["ok"]
    out.unlink()
    src.write_text("""class MyAgent(Agent):
    def __init__(self, client, *, policy): pass
""")
    assert "client, policy" in cli("scaffold", out, "--from-worker", src)
    assert "NotImplementedError" in out.read_text()


def test_published(tmp_path):
    src = tmp_path / "tools.py"
    src.write_text("""raise Exception("static only")
@mcp.tool()
async def quote(product:str, *, show_price:bool=False): pass
""")
    doc = tmp_path / "tools.json"
    props = {"product": {}, "show_price": {}}
    schema = {"properties": props, "required": list(props)}
    doc.write_text(
        json.dumps({"result": {"tools": [{"name": "quote", "inputSchema": schema}]}})
    )
    result = json.loads(cli("check", src, "--tool-schema", doc, "--json", status=1))
    (finding,) = result["diagnostics"]
    assert (
        finding["code"] == "LT301"
        and "show_price" in finding["message"]
        and finding["line"] == 3
    )
    schema["required"].pop()
    doc.write_text(json.dumps([{"function": {"name": "quote", "parameters": schema}}]))
    assert json.loads(cli("check", src, "--tool-schema", doc, "--json"))["ok"]


def test_required_schema_types_and_ambiguous_tools(tmp_path):
    src = tmp_path / "tools.py"
    src.write_text("""@function_tool(name="buy")
async def buy_product(ctx: RunContext, count: Annotated[int, Field(gt=0)]): pass
""")
    doc = tmp_path / "tools.json"
    doc.write_text(
        json.dumps(
            [
                {
                    "name": "buy",
                    "parameters": {
                        "properties": {"count": {"type": "string"}},
                        "required": ["count"],
                    },
                }
            ]
        )
    )
    assert "integer in Python" in cli("check", src, "--tool-schema", doc, status=1)
    src.write_text(src.read_text() * 2)
    assert "2 declarations" in cli("check", src, "--tool-schema", doc, status=1)
    doc.write_text('{"tools":[]}')
    cli("check", src, "--tool-schema", doc, status=2)


def test_signed_review_survives_cold_start(tmp_path):
    from livetxt.core import run_turn

    worker = tmp_path / "text.py"
    (tmp_path / "flow.py").write_text("""from dataclasses import dataclass
from livekit import agents
from livetxt.selection import Selection
from livetxt import request_id

@dataclass
class Cart:
    choice: Selection | None = None

class Shop(agents.Agent):
    async def llm_node(self, chat_ctx, tools, model_settings):
        data = self.session.userdata
        row = {"sku":"tea", "handle":request_id()}
        def facts(row):
            return {"sku":row["sku"]}
        if data.choice is None:
            data.choice = Selection.capture(scope="alice",facts=facts(row))
            yield "Ready?"
        else:
            match = data.choice.resolve([row],scope="alice",facts=facts)
            yield "Fresh handle " + match["handle"]

def build(ctx):
    return Shop(instructions="Shop"), Cart()
""")
    cli("scaffold", worker, "--factory", "flow:build")
    req = {"conversation": "shop", "input": "tea", "id": "first"}
    first = run_turn(worker, req, key=b"q" * 32)
    assert first["messages"] == ["Ready?"]
    assert "handle" not in json.dumps(first["state"]["memory"]["userdata"])
    req.update(input="yes", id="second", state=first["state"])
    assert run_turn(worker, req, key=b"q" * 32)["messages"] == ["Fresh handle second"]


def test_factory_bypasses_phone_dispatch_without_faking_identity(tmp_path):
    from livetxt.core import TurnError, run_turn

    worker = tmp_path / "agent.py"
    worker.write_text("""from contextlib import asynccontextmanager
from livekit import agents, rtc

class Assistant(agents.Agent):
    def __init__(self):
        super().__init__(instructions="Welcome")
    async def llm_node(self, chat_ctx, tools, model_settings):
        self.session.userdata["count"]+=1
        yield str(self.session.userdata["count"])

@asynccontextmanager
async def build(ctx):
    person=await ctx.wait_for_participant()
    assert person.kind == rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD
    assert not person.attributes
    yield Assistant(), {"count":0}

if __name__ == "__main__":
    raise ValueError("Voice dispatch requires a phone")
""")
    req = {"id": "1", "conversation": "t", "input": "Hi"}
    key = b"x" * 32
    first = run_turn(worker, req, key=key, agent_factory="build")
    assert first["messages"] == ["1"]
    req.update(id="2", state=first["state"])
    assert run_turn(worker, req, key=key, agent_factory="build")["messages"] == ["2"]
    with pytest.raises(TurnError) as error:
        run_turn(worker, req, key=key, agent_factory="Assistant")
    assert error.value.status == 409
    with pytest.raises(TurnError) as error:
        run_turn(worker, dict(req, agent_factory="build"), key=key)
    assert error.value.status == 400
    cli("doctor", worker, "--factory", "__builtins__", status=2)


def test_agent_class_cli(tmp_path):
    src = tmp_path / "voice.py"
    src.write_text("""from livekit import agents
class Hello(agents.Agent):
    def __init__(self):
        super().__init__(instructions="Welcome")
class Complex(agents.Agent):
    def __init__(self,account): pass
if __name__=="__main__": raise ValueError("phone required")
""")
    assert json.loads(cli("doctor", src, "--factory", "Hello", "--probe", "--json"))[
        "ok"
    ]
    assert "account" in cli("doctor", src, "--factory", "Complex", "--probe", status=1)
    out = tmp_path / "docker"
    cli("package", src, "--factory", "Hello", "--out", out)
    assert "agent_factory='Hello'" in (out / "Dockerfile").read_text()
    assert (out / "livetxt/core/factory.py").exists()


@pytest.mark.parametrize(
    "args,answer,ok",
    [
        ("{}", "123", False),
        ("bad", "123", False),
        ('{"product":"tea"}', "unrelated", False),
        ('{"product":"tea"}', "123", True),
    ],
)
def test_native_probe_requires_call_and_result(monkeypatch, args, answer, ok):
    from livetxt.core import doctor

    def run(*a, **kw):
        return {
            "messages": [answer],
            "events": [
                {
                    "type": "tool_call",
                    "name": "lookup",
                    "arguments": args,
                    "call_id": "1",
                },
                {
                    "type": "tool_output",
                    "output": "123",
                    "error": False,
                    "call_id": "1",
                },
            ],
        }

    monkeypatch.setattr(doctor, "run_turn", run)
    if ok:
        doctor.probe_tools(True)
    else:
        with pytest.raises(SystemExit):
            doctor.probe_tools(True)
