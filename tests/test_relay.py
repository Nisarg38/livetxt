"""Relay stays optional and never replaces the standard LiveTxt builder."""

import json
import shutil
import sys
from pathlib import Path

import pytest

from livetxt.cli import build
from livetxt.relay import main
from livetxt.relay.planner import validate

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def test_relay_static_no_execution(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    src = (EXAMPLES / "shop/worker.py").read_text()
    shutil.copytree(EXAMPLES / "shop", tmp_path / "shop")
    entry = tmp_path / "shop/worker.py"
    entry.write_text('raise RuntimeError("must not run on conversion")\n' + src)
    monkeypatch.setitem(sys.modules, "livekit", None)
    main(["analyze", str(entry)])
    main(["compile", str(entry)])
    main(["diff", str(entry)])
    assert entry.read_text().startswith("raise RuntimeError")
    generated = entry.parent / ".livetxt/relay-worker/main.py"
    standard = build(entry, "relay", target="python") / "main.py"
    assert standard.read_bytes() == generated.read_bytes()
    entry.write_text(src)
    with pytest.raises(SystemExit):
        main(["verify", str(entry)])


def test_relay_verify(tmp_path):
    for app in ("approval", "shop"):
        root = tmp_path / app
        shutil.copytree(EXAMPLES / app, root)
        entry = str(root / "worker.py")
        main(["analyze", entry])
        main(["compile", entry])
        main(["verify", entry])

    def report(app):
        return json.loads(
            (tmp_path / app / ".livetxt/relay-worker/evidence.json").read_text()
        )

    assert report("shop")["sdk"] is None
    assert [row["mode"] for row in report("approval")["trace"]] == [
        "snapshot",
        "replay",
        "replay",
        "snapshot",
    ]
    assert [row["agent"] for row in report("shop")["trace"]] == [
        "Ordering",
        "Ordering",
        "Router",
    ]
    (tmp_path / "shop/worker.relay.lock").write_text("{}")
    with pytest.raises(SystemExit):
        main(["verify", entry])
    assert not (tmp_path / "shop/.livetxt/relay-worker/evidence.json").exists()


def test_invalid_scenario_cannot_drop_baseline(tmp_path):
    root = tmp_path / "shop"
    shutil.copytree(EXAMPLES / "shop", root)
    entry = str(root / "worker.py")
    main(["analyze", entry, "--agent", "rules"])
    manifest = root / "worker.relay.json"
    data = json.loads(manifest.read_text())
    assert data["turns"] == {"baseline": 3, "proposal": 12}
    data["proposal"]["code"] = "invalid"
    manifest.write_text(json.dumps(data))
    with pytest.raises(SystemExit):
        main(["compile", entry])


@pytest.mark.parametrize("steps", [[True], [0], [4], [], [1] * 17])
def test_strict_plan(steps):
    with pytest.raises(ValueError):
        validate({"scale": 1, "steps": steps}, 3)


def test_relay_mismatch_rejected(tmp_path):
    root = tmp_path / "shop"
    shutil.copytree(EXAMPLES / "shop", root)
    entry = str(root / "worker.py")
    cases = root / "turns.json"
    data = json.loads(cases.read_text())
    data[0]["expect"]["messages"] = ["incorrect"]
    cases.write_text(json.dumps(data))
    main(["analyze", entry])
    main(["compile", entry])
    with pytest.raises(SystemExit):
        main(["verify", entry])
    assert not (root / ".livetxt/relay-worker/evidence.json").exists()


def test_rule_proposals_preserve_nested_confirmation(tmp_path):
    root = tmp_path / "approval"
    shutil.copytree(EXAMPLES / "approval", root)
    entry = str(root / "worker.py")
    main(["analyze", entry, "--agent", "rules"])
    main(["compile", entry])
    main(["verify", entry])
    evidence = json.loads((root / ".livetxt/relay-worker/evidence.json").read_text())
    assert len(evidence["trace"]) == 16


@pytest.mark.parametrize(
    "count,numeric", [(9, True), (12, False), (16, False), (22, True)]
)
def test_rules_keep_the_full_baseline(count, numeric):
    from livetxt.relay import expand
    from livetxt.relay.planner import rules

    rows = [
        {
            "input": str(i),
            "model_frames": (
                [{"calls": [{"name": "add", "args": {"n": 1}}]}] if numeric else []
            )
            + ["ok"],
        }
        for i in range(count)
    ]
    steps = [{"request": row} for row in rows]
    result = expand(steps, rules(rows))
    assert result["baseline"] == steps
    assert 0 < len(result["proposal"]) <= 16
    if numeric:
        assert (
            result["proposal"][0]["request"]["model_frames"][0]["calls"][0]["args"]["n"]
            == 5
        )
        assert rows[0]["model_frames"][0]["calls"][0]["args"]["n"] == 1


def test_official_positive_transcript_with_sdk(tmp_path):
    entry = tmp_path / "basic_agent.py"
    shutil.copyfile(EXAMPLES / "basic_agent.py", entry)
    cases = json.loads((EXAMPLES / "basic-turns.json").read_text())
    (tmp_path / "turns.json").write_text(json.dumps(cases[:2]))
    main(["analyze", str(entry)])
    main(["compile", str(entry)])
    main(["verify", str(entry), "--sdk"])


def test_sdk_reference_package_moderation_and_agent_model(tmp_path):
    package = tmp_path / "shop_relay"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "records.py").write_text(
        "from pydantic import BaseModel\nclass Customer(BaseModel):\n    visits: int = 1\n"
    )
    entry = package / "worker.py"
    entry.write_text("""
from livekit import agents
from .records import Customer

server = agents.AgentServer()
class Desk(agents.Agent):
    def __init__(self):
        super().__init__(instructions='Help', llm='openai/gpt-4o-mini')

    async def on_user_turn_completed(self, turn_ctx, new_message):
        if new_message.text_content == 'blocked':
            self.session.say('Denied', add_to_chat_ctx=False)
            raise agents.StopResponse()

    @agents.function_tool
    async def active(self) -> bool:
        '''Membership status.'''
        return True

@server.rtc_session()
async def dispatch(ctx):
    session = agents.AgentSession(userdata=Customer())
    await session.start(agent=Desk(), room=ctx.room)

if __name__ == '__main__':
    agents.cli.run_app(server)
""")
    (package / "turns.json").write_text(
        json.dumps(
            [
                {
                    "request": {"input": "blocked", "model_frames": []},
                    "expect": {"messages": ["Denied"]},
                },
                {
                    "request": {
                        "input": "status",
                        "model_frames": [{"name": "active", "args": {}}, "Active"],
                    },
                    "expect": {
                        "messages": ["Active"],
                        "state": {"userdata": {"visits": 1}},
                    },
                },
            ]
        )
    )
    main(["analyze", str(entry)])
    main(["compile", str(entry)])
    main(["verify", str(entry), "--sdk"])
