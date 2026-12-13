import http.server
import importlib.util
import json
import os
import socketserver
import tempfile
import threading
from pathlib import Path
from livetxt.cli import build

CLEAN_REPO = Path(__file__).resolve().parents[1]


class MockOpenAI:
    """Loopback OpenAI Chat Completions server supporting both JSON and SSE streaming."""

    def __init__(self, handler_fn):
        self.handler_fn = handler_fn
        self.received = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n).decode())
                outer.received.append((self.path, dict(self.headers), body))
                resp = outer.handler_fn(body, len(outer.received) - 1)
                if isinstance(resp, tuple):
                    status, resp = resp
                    if status != 200:
                        self.send_error(status)
                        return
                if body.get("stream"):
                    msg = resp["choices"][0]["message"]
                    chunks = []
                    if msg.get("content"):
                        chunks.append(
                            {
                                "id": "c1",
                                "object": "chat.completion.chunk",
                                "created": 1,
                                "model": "mock",
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {
                                            "role": "assistant",
                                            "content": msg["content"],
                                        },
                                        "finish_reason": None,
                                    }
                                ],
                            }
                        )
                    if msg.get("tool_calls"):
                        for idx, tc in enumerate(msg["tool_calls"]):
                            chunks.append(
                                {
                                    "id": "c1",
                                    "object": "chat.completion.chunk",
                                    "created": 1,
                                    "model": "mock",
                                    "choices": [
                                        {
                                            "index": 0,
                                            "delta": {
                                                "role": "assistant",
                                                "tool_calls": [
                                                    {
                                                        "index": idx,
                                                        "id": tc["id"],
                                                        "type": "function",
                                                        "function": {
                                                            "name": tc["function"][
                                                                "name"
                                                            ],
                                                            "arguments": tc["function"][
                                                                "arguments"
                                                            ],
                                                        },
                                                    }
                                                ],
                                            },
                                            "finish_reason": None,
                                        }
                                    ],
                                }
                            )
                    chunks.append(
                        {
                            "id": "c1",
                            "object": "chat.completion.chunk",
                            "created": 1,
                            "model": "mock",
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {},
                                    "finish_reason": resp["choices"][0].get(
                                        "finish_reason", "stop"
                                    ),
                                }
                            ],
                        }
                    )
                    data = (
                        "".join(f"data: {json.dumps(c)}\n\n" for c in chunks)
                        + "data: [DONE]\n\n"
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                else:
                    data = json.dumps(resp).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.srv = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.srv.shutdown()
        self.srv.server_close()


def run_agent(
    worker_or_source,
    *,
    engine="portable",
    turns=(),
    simulate=True,
    env_extra=None,
    extra_files=None,
    run_from_other_cwd=False,
    end_call="refuse",
    omit_voice_timers=(),
):
    """Build and dispatch HTTP turns against a worker path or inline Python source."""
    orig_cwd = os.getcwd()
    old_env = {}
    if env_extra:
        for k, v in env_extra.items():
            old_env[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    try:
        with (
            tempfile.TemporaryDirectory() as td,
            tempfile.TemporaryDirectory() as run_td,
        ):
            os.chdir(td)
            if isinstance(worker_or_source, Path):
                entry = worker_or_source.resolve()
            else:
                entry = Path(td) / "agent.py"
                entry.write_text(worker_or_source)
                for fname, fcontent in (extra_files or {}).items():
                    fp = Path(td) / fname
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_text(fcontent)
            root = build(
                entry,
                "repro",
                dev=True,
                simulate=simulate,
                target="python",
                engine=engine,
                end_call=end_call,
                omit_voice_timers=omit_voice_timers,
            )
            if run_from_other_cwd:
                os.chdir(run_td)
            spec = importlib.util.spec_from_file_location("main", root / "main.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.LOCAL_KEY = "repro-test-key"
            state = None
            out = []
            for i, t in enumerate(turns, 1):
                req = dict(t)
                headers = req.pop("_headers", {})
                route = req.pop("_route", "/v1/run")
                ctype = req.pop("_content_type", "application/json")
                raw_body = req.pop("_raw_body", None)
                if raw_body is None:
                    req.setdefault("conversation", "conv1")
                    req.setdefault("id", str(i))
                    if state is not None and "state" not in req:
                        req["state"] = state
                    raw_body = json.dumps(req)
                res = mod.dispatch(
                    route, "POST", {"content-type": ctype, **headers}, raw_body
                )
                try:
                    body = json.loads(res.body)
                except Exception:
                    body = {"raw": res.body}
                out.append((res.status, body))
                if res.status == 200 and "state" in body:
                    state = body["state"]
                elif res.status != 200 and not t.get("_continue_on_error"):
                    break
            return out
    finally:
        os.chdir(orig_cwd)
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
