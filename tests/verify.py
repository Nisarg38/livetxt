"""Run in a fresh temporary build directory. Requires npm ci and the test extra."""

import contextlib
import json
import os
from pathlib import Path
import secrets
from livetxt.testing import serve
import subprocess
import sys
import tempfile
import threading

import httpx
from scenarios import scenario

ROOT = Path(__file__).resolve().parents[1]
CLI = str(Path(sys.executable).parent / "livetxt")
WRANGLER = str(ROOT / "node_modules/.bin/wrangler")
os.environ.update(
    WRANGLER_SEND_METRICS="false", X_LOCAL_EXPLORER="false", WRANGLER_HIDE_BANNER="true"
)


def verify_release(tmp):
    release = tmp / ".livetxt/livetxt-worker-release"
    subprocess.run(
        [CLI, "deploy", ROOT / "worker.py", "--dry-run"], cwd=tmp, check=True
    )
    assert "vars" not in json.loads((release / "wrangler.json").read_text())
    bundle = tmp / ".livetxt/livetxt-worker-dist/main.py"
    assert bundle.read_bytes() == (release / "main.py").read_bytes()
    token = secrets.token_hex(32)
    (release / ".dev.vars").write_text(
        f"LIVETXT_TOKEN={token}\nLIVETXT_KEY={secrets.token_hex(32)}\n"
    )
    with serve(
        [WRANGLER, "dev", "--local", "--show-interactive-dev-session=false"], release
    ) as url:
        with httpx.Client(base_url=url, trust_env=False) as client:
            body = dict(id="1", conversation="a", input="add 8")
            assert client.post("/v1/run", json=body).status_code == 401
            client.headers["Authorization"] = "Bearer " + token
            assert (
                client.post("/v1/run", json=body).json()["messages"][-1] == "Result 8"
            )
            assert (
                client.post("/v1/run", json=dict(body, model_frames=[])).status_code
                == 403
            )
    print("Release bundle matched and authorization checks passed", flush=True)


def verify_provider(tmp):
    """An HTTP model double on loopback. No provider credentials or external requests."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    calls = []

    class Mock(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            assert self.headers["Authorization"] == "Bearer offline"
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(body)
            if len(calls) == 2:
                fn = dict(
                    name="lookup_weather",
                    arguments=json.dumps(
                        dict(location="Oslo", latitude="59", longitude="10")
                    ),
                )
                message = dict(
                    tool_calls=[dict(type="function", function=fn, id="abc")]
                )
            else:
                message = dict(
                    content="mock greeting" if len(calls) == 1 else "mock follow-up"
                )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(dict(choices=[dict(message=message)])).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Mock) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        directory = tmp / ".livetxt/model-test-dev"
        directory.mkdir()
        (directory / ".dev.vars").write_text(
            f"LIVETXT_MOCK_PORT={server.server_port}\n"
        )
        try:
            with serve(
                [CLI, "dev", ROOT / "examples/basic_agent.py", "--name", "model-test"],
                tmp,
            ) as url:
                response = httpx.post(
                    url + "/v1/run",
                    json=dict(id="1", conversation="a", input="weather"),
                    trust_env=False,
                    timeout=30,
                )
                assert response.status_code == 200, response.text[:500]
                assert response.json()["messages"] == [
                    "mock greeting",
                    "mock follow-up",
                ]
                assert len(calls) == 3
                assert "Kelly" in calls[0]["messages"][0]["content"]
                assert "greet" in calls[0]["messages"][1]["content"]
                schema = next(
                    t["function"]
                    for t in calls[1]["tools"]
                    if t["function"]["name"] == "lookup_weather"
                )
                assert set(schema["parameters"]["required"]) == {
                    "location",
                    "latitude",
                    "longitude",
                }
                assert calls[2]["messages"][-1]["role"] == "tool"
                assert "sunny" in calls[2]["messages"][-1]["content"]
        finally:
            server.shutdown()
    print(
        "HTTP model double received instructions, schema and real tool output",
        flush=True,
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
        tmp = Path(directory)
        (tmp / "node_modules").symlink_to(ROOT / "node_modules")
        verify_release(tmp)
        verify_provider(tmp)
        oracle = json.loads(
            subprocess.check_output(
                [sys.executable, ROOT / "tests/shop_sdk.py"],
                env={**os.environ, "PYTHONPATH": str(ROOT / "examples/shop")},
                text=True,
            )
        )
        for target, names in [
            ("python", ["shop", "dynamic_tool_creation"]),
            (
                "workers",
                [
                    "shop",
                    "multi_agent",
                    "dynamic_tool_creation",
                    "annotated_tool_args",
                    "expressive",
                ],
            ),
        ]:
            for name in names:
                f = (
                    ROOT
                    / "examples"
                    / (
                        "shop/worker.py"
                        if name == "shop"
                        else "upstream/expressive/agent.py"
                        if name == "expressive"
                        else "upstream/" + name + ".py"
                    )
                )
                cmd = [
                    CLI,
                    "dev",
                    f,
                    "--simulate",
                    "--target",
                    target,
                    "--name",
                    name.replace("_", "-"),
                ]
                with serve(cmd, tmp) as url:
                    trace = scenario(url, name)
                    if name == "shop":
                        assert oracle == trace, (oracle, trace)
                        print(
                            target, "matched SDK states, tools and messages", flush=True
                        )
        for name, args in [
            ("BASIC", [ROOT / "examples/basic_agent.py", "--simulate"]),
            ("DEMO", [ROOT / "worker.py"]),
        ]:
            os.environ[name] = stack.enter_context(serve([CLI, "dev", *args], tmp))
        subprocess.run(
            [sys.executable, "-m", "pytest", "-qs", "tests"], cwd=ROOT, check=True
        )
