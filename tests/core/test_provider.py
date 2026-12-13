"""Exercise the OpenAI Responses client against a loopback stream, with no external account."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


@pytest.mark.parametrize("variable", ["LIVETXT_STATE_EXAMPLE", "LIVETXT_TRANSFER_EXAMPLE"])
def test_provider_wire(variable):
    example = os.environ.get(variable)
    if not example:
        pytest.skip(f"Set {variable} to the pinned upstream example")
    answers = [
        "Welcome",
        ("adjust_rapport", {"delta": 12}),
        "Greetings",
        ("return_to_main", {}),
        "Again",
        "OK",
    ]

    if variable == "LIVETXT_TRANSFER_EXAMPLE":
        answers = [
            ("change_agent", {}),
            "The ocean is vast.",
            ("change_agent", {}),
            "Blue.",
        ]

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert (
                self.path == "/v1/responses"
                and req["model"] == "gpt-6-luna"
                and req["store"] == False
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            msg = answers.pop(0)
            rid = str(len(answers))
            resp = dict(
                id="resp_" + rid,
                created_at=1710000000,
                model=req["model"],
                object="response",
                output=[],
                parallel_tool_calls=False,
                tool_choice="auto",
                tools=req.get("tools", []),
                status="completed",
            )

            def send(t, n, **kw):
                self.wfile.write(
                    (
                        "event: "
                        + t
                        + "\ndata: "
                        + json.dumps(dict(type=t, sequence_number=n, **kw))
                        + "\n\n"
                    ).encode()
                )

            send("response.created", 0, response=resp)
            if isinstance(msg, str):
                send(
                    "response.output_text.delta",
                    1,
                    item_id="msg_" + rid,
                    content_index=0,
                    output_index=0,
                    delta=msg,
                    logprobs=[],
                )
            else:
                assert msg[0] in [x["name"] for x in req["tools"]]
                item = dict(
                    name=msg[0],
                    type="function_call",
                    arguments=json.dumps(msg[1]),
                    id="fc_" + rid,
                    call_id="call_" + rid,
                    status="completed",
                )
                send("response.output_item.done", 1, output_index=0, item=item)
                resp["output"] = [item]
            send("response.completed", 2, response=resp)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parents[2] / "demo.py"),
                example,
                "--provider",
            ],
            env=dict(
                os.environ,
                OPENAI_BASE_URL="http://127.0.0.1:%d/v1" % srv.server_port,
                OPENAI_API_KEY="offline",
                OPENAI_MODEL="gpt-6-luna",
                NO_PROXY="127.0.0.1",
            ),
            check=True,
            timeout=90,
        )
    finally:
        srv.shutdown()
        srv.server_close()
    assert not answers
