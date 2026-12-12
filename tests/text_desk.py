"""Two inbound turns, duplicate, fresh Worker per turn. Hosted model is opt-in."""

import argparse
import contextlib
import hashlib
import json
import os
import secrets
import tempfile
from pathlib import Path

import httpx

from livetxt.cli import build
from livetxt.testing import serve

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "examples/text_desk/worker.py"


def proof(real):
    before = hashlib.sha256(ENTRY.read_bytes()).hexdigest()
    bindings = dict(
        LIVETXT_KEY=secrets.token_hex(32), LIVETXT_TOKEN=secrets.token_hex(32)
    )
    if real:
        bindings["OPENAI_API_KEY"] = os.environ.pop("OPENAI_API_KEY")
        bindings["LIVETXT_MODEL"] = "gpt-4o-mini"
    with tempfile.TemporaryDirectory() as folder, contextlib.chdir(folder):
        Path("node_modules").symlink_to(ROOT / "node_modules")
        out = build(ENTRY, "desk", dev=not real, simulate=not real)
        vars_file = out / ".dev.vars"
        vars_file.touch(mode=0o600, exist_ok=True)
        vars_file.write_text(
            "".join(f"{k}={json.dumps(v)}\n" for k, v in bindings.items())
        )
        cmd = [
            ROOT / "node_modules/.bin/wrangler",
            "dev",
            "--local",
            "--ip",
            "127.0.0.1",
            "--show-interactive-dev-session=false",
        ]
        state = None
        for i, (tool, prompt) in enumerate(
            [
                (
                    "issue_reference",
                    "Please issue my store reference using your tool and tell me the exact code.",
                ),
                (
                    "request_transfer",
                    "Please request a human follow-up with your transfer tool and repeat the same reference in your reply.",
                ),
            ],
            1,
        ):
            body = {
                "From": "+12025550121",
                "To": "+12025550101",
                "MessageSid": f"local-{i}",
                "Body": prompt,
                "metadata": {"locale": "English"},
                "state": state,
            }
            if not real:
                body["model_frames"] = [{"name": tool, "args": {}}, "North-4826"]
            with (
                serve(cmd, out) as url,
                httpx.Client(
                    base_url=url,
                    headers={"Authorization": "Bearer " + bindings["LIVETXT_TOKEN"]},
                    trust_env=False,
                    timeout=90,
                ) as c,
            ):
                res = c.post("/v1/sms", json=body)
                if res.status_code != 200:
                    raise RuntimeError(
                        (res.status_code, res.json().get("error", "unknown"))
                    )
                data = res.json()
                events = data["events"]
                invoked = [
                    e["name"]
                    for e in events
                    if e["type"] == "tool" and not e["is_error"]
                ]
                assert invoked == [tool], invoked
                assert "North-4826" in " ".join(data["messages"])
                state = data["state"]
                assert state["userdata"] == dict(
                    store="North",
                    sender=body["From"],
                    locale="English",
                    reference="North-4826",
                    requested=i == 2,
                )
                assert [
                    e["attributes"]
                    for e in events
                    if e["type"] == "participant_attributes"
                ] == ([{"handoff.request": "North"}] if i == 2 else [])
                duplicate = c.post("/v1/sms", json=dict(body, state=state)).json()
                assert (
                    duplicate["duplicate"]
                    and duplicate["state"] == state
                    and not duplicate["events"]
                    and not duplicate["messages"]
                )
                print(
                    "turn",
                    i,
                    tool,
                    "reference preserved, duplicate suppressed",
                    flush=True,
                )
    assert hashlib.sha256(ENTRY.read_bytes()).hexdigest() == before
    print("OpenAI" if real else "Scripted", "passed", before)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--openai", action="store_true")
    proof(parser.parse_args().openai)
