"""Behavioral checks for per-reply permissions, tool results and SDK hooks."""

import pytest
from agent_harness import MockOpenAI, run_agent

HEADER = """
from livekit.agents import Agent, AgentSession, AgentServer, StopResponse, cli, function_tool
from livekit.agents.types import NOT_GIVEN
from livekit.agents.voice import room_io
from livekit.agents.beta.tools.end_call import EndCallTool
from livekit.agents.llm import ToolFlag
from livekit.plugins import openai
server = AgentServer()
"""
ENTRY = """
@server.rtc_session()
async def handle(ctx):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Bot(instructions="Shop"))
if __name__ == "__main__":
    cli.run_app(server)
"""


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_transfer_then_nested_chat(engine):
    source = (
        HEADER
        + """
class Bot(Agent):
    async def on_user_turn_completed(self,turn_ctx,new_message):
        self.session.update_agent(Desk(instructions="Returns"))
        raise StopResponse()

class Desk(Agent):
    async def on_enter(self):
        self.session.say("Welcome")

    @function_tool
    async def classify(self):
        '''Classify the request.'''
        async with openai.LLM(model="gpt-4o-mini").chat(chat_ctx=self.chat_ctx) as stream:
            return "".join([part.delta.content async for part in stream])
"""
        + ENTRY
    )
    first, second = run_agent(
        source,
        engine=engine,
        turns=[
            {"input": "switch", "model_frames": []},
            {
                "input": "refund",
                "model_frames": [{"name": "classify", "args": {}}, "returns", "Done"],
            },
        ],
    )
    assert first[0] == 200 and first[1]["messages"] == ["Welcome"], first
    assert second[0] == 200 and second[1]["messages"] == ["Done"], second
    assert [e["output"] for e in second[1]["events"] if e["type"] == "tool"] == [
        "returns"
    ]


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_batch_output(engine):
    source = (
        HEADER
        + """
class Bot(Agent):
    @function_tool
    async def active(self):
        '''Check activation.'''
        return False

    @function_tool
    async def list_items(self):
        '''Find inventory.'''
        return [{"n": 3, "ok": True}]
"""
        + ENTRY
    )
    ((status, body),) = run_agent(
        source,
        engine=engine,
        turns=[
            {
                "input": "inventory",
                "model_frames": [
                    {
                        "calls": [
                            {"name": n, "args": {}} for n in ("active", "list_items")
                        ]
                    },
                    "Done",
                ],
            }
        ],
    )
    assert status == 200, body
    assert {e["name"]: e["output"] for e in body["events"] if e["type"] == "tool"} == {
        "active": "False",
        "list_items": "[{'n': 3, 'ok': True}]",
    }


@pytest.mark.parametrize(
    "delegate",
    [
        "model_settings.tool_choice='required'; return Agent.default.llm_node(self,chat_ctx,tools,model_settings)",
        "return self.session.llm.chat(chat_ctx=chat_ctx, tools=tools,tool_choice='required')",
    ],
)
def test_reply_controls(delegate):
    source = (
        HEADER
        + """
class Bot(Agent):
    @function_tool
    async def lookup(self):
        '''Find an item.'''
        return "ok"

    @function_tool
    async def charge(self):
        '''Charge.'''
        raise RuntimeError()

    @function_tool(flags=ToolFlag.IGNORE_ON_ENTER)
    async def deferred(self):
        '''Only after greeting.'''
        return "ok"

    async def on_enter(self):
        await self.session.generate_reply(tools=["lookup","deferred"])

    async def llm_node(self,chat_ctx,tools,model_settings):
        """
        + delegate
        + "\n"
        + ENTRY
    )
    with MockOpenAI(
        lambda req, i: {"choices": [{"message": {"content": "Hi"}}]}
    ) as mock:
        ((status, body),) = run_agent(
            source,
            simulate=False,
            turns=[{"input": ""}],
            env_extra={
                "LIVETXT_MODEL": "mock",
                "LIVETXT_BASE_URL": f"http://127.0.0.1:{mock.port}/v1",
            },
        )
        assert status == 200, body
        payload = mock.received[0][2]
        assert payload["tool_choice"] == "required"
        assert [t["function"]["name"] for t in payload["tools"]] == ["lookup"]


def test_history_and_silent_node():
    source = (
        HEADER
        + """
from livekit.agents import ChatContext, ChatMessage
from livekit.plugins import anthropic, google, groq
class Bot(Agent):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.chat_ctx.add_message(id="later",role="user",content="A",created_at=2)
        other=ChatContext.empty()
        other.insert(ChatMessage(id="first",role="user",content=["B"],created_at=1))
        self.chat_ctx.merge(other).merge(other)
        assert self.chat_ctx.index_by_id("later")==1
        assert len(self.chat_ctx.messages())==2

    async def llm_node(self,chat_ctx,tools,model_settings):
        return None
"""
        + ENTRY
    )
    ((status, body),) = run_agent(source, turns=[{"input": "hello"}])
    assert status == 200 and body["messages"] == [], body


@pytest.mark.parametrize("engine", ["portable", "sdk"])
def test_sdk_end_call_retains_original_model_description(engine):
    from livekit.agents.beta.tools import EndCallTool

    extra = "Only after the customer confirms."
    source = (
        HEADER
        + f"""
class Bot(Agent):
    def __init__(self, **kw):
        super().__init__(tools=[EndCallTool(extra_description={extra!r})], **kw)
"""
        + ENTRY
    )
    with MockOpenAI(
        lambda req, i: {"choices": [{"message": {"content": "Hi"}}]}
    ) as mock:
        ((status, body),) = run_agent(
            source,
            engine=engine,
            simulate=False,
            turns=[{"input": "Hello"}],
            env_extra={
                "LIVETXT_MODEL": "mock",
                "LIVETXT_BASE_URL": f"http://127.0.0.1:{mock.port}/v1",
            },
        )
        assert status == 200, body
        (tool,) = mock.received[0][2]["tools"]
        expected = EndCallTool(extra_description=extra).tools[0].info
        assert tool["function"]["name"] == expected.name
        assert tool["function"]["description"] == expected.description
