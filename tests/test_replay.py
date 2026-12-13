"""Regression checks for signed state and automatic execution mode changes."""

import importlib.util
import json
from pathlib import Path

import pytest

from livetxt.cli import build

ROOT = Path(__file__).resolve().parents[1]
APPROVAL = ROOT / "examples/approval/worker.py"


def bundle(tmp_path, monkeypatch, source):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "app.py"
    path.write_text(source)
    root = build(path, "app", True, True, "python")
    spec = importlib.util.spec_from_file_location("bundle", root / "main.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.LOCAL_KEY = "test-only"
    return mod


def run(mod, i, state=None, frames=(), status=200):
    data = dict(
        input=str(i), conversation="alice", id=str(i), state=state, model_frames=frames
    )
    res = mod.dispatch(
        "/v1/run", "POST", {"content-type": "application/json"}, json.dumps(data)
    )
    assert res.status == status, res.body[:300]
    return json.loads(res.body)


@pytest.mark.parametrize(
    "operation",
    [
        "import sqlite3",
        "from urllib.request import urlopen",
        "open('ledger','a')",
        "import subprocess",
    ],
)
def test_block_before_task_execution(tmp_path, monkeypatch, operation):
    with pytest.raises(ValueError, match="unrecorded"):
        bundle(tmp_path, monkeypatch, operation + "\n" + APPROVAL.read_text())
    assert not (tmp_path / "ledger").exists()


def test_unserializable_agent_returns_to_snapshot(tmp_path, monkeypatch):
    src = APPROVAL.read_text().replace(
        'super().__init__(instructions="Take orders")',
        """super().__init__(instructions="Take orders")
        from collections import deque
        self.hidden = deque([1,2,3])

    async def llm_node(self, chat_ctx, tools, model_settings):
        self.hidden.remove(int(chat_ctx.items[-1].text_content))
        yield str(sum(self.hidden))
        if not self.hidden:
            self.hidden = None""",
    )
    mod = bundle(tmp_path, monkeypatch, src)
    state = None
    for i, expected in enumerate(["5", "3", "0"], 1):
        result = run(mod, i, state)
        assert result["messages"] == [expected]
        state = result["state"]
        assert state["mode"] == ("replay" if i < 3 else "snapshot")
    assert "journal" not in state


def test_divergence_prevents_resume(tmp_path, monkeypatch):
    mod = bundle(tmp_path, monkeypatch, APPROVAL.read_text())
    state = run(mod, 1, frames=[dict(name="order", args={})])["state"]
    # Emulate a validly signed recording from a divergent execution.
    state["journal"]["steps"][0]["records"][-1][0] = "mismatch"
    del state["signature"]
    state["signature"] = mod.sign(mod.LOCAL_KEY, state)
    assert "diverged" in run(mod, 2, state, status=409)["error"]


def test_nested_task_without_initial_snapshot(tmp_path, monkeypatch):
    mod = bundle(tmp_path, monkeypatch, APPROVAL.read_text())
    first = run(mod, 1, frames=[dict(name="order", args={})])
    second = run(mod, 2, first["state"], [dict(name="choose", args=dict(quantity=5))])
    assert second["messages"] == ["Confirm 5?"]
    final = run(
        mod,
        3,
        second["state"],
        [dict(name="answer", args=dict(yes=False)), "Cancelled"],
    )
    assert final["messages"] == ["Cancelled"]
    assert final["state"]["userdata"] == dict(quantity=0, confirmed=0)
    assert final["state"]["mode"] == "snapshot"


def test_untracked_dependency_write_blocked_in_sdk_replay(tmp_path, monkeypatch):
    # A dependency installed on the host is invisible to the static scanner.
    # The child audit hook must reject the second append even through an alias.
    import os

    deps = tmp_path / "external"
    deps.mkdir()
    monkeypatch.setenv(
        "PYTHONPATH", str(deps) + os.pathsep + os.environ.get("PYTHONPATH", "")
    )
    ledger = tmp_path / "ledger"
    (deps / "external_ledger.py").write_text(f"""def touch():
    with open({str(ledger)!r},'a') as out:
        out.write('1')
""")
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "agent.py"
    path.write_text(
        APPROVAL.read_text().replace(
            "    session = AgentSession",
            "    from external_ledger import touch\n    touch()\n    session = AgentSession",
        )
    )
    root = build(path, "app", True, True, "python", "sdk")
    spec = importlib.util.spec_from_file_location("bundle", root / "main.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.LOCAL_KEY = "test-only"
    first = run(mod, 1, frames=["Hi"])
    assert ledger.read_text() == "1"
    assert "Unrecorded I/O" in run(mod, 2, first["state"], ["Bye"], 409)["error"]
    assert ledger.read_text() == "1"


@pytest.mark.parametrize("kind", ["sdk.model", "http"])
def test_cached_result_preserves_pending_speech_order(tmp_path, monkeypatch, kind):
    import asyncio

    mod = bundle(tmp_path, monkeypatch, APPROVAL.read_text())

    def reject(error):
        raise error

    live = mod.Journal({"id": "one"}, None, reject)
    live.record("datetime.now", [], 10)
    live.record("time.time", [], 11)
    live.record(kind, "request", "reply")

    async def check():
        prior = {"journal": live.save()}
        tape = mod.Journal({"id": "two"}, prior, reject)
        tape.speech_step = tape.index
        started = asyncio.Event()

        async def cached():
            started.set()
            return await tape.replay_result(kind, "request")

        result = asyncio.create_task(cached())
        await asyncio.wait_for(started.wait(), timeout=1)
        assert not result.done() and tape.cursor == 0
        assert tape.record("datetime.now", []) == 10
        assert tape.record("time.time", []) == 11
        assert await result == "reply"
        assert tape.advance()

        for speech, payload in [(False, "request"), (True, "changed")]:
            mismatch = mod.Journal({"id": "two"}, prior, reject)
            mismatch.speech_step = mismatch.index if speech else mismatch.index - 1
            with pytest.raises(mod.Failure, match="Replay diverged"):
                await mismatch.replay_result(kind, payload)
            assert mismatch.cursor == 0

    asyncio.run(check())
