from test_replay import bundle, run
from livetxt.project import Project


def test_import_validation(tmp_path):
    p = tmp_path / "agent.py"
    p.write_text(
        "from livekit.agents import Agent, UnsupportedClass\nfrom livekit.plugins import unsupported_plugin"
    )
    assert len(Project(p).errors) == 2
    assert not Project(p, "python", "sdk").errors


def test_typed_snapshot_long_conversation(tmp_path, monkeypatch):
    module = bundle(
        tmp_path,
        monkeypatch,
        """
from enum import Enum
from datetime import datetime,timezone
from uuid import UUID
from livekit.agents import Agent,AgentSession,AgentServer,cli
from pydantic import BaseModel

class Kind(Enum):
    FIRST="first"

class Data(BaseModel):
    timestamp: datetime
    user: UUID
    category: Kind
    values: set[int]
    setup_count: int = 0

class Tracker(Agent):
    async def on_user_turn_completed(self, turn_ctx, new_message):
        data = self.session.userdata
        assert data.setup_count == 1
        assert data.category is Kind.FIRST and data.user.int == 42
        assert data.timestamp == datetime(2026,1,1,tzinfo=timezone.utc)
        data.values.add(len(data.values) + 1)

app=AgentServer()
def setup(proc):
    proc.userdata["stage"]=Kind.FIRST
app.setup_fnc=setup

@app.rtc_session
async def entry(ctx):
    data=Data(timestamp=datetime(2026,1,1,tzinfo=timezone.utc), user=UUID(int=42),category=ctx.proc.userdata["stage"], values={1})
    session=AgentSession(userdata=data)
    await session.start(agent=Tracker(instructions="Test"))
    assert session.userdata.category is Kind.FIRST
    assert session.userdata.user.int==42
    assert session.userdata.timestamp==data.timestamp
    session.userdata.setup_count += 1

cli.run_app(app)
""",
    )
    state = None
    for i in range(1, 41):
        state = run(module, i, state, ["ok"])["state"]
        assert state["mode"] == "snapshot"
    node = next(n for n in state["snapshot"]["nodes"] if n["kind"] == "set")
    assert sorted(node["data"]) == list(range(1, 42))


def test_node_and_lifecycle(tmp_path, monkeypatch):
    module = bundle(
        tmp_path,
        monkeypatch,
        """
from livekit.agents import Agent,AgentServer,ChatContext,StopResponse,cli
from livekit.agents.voice.agent_session import AgentSession
from livekit.plugins import noise_cancellation
from livekit.plugins.turn_detector.multilingual import MultilingualModel

class Assistant(Agent):
    async def on_user_turn_completed(self,ctx,msg):
        if msg.text_content=="2":
            self.session.shutdown()
            raise StopResponse()
    async def llm_node(self,chat_ctx,tools,model_settings):
        ctx=chat_ctx.copy(exclude_function_call=True)
        async for chunk in Agent.default.llm_node(self,ctx,tools,model_settings):
            chunk.delta.content=chunk.delta.content.upper()
            yield chunk
app=AgentServer()
@app.rtc_session()
async def job(ctx):
    session=AgentSession(turn_detection=MultilingualModel())
    await session.start(agent=Assistant(instructions="Answer",chat_ctx=ChatContext.empty()))
cli.run_app(app)
""",
    )
    first = run(module, 1, frames=["hello"])
    assert first["messages"] == ["HELLO"]
    second = run(module, 2, first["state"])
    assert second["state"]["closed"]
    assert second["events"][-1]["type"] == "closed"
