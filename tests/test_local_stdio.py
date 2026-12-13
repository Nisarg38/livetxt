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


def test_child_flags_are_explicit_and_scoped(tmp_path, monkeypatch):
    import sys
    from pathlib import Path

    import httpx

    from livetxt.testing import serve

    monkeypatch.chdir(tmp_path)
    worker = WORKER.replace(
        "command=sys.executable,",
        'command=sys.executable, env={"SHOP_WRITE_ACCESS":"yes"},',
    )
    files = FILES | {
        "worker.py": worker,
        "shop/util.py": """
import os
def normalize(x):
    assert os.getenv("SHOP_LOOKUPS_ONLY")=="1"
    assert "SHOP_WRITE_ACCESS" not in os.environ
    return x.upper()
""",
    }
    for name, source in files.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(source)
    options = {
        "stdio_flags": ["shop.server:SHOP_LOOKUPS_ONLY"],
        "stdio_unset": ["shop.server:SHOP_WRITE_ACCESS"],
    }
    entry = tmp_path / "worker.py"
    with pytest.raises(ValueError, match="Local MCP flags"):
        build(entry, "shop", target="python", engine="sdk", **options)
    for bad in [
        "other.server:SHOP_TEST",
        "shop.server:LD_PRELOAD",
        "shop.server:SHOP_TEST=1",
    ]:
        with pytest.raises(ValueError):
            build(entry, "shop", True, True, "python", "sdk", stdio_flags=[bad])
    with pytest.raises(ValueError, match="Duplicate"):
        build(
            entry,
            "shop",
            True,
            True,
            "python",
            "sdk",
            stdio_flags=["shop.server:SHOP_TEST"],
            stdio_unset=["shop.server:SHOP_TEST"],
        )
    cmd = [
        str(Path(sys.executable).parent / "livetxt"),
        "dev",
        str(entry),
        "--target",
        "python",
        "--engine",
        "sdk",
        "--simulate",
        "--stdio-flag",
        options["stdio_flags"][0],
        "--stdio-unset",
        options["stdio_unset"][0],
    ]
    with serve(cmd, tmp_path) as url:
        response = httpx.post(
            url + "/v1/run",
            json={**TURNS[0], "id": "one", "conversation": "shop"},
            timeout=90,
        )
        assert response.status_code == 200, response.text[:140]
        (tool,) = [e for e in response.json()["events"] if e["type"] == "tool"]
        assert not tool["is_error"] and "COFFEE" in tool["output"]
    assert entry.read_text() == worker


def test_background_lookup_settles_before_cold_turn_boundary():
    source = (
        WORKER.replace("import sys", "import sys, asyncio, datetime")
        .replace(
            "    @function_tool\n    async def lookup(item: str) -> str:",
            """    data={"results":[]}
    @function_tool
    async def lookup(item: str) -> str:
        asyncio.create_task(collect(item))
        return "requested"

    async def collect(item):""",
        )
        .replace(
            "return result.content[0].text",
            'data["results"].append([result.content[0].text,datetime.datetime.now().isoformat()])',
        )
        .replace("await AgentSession(llm=", "await AgentSession(userdata=data,llm=")
    )
    rows = run_agent(source, engine="sdk", turns=TURNS, extra_files=FILES)
    assert [status for status, _ in rows] == [200, 200], rows
    first, second = [body["state"]["userdata"]["results"] for _, body in rows]
    assert first == second[:1]
    assert [text for text, _ in second] == ["COFFEE", "TEA"]


def test_explicit_child_action_requires_signed_grant_and_recovers(
    tmp_path, monkeypatch
):
    import json
    import secrets
    import sqlite3
    import sys
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from pathlib import Path

    import httpx

    from livetxt.action_protocol import session_headers
    from livetxt.receipts import ActionConflict, TextBinding, transact
    from livetxt.testing import serve

    secret, key, sid = (
        secrets.token_hex(32),
        secrets.token_hex(32),
        secrets.token_hex(16),
    )
    db = tmp_path / "orders.sqlite"
    requests = []

    def apply(conn, owner, data):
        assert data["module"] == "shop.server" and data["name"] == "lookup"
        conn.execute("CREATE TABLE orders(owner,item)")
        conn.execute(
            "INSERT INTO orders VALUES(?,?)", (owner, data["arguments"]["item"])
        )
        return {
            "content": [{"type": "text", "text": "reserved"}],
            "isError": False,
            "structuredContent": {"result": "reserved"},
        }

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(self.headers["idempotency-key"])
            try:
                result = transact(
                    db,
                    secret,
                    self.headers,
                    self.rfile.read(int(self.headers["Content-Length"])),
                    authorize_session=lambda c, s, i: (
                        TextBinding("customer", sid) if i == sid else None
                    ),
                    apply=apply,
                )
            except ActionConflict:
                self.send_error(409)
                return
            if len(requests) == 1:
                self.close_connection = True
                return
            if len(requests) == 3:
                # Corrupt only the acknowledgment after the transaction commits.
                result.pop("structuredContent")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

    source = WORKER.replace(
        "await client.initialize()",
        "await client.initialize()\n            await client.list_tools()",
    )
    for filename, text in (FILES | {"worker.py": source}).items():
        file = tmp_path / filename
        file.parent.mkdir(exist_ok=True)
        file.write_text(text)
    with HTTPServer(("127.0.0.1", 0), Handler) as backend:
        threading.Thread(target=backend.serve_forever, daemon=True).start()
        monkeypatch.setenv(
            "LIVETXT_ACTION_URL", f"http://127.0.0.1:{backend.server_port}/reserve"
        )
        monkeypatch.setenv("LIVETXT_ACTION_KEY", secret)
        monkeypatch.setenv("LIVETXT_SESSION_KEY", key)
        cmd = [
            str(Path(sys.executable).parent / "livetxt"),
            "dev",
            "worker.py",
            "--target",
            "python",
            "--engine",
            "sdk",
            "--simulate",
            "--stdio-action",
            "shop.server:lookup",
        ]
        try:
            with serve(cmd, tmp_path) as url:

                def post(body, status):
                    r = httpx.post(
                        url + "/v1/run",
                        json=body,
                        headers=session_headers(key, "/v1/run", sid, body),
                        timeout=90,
                    )
                    assert r.status_code == status, r.text[:160]
                    if status != 200:
                        assert "state" not in r.json()
                    return r.json()

                order = {**TURNS[0], "conversation": "shop", "id": "one"}
                post(order, 503)
                post({**order, "model_frames": TURNS[1]["model_frames"]}, 409)
                post(order, 502)
                result = post(order, 200)
                assert any(e.get("output") == "reserved" for e in result["events"])
                post(
                    {
                        "conversation": "shop",
                        "id": "two",
                        "input": "status",
                        "model_frames": ["ok"],
                        "state": result["state"],
                    },
                    200,
                )
                assert len(requests) == 4 and len(set(requests)) == 1
        finally:
            backend.shutdown()
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT * FROM orders").fetchall() == [
            ("customer", "coffee")
        ]
