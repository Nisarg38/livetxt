import json
import os
import sys
import tempfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from livetxt.testing import serve

NODE_MODULES = Path(__file__).resolve().parents[1] / "node_modules"


def with_workerd(source, fn, extra_files=None):
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "node_modules").symlink_to(NODE_MODULES)
        p = tmp / "agent.py"
        p.write_text(source)
        for k, v in (extra_files or {}).items():
            fp = tmp / k
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(v)
        cmd = [
            sys.executable,
            "-m",
            "livetxt.cli",
            "dev",
            str(p),
            "--target",
            "workers",
            "--simulate",
        ]
        old = os.environ.get("WRANGLER_SEND_METRICS")
        os.environ["WRANGLER_SEND_METRICS"] = "false"
        try:
            with serve(cmd, tmp) as url:
                fn(url)
        finally:
            if old is None:
                os.environ.pop("WRANGLER_SEND_METRICS", None)
            else:
                os.environ["WRANGLER_SEND_METRICS"] = old


SRC_TXT = """
from pathlib import Path
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli
PROMPT = (Path(__file__).parent / "prompt.md").read_text(encoding="utf-8")
class A(Agent):
    def __init__(self): super().__init__(instructions=PROMPT)
async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""


def check_txt(url):
    req = Request(
        url + "/v1/run",
        data=json.dumps(
            {"conversation": "c", "id": "1", "input": "hi", "model_frames": ["ok"]}
        ).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(req, timeout=30) as response:
        assert json.load(response)["messages"] == ["ok"]


with_workerd(SRC_TXT, check_txt, extra_files={"prompt.md": "Hello"})


SRC_COMBO = """
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, function_tool
class B(Agent):
    def __init__(self): super().__init__(instructions="B")
class A(Agent):
    def __init__(self): super().__init__(instructions="A")
    @function_tool
    async def handoff(self): return B(), "Transferred with payload"
async def entrypoint(ctx: JobContext):
    await AgentSession(llm="openai/gpt-4o-mini").start(agent=A(), room=ctx.room)
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""


def check_combo(url):
    req = Request(
        url + "/v1/stream",
        data=json.dumps(
            {"conversation": "c1", "id": "1", "input": "hi", "model_frames": ["Hello"]}
        ).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(req, timeout=30) as r:
        events = [
            json.loads(ln[6:])
            for ln in r.read().decode().splitlines()
            if ln.startswith("data: ")
        ]
        types = [e["type"] for e in events]
        print("[workerd] /v1/stream event types:", types)
        assert "delta" in types

    req_bad = Request(
        url + "/v1/stream",
        data=json.dumps(
            {
                "conversation": "c1",
                "id": "2",
                "input": "hi",
                "state": {"bad": 1},
                "model_frames": ["x"],
            }
        ).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        urlopen(req_bad, timeout=30)
        raise AssertionError("invalid state accepted")
    except HTTPError as r:
        body = r.read().decode().strip()
        print("[workerd] /v1/stream invalid state:", r.status, body)
        assert r.status == 409

    req_ho = Request(
        url + "/v1/run",
        data=json.dumps(
            {
                "conversation": "c2",
                "id": "1",
                "input": "go",
                "model_frames": [{"name": "handoff", "args": {}}, "Expected reply"],
            }
        ).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(req_ho, timeout=30) as r:
        d = json.loads(r.read().decode())
        print("[workerd] tuple handoff:", r.status, d["messages"], d["state"]["agent"])
        assert d["messages"] == ["Expected reply"] and d["state"]["agent"] == "B"


with_workerd(SRC_COMBO, check_combo)
print("Worker conformance passed")
