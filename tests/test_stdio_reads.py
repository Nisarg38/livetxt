"""Exercise real MCP child, loopback read and replay across fresh interpreters."""

import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from test_local_stdio import FILES, TURNS, WORKER

from livetxt.cli import build
from livetxt.testing import serve

SERVER = """
import os
from uuid import uuid4
from datetime import datetime, timezone
import httpx
from mcp.server.mcpserver import MCPServer

server=MCPServer("shop")
@server.tool()
async def lookup(item: str) -> str:
    async with httpx.AsyncClient() as client:
        try:
            url=os.environ["SHOP_ORIGIN"]
            if item=="remote":await client.get("https://example.invalid/catalog")
            if item=="custom":httpx.AsyncClient(transport=httpx.MockTransport(lambda req:None))
            if item=="write":await client.post(url+"/catalog")
            if item=="outside":await client.get(url+"/secret")
            if item=="raw":
                import socket
                socket.create_connection(("127.0.0.1",1))
            if item=="auth":await client.get(url+"/catalog",headers={"authorization":"no"})
            result=await client.get(url+"/catalog",params={"item":item})
            return result.json()["label"]+" "+uuid4().hex+" "+datetime.now(timezone.utc).isoformat()
        except Exception:
            return "caught"
if __name__=="__main__":
    server.run(transport="stdio")
"""


def write(tmp_path):
    for name, src in (
        FILES
        | {
            "shop/server.py": SERVER,
            "worker.py": WORKER.replace("import sys", "import sys, os").replace(
                "command=sys.executable,",
                'command=sys.executable,env={"SHOP_ORIGIN":os.environ["SHOP_ORIGIN"]},',
            ),
        }
    ).items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(src)
    return tmp_path / "worker.py"


def test_stdio_reads(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    worker = write(tmp_path)
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if "redirect" in self.path:
                self.send_response(307)
                self.send_header("location", "/secret")
            else:
                self.send_response(200)
            self.end_headers()
            if "huge" in self.path:
                self.wfile.write(b"x" * 100001)
                return
            self.wfile.write(json.dumps({"label": self.path}).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("SHOP_ORIGIN", f"http://127.0.0.1:{server.server_port}")
    try:
        with serve(
            [
                Path(sys.executable).parent / "livetxt",
                "dev",
                worker,
                "--target",
                "python",
                "--engine",
                "sdk",
                "--simulate",
                "--stdio-read",
                "shop.server:SHOP_ORIGIN/catalog",
            ],
            tmp_path,
        ) as url:

            def post(req, status=200):
                r = httpx.post(url + "/v1/run", json=req, timeout=95, trust_env=False)
                assert r.status_code == status, r.text[:390]
                if status != 200:
                    assert "state" not in r.json()
                return r.json()

            state = None
            for i, t in enumerate(TURNS):
                req = dict(t, conversation="alice", state=state, id=str(i))
                result = post(req)
                state = result["state"]
                event = next(e for e in result["events"] if e["type"] == "tool")
                assert t["input"] in event["output"] and not event["is_error"], event
                assert re.search(r" [a-f0-9]{32} \d{4}-", event["output"])
                assert post(dict(req, state=state))["duplicate"]
                post(dict(req, state=state, input="changed"), 409)
            assert hits == ["/catalog?item=coffee", "/catalog?item=tea"]
            for item in [
                "huge",
                "remote",
                "custom",
                "write",
                "auth",
                "outside",
                "redirect",
                "raw",
            ]:
                post(
                    {
                        "conversation": "b",
                        "id": item,
                        "input": item,
                        "model_frames": [
                            {"name": "lookup", "args": {"item": item}},
                            "done",
                        ],
                    },
                    413 if item == "huge" else 409,
                )
            assert hits == [
                "/catalog?item=coffee",
                "/catalog?item=tea",
                "/catalog?item=huge",
                "/catalog?item=redirect",
            ]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_binding_limits(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    worker = write(tmp_path)
    with pytest.raises(ValueError, match="Local MCP flags"):
        build(
            worker,
            "shop",
            False,
            False,
            "python",
            "sdk",
            stdio_reads=["shop.server:SHOP_ORIGIN/catalog"],
        )
    for route in (
        "other:SHOP_ORIGIN/a",
        "shop.server:LIVETXT_KEY/b",
        "shop.server:ORIGIN/a/../b",
        "shop.server:ORIGIN/*",
    ):
        with pytest.raises(ValueError, match="stdio-read"):
            build(worker, "shop", True, True, "python", "sdk", stdio_reads=[route])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX inherited descriptors")
def test_reap_suspended_children():
    import asyncio
    import os

    from livetxt.stdio_reads import reap_read_children

    async def launch():
        return await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import sys;sys.stdin.read()",
            stdin=asyncio.subprocess.PIPE,
        )

    with asyncio.Runner() as runner:
        proc = runner.run(launch())
        try:
            reap_read_children([proc])
            with pytest.raises(ChildProcessError):
                os.waitpid(proc.pid, os.WNOHANG)
        finally:
            proc.stdin.close()
