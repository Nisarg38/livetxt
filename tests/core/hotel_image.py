"""Exercise the generated hotel container over HTTP with loopback inference only."""

import asyncio
import hashlib
import json
import os
import runpy
import secrets
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

SHA = "c3788ee68747bcafb2534b9d2182cb222b78f6e5c5eabcff876e7f679937ab56"
MODEL = "google/gemma-4-31b-it"
PROMPTS = ["What is your cancellation policy?", "How long until check-in?"]


async def inside():
    sys.path.insert(0, "/tmp")
    from cli_inference import Gateway, submit
    from livekit import agents
    from livekit.agents import inference

    worker = Path("app/agent.py")
    assert hashlib.sha256(worker.read_bytes()).hexdigest() == SHA
    module = runpy.run_path(str(worker))
    policy = (
        (worker.parent / "policies/cancellation.md")
        .read_text()
        .partition("\n")[2]
        .strip()
    )
    calls = []

    class Hotel(Gateway):
        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path == "/v1/chat/completions" and req["model"] == MODEL
            assert self.headers["Authorization"].startswith("Bearer ")
            if not req.get("tools"):
                # The optional UI sends separate suggestions on a background task.
                return self.stream(req, "ui", {"content": "[]"})
            assert "lookup_policy" in {t["function"]["name"] for t in req["tools"]}
            i = len(calls)
            calls.append(req)
            answer = ["Welcome", None, "Policy", "Follow up"][i]
            delta = {"role": "assistant"}
            if answer:
                delta["content"] = answer
            else:
                delta["tool_calls"] = [
                    dict(
                        index=0,
                        id="policy",
                        type="function",
                        function=dict(
                            name="lookup_policy", arguments='{"topic":"cancellation"}'
                        ),
                    )
                ]
            self.stream(req, i, delta)

    with ThreadingHTTPServer(("127.0.0.1", 8081), Hotel) as gateway:
        threading.Thread(target=gateway.serve_forever, daemon=True).start()
        try:
            url = "http://127.0.0.1:8080/v1/run"
            request = dict(conversation="test", id="1", input=PROMPTS[0])
            first = submit(url, request)
            assert first["messages"] == ["Welcome", "Policy"]
            (output,) = [e for e in first["events"] if e["type"] == "tool_output"]
            assert output["output"] == policy and not output["error"]
            second = submit(
                url, dict(request, id="2", input=PROMPTS[1], state=first["state"])
            )
            assert second["messages"] == ["Follow up"]
            assert submit(url, dict(request, state=second["state"])) == dict(
                first, state=second["state"]
            )
            assert (
                first["state"]["memory"]["userdata"]["db"]
                == second["state"]["memory"]["userdata"]["db"]
            )
            actual = calls.copy()
            calls.clear()
            db = module["HotelDB"].from_bytes(module["_SEED_DB_BYTES"])
            async with agents.AgentSession(
                userdata=module["Userdata"](db=db),
                tools=[module["record_followup"]],
                llm=inference.LLM(model=MODEL),
                max_tool_steps=5,
            ) as session:
                await (
                    await session.start(
                        agent=module["HotelReceptionistAgent"](), capture_run=True
                    )
                )
                for text in PROMPTS:
                    await session.run(user_input=text)
            assert len(calls) == 4
            assert calls == actual, "inference requests diverged"
            print("Two HTTP turns, retries, hotel policy and four SDK requests matched")
        finally:
            gateway.shutdown()


def check(image):
    env = {
        "LIVEKIT_INFERENCE_URL": "http://127.0.0.1:8081/v1",
        "LIVEKIT_API_KEY": "local",
        "LIVEKIT_API_SECRET": secrets.token_hex(32),
        "LIVETXT_KEY": secrets.token_hex(32),
        "LIVETXT_TOKEN": secrets.token_hex(32),
    }
    helper = Path(__file__).resolve().with_name("cli_inference.py")
    cid = subprocess.check_output(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--tmpfs",
            "/tmp",
            "--cap-drop=ALL",
            *(arg for key in env for arg in ("-e", key)),
            image,
        ],
        text=True,
        env={**os.environ, **env},
    ).strip()
    try:
        subprocess.run(
            ["docker", "exec", "-i", cid, "sh", "-c", "cat > /tmp/cli_inference.py"],
            input=helper.read_bytes(),
            check=True,
        )
        subprocess.run(
            ["docker", "exec", "-i", cid, "python", "-", "inside"],
            input=Path(__file__).read_bytes(),
            check=True,
            timeout=180,
        )
    finally:
        subprocess.run(["docker", "stop", cid], check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    if sys.argv[1] == "inside":
        asyncio.run(inside())
    else:
        check(sys.argv[1])
