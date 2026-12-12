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
