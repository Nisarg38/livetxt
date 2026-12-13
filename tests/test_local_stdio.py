"""Local Python MCP module packaging and isolation."""

import pytest
from agent_harness import run_agent

from livetxt.cli import build

WORKER = """
import sys
from livekit.agents import AgentSession, Agent, AgentServer, cli, function_tool
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
server = AgentServer()

@server.rtc_session()
async def entry(ctx):
    params=StdioServerParameters(command=sys.executable, args=["-m","shop.server"])
    @function_tool
    async def lookup(item: str) -> str:
        async with stdio_client(params) as pipes, ClientSession(*pipes) as client:
            await client.initialize()
            result=await client.call_tool("lookup",{"item":item})
            return result.content[0].text
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=Agent(instructions="shop",tools=[lookup]))
if __name__=="__main__":
    cli.run_app(server)
"""
FILES = {
    "shop/__init__.py": "",
    "shop/util.py": "def normalize(x):return x.upper()",
    "shop/server.py": """
from mcp.server.mcpserver import MCPServer
from .util import normalize
server=MCPServer("shop")
@server.tool()
def lookup(item: str) -> str:
    return normalize(item)
if __name__=="__main__":
    server.run(transport="stdio")
""",
}
TURNS = [
    {
        "input": item,
        "model_frames": [{"name": "lookup", "args": {"item": item}}, "finished"],
    }
    for item in ("coffee", "tea")
]


def test_local_server_replay():
    rows = run_agent(WORKER, engine="sdk", turns=TURNS, extra_files=FILES)
    for (status, body), turn in zip(rows, TURNS, strict=True):
        assert status == 200, body
        tools = [e for e in body["events"] if e["type"] == "tool"]
        assert (
            len(tools) == 1
            and not tools[0]["is_error"]
            and turn["input"].upper() in tools[0]["output"]
        ), tools


def test_reject_module_writes(tmp_path):
    marker = tmp_path / "effect"
    files = FILES | {
        "shop/util.py": f"def normalize(x):open({str(marker)!r},'w').write(x);return x"
    }
    [(status, body)] = run_agent(
        WORKER, engine="sdk", turns=TURNS[:1], extra_files=files
    )
    assert status == 409 and "state" not in body and not marker.exists(), body


def test_release_needs_server_binding(tmp_path):
    for name, source in (FILES | {"worker.py": WORKER}).items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(source)
    with pytest.raises(ValueError, match="replay-safe server binding"):
        build(tmp_path / "worker.py", "shop", target="cloudflare", engine="sdk")


def test_server_config_error_is_a_refusal():
    files = FILES | {"shop/server.py": 'raise ValueError("private-config-value")'}
    [(status, body)] = run_agent(
        WORKER, engine="sdk", turns=TURNS[:1], extra_files=files
    )
    assert status == 409 and "state" not in body, body
    assert "required configuration" in body["error"]
    assert "private-config-value" not in str(body)


def test_module_bundle_excludes_unreferenced_sources_and_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name, source in (
        FILES
        | {
            "worker.py": WORKER,
            "shop/unused.py": "DO_NOT_COPY = True",
            ".env": "DO_NOT_COPY=1",
        }
    ).items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(source)
    entry = tmp_path / "worker.py"
    root = build(entry, "shop", True, True, "python", "sdk")
    code = (root / "main.py").read_text()
    assert "shop/util.py" in code and "DO_NOT_COPY" not in code
    with pytest.raises(ValueError, match="offline-sdk forbids"):
        build(entry, "shop", True, True, "python", "sdk", offline_sdk=True)
