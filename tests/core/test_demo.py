"""Verify the launcher without starting a live voice session."""

import importlib.util
import os
import runpy
import subprocess
import sys
from pathlib import Path

import pytest


DEMO = Path(__file__).resolve().parents[2] / "demo.py"


def test_voice_executes_the_original_console(monkeypatch, tmp_path):
    worker = tmp_path / "state_tracking.py"
    launch = runpy.run_path(str(DEMO))["voice"]
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    calls = []

    class Exec(Exception):
        pass

    def record(python, argv):
        calls.append((python, argv))
        raise Exec

    monkeypatch.setattr(os, "execv", record)
    with pytest.raises(Exec):
        launch(worker, False)
    assert calls == [(sys.executable, [sys.executable, str(worker), "console"])]


def test_voice_missing_plugins(monkeypatch):
    launch = runpy.run_path(str(DEMO))["voice"]
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    with pytest.raises(SystemExit, match="Install voice dependencies"):
        launch(DEMO, True)


def test_voice_rejects_changed_worker_and_provider_mode(tmp_path):
    worker = tmp_path / "state_tracking.py"
    worker.write_text("raise RuntimeError('unexpected execution')")
    for flags, message in [
        (["--voice"], "Expected the pinned upstream"),
        (["--voice-check"], "Expected the pinned upstream"),
        (["--provider", "--voice"], "not allowed"),
    ]:
        result = subprocess.run(
            [sys.executable, str(DEMO), str(worker), *flags],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 2 and message in result.stderr
