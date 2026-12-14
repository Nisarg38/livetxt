"""Predefined SDK imports may be shared in time, never across requests."""

import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from livetxt.core import TurnError, run_turn
from livetxt.core.pool import reserve


def test_isolated_preloads_and_replacement(tmp_path, monkeypatch):
    monkeypatch.setenv("LIVETXT_KEY", "parent-only")
    monkeypatch.setenv("LIVETXT_TOKEN", "parent-only")
    source = (
        Path(__file__).resolve().parents[2] / "examples/local/worker.py"
    ).read_text()
    file = tmp_path / "worker.py"
    file.write_text(
        source.replace(
            "return ctx.userdata.count",
            '''import os
        assert not {"LIVETXT_KEY","LIVETXT_TOKEN","TOOL_DIRTY"}.intersection(os.environ)
        os.environ["TOOL_DIRTY"]="yes"
        if os.environ["LIVETXT_REQUEST_ID"]=="crash":
            os._exit(76)
        return f"{os.getpid()}/{ctx.userdata.count}"''',
        ).replace("-> int:", "-> str:")
    )
    key = secrets.token_bytes(32)
    with reserve(file, 2) as workers:

        def ask(cid, turn="1", state=None):
            previews = []
            result = run_turn(
                file,
                dict(conversation=cid, id=turn, input="hi", state=state),
                key=key,
                workers=workers,
                on_event=previews.append,
            )
            (out,) = [e for e in previews if e["type"] == "tool_output"]
            assert out in result["events"]
            return out["output"].split("/"), result["state"]

        with ThreadPoolExecutor(2) as executor:
            (a, state), (b, other) = executor.map(ask, ["alice", "bob"])
        assert a[0] != b[0] and a[1] == b[1] == "1"
        with pytest.raises(TurnError) as err:
            ask("alice", "crash", state)
        assert err.value.status == 500
        c, _ = ask("alice", "2", state)
        assert c[0] not in (a[0], b[0]) and c[1] == "2"
        assert other["memory"]["userdata"]["count"] == 1
    for pid in (a[0], b[0], c[0]):
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)


def test_reserve_bound(tmp_path):
    with (
        pytest.raises(ValueError, match="0, 1 or 2"),
        reserve(tmp_path / "worker.py", 3),
    ):
        pytest.fail("invalid reserve started")


def test_replacements_must_signal_before_checkout(tmp_path, monkeypatch):
    import time
    import select
    from livetxt.core import pool

    worker = tmp_path / "worker.py"
    with reserve(worker, 1) as take:
        monkeypatch.setattr(
            pool,
            "START",
            """import pathlib,sys,time
pathlib.Path("started").touch()
while not pathlib.Path("release").exists(): time.sleep(.01)
sys.stdout.buffer.write(b"R")
sys.stdout.buffer.flush()
sys.stdin.buffer.read()
""",
        )
        with take(worker) as pair:
            assert pair is not None
        deadline = time.monotonic() + 10
        while not (tmp_path / "started").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (tmp_path / "started").exists()
        with take(worker) as pair:
            assert pair is None
        (tmp_path / "release").touch()
        for _ in range(100):
            with take(worker) as pair:
                if pair:
                    assert not select.select([pair[0].stdout], [], [], 0)[0]
                    return
            time.sleep(0.02)
        pytest.fail("No ready replacement")
