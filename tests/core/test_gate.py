"""The offline comparison must flag both unexpected refusals and silent acceptance."""

from pathlib import Path
from runpy import run_path

import pytest

gate = run_path(str(Path(__file__).with_name("gate.py")))


@pytest.mark.parametrize("worker", sorted(gate["MEDIA"]))
def test_required_media_refusal(worker):
    reason = gate["REFUSALS"][worker]
    gate["check_refusal"](worker, 422, reason)
    for status, message in [(500, reason), (422, "unrelated restriction")]:
        with pytest.raises(AssertionError, match="unexpected"):
            gate["check_refusal"](worker, status, message)
    with pytest.raises(AssertionError, match="Missing required media refusal"):
        gate["measurements"](worker, [{"events": [], "model_inputs": []}])


def test_text_success_requires_the_comparison():
    with pytest.raises(AssertionError, match="unexpected"):
        gate["check_refusal"]("homepage/agent.py", 422, "suspended AgentTask")


def test_handoff_count_excludes_startup():
    rows = [
        dict(events=[["handoff", "a"], ["call", "route", {}]], model_inputs=[{}]),
        dict(events=[["output", "route", "", True], ["handoff", "b"]], model_inputs=[]),
    ]
    result = gate["measurements"]("example.py", rows)
    assert result == {
        "outcome": "matched",
        "turns": 2,
        "scripted_calls": 1,
        "tools": 1,
        "tool_errors": 1,
        "handoffs_after_start": 1,
        "rag_doubles": False,
    }
