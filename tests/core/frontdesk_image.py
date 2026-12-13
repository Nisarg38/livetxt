"""Check the packaged front desk with one offline Docker container per request."""

import json
import secrets
import subprocess
import sys
from pathlib import Path


def inside():
    from livetxt.core import TurnError, run_turn

    key, data, frames, demo = json.load(sys.stdin)
    factory = Path("/tmp/model.py")
    factory.write_text(
        demo
        + f"""
def create_model(*args, **kwargs):
    model = script()
    model.frames = {frames!r}
    return model
"""
    )
    try:
        result = run_turn(
            "app/agent.py",
            data,
            key=bytes.fromhex(key),
            model_factory=factory,
            userdata_codec="app/.livetxt-userdata.py",
        )
    except TurnError as exc:
        result = {"status": exc.status, "error": str(exc)}
    print(json.dumps(result))


def check(image):
    key = secrets.token_hex(32)
    demo = (Path(__file__).resolve().parents[2] / "demo.py").read_text()

    def turn(number, state, frames):
        request = {
            "id": str(number),
            "conversation": "calendar",
            "input": f"request {number}",
            "state": state,
        }
        result = subprocess.run(
            [
                "docker",
                "run",
                "--pull=never",
                "--rm",
                "--read-only",
                "--network=none",
                "--cap-drop=ALL",
                "--tmpfs",
                "/tmp",
                "-i",
                "--entrypoint",
                "python",
                image,
                "-c",
                Path(__file__).read_text(),
                "inside",
            ],
            input=json.dumps([key, request, frames, demo]),
            text=True,
            stdout=subprocess.PIPE,
            check=True,
            timeout=110,
        )
        return json.loads(result.stdout)

    def search(period):
        return {"name": "list_available_slots", "args": {"range": period}}

    def book(slot):
        return {"name": "schedule_appointment", "args": {"slot_id": slot}}

    def offers(response):
        (output,) = [e for e in response["events"] if e["type"] == "tool_output"]
        assert not output["error"]
        return {line.split()[0] for line in output["output"].splitlines()}

    first = turn(1, None, ["Hello", search("+1month"), "Options"])
    assert "state" in first, first
    second = turn(2, first["state"], [search("+2week"), "Shorter list"])
    assert "state" in second, second
    assert first["state"]["memory"]["userdata"] == second["state"]["memory"]["userdata"]
    assert offers(second) and offers(second) < offers(first)
    slot = min(offers(first) - offers(second))
    # A lost offer would return a tool error instead of starting GetEmailTask.
    attempt = turn(3, second["state"], [book(slot), "Email?"])
    assert attempt.get("status") == 422 and "suspended AgentTask" in attempt["error"]
    print(
        "Three fresh containers preserved the calendar and reached the email task. No booking."
    )


if __name__ == "__main__":
    if sys.argv[1] == "inside":
        inside()
    else:
        check(sys.argv[1])
