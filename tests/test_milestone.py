from copy import deepcopy

import pytest
from milestone import FIELDS, STRESS, classify, digest, score


def fixture():
    plan = {"repos": [], "cases": []}
    rows = []
    for i in range(5):
        repo = {
            "id": str(i),
            "initial_role": "holdout" if i >= 2 else "development",
            "commit": "a" * 40,
            "engine": "workers" if i % 2 else "sdk-container",
            "source_sha256": digest(i),
            "scenario_sha256": digest([i]),
            "agents": ["A"],
            "tools": ["f"],
            "handoffs": [],
        }
        plan["repos"].append(repo)
        for model in ("scripted", "provider"):
            checks = sorted(STRESS | {"long", "dry_run"}) if model == "scripted" else []
            case = {
                "id": str(i) + model,
                "repo": repo["id"],
                "engine": repo["engine"],
                "model": model,
                "source_sha256": repo["source_sha256"],
                "turns": 1,
                "agents": ["A"],
                "tools": ["f"],
                "checks": checks,
            }
            plan["cases"].append(case)
            trace = {
                "agent": "A",
                "calls": [["f", {"value": 0}]],
                "outputs": [["f", "ok", False]],
                "messages": ["Hi"],
                "history": [["assistant", "Hi"]],
                "userdata": {"n": 1},
                "handoffs": [],
            }
            rows.append(
                {
                    "id": case["id"],
                    "source_before": repo["source_sha256"],
                    "source_after": repo["source_sha256"],
                    "verified": checks,
                    "checks": {
                        k: {"reference": True, "observed": True} for k in checks
                    },
                    "turns": [
                        {
                            "reference": trace,
                            "observed": {"status": 200, "trace": deepcopy(trace)},
                        }
                    ],
                }
            )
    return plan, {"plan_sha256": digest(plan), "rows": rows}


@pytest.mark.parametrize("field", sorted(FIELDS))
def test_silent_difference(field):
    plan, results = fixture()
    results["rows"][0]["turns"][0]["observed"]["trace"][field] = "other"
    result = score(plan, results)
    assert (
        result["silent_divergences"] == 1
        and result["scores"]["0scripted"] == "silent divergence"
    )
    assert (
        next(
            r
            for r in result["breakdown"]
            if (r["repo"], r["engine"], r["model"]) == ("0", "*", "scripted")
        )["pass_rate"]
        == 0
    )


def test_refusal_requires_no_effects():
    refusal = {
        "status": 422,
        "reason": "requires RTC",
        "unsupported": True,
        "unchanged": True,
        "effects": [],
    }
    assert classify(None, refusal) == "clear refusal"
    for change in (
        {"effects": ["write"]},
        {"unchanged": False},
        {"status": 500},
        {"reason": ""},
        {"unsupported": False},
    ):
        with pytest.raises(ValueError):
            classify(None, {**refusal, **change})


def test_coverage():
    plan, results = fixture()
    assert score(plan, results)["complete"]
    results["rows"][0]["verified"] = []
    assert not score(plan, results)["complete"]
    results["rows"][0]["source_after"] = "wrong"
    assert "0scripted" in score(plan, results)["incomplete"]
    results["rows"].pop()
    assert "4provider" in score(plan, results)["incomplete"]
    plan["cases"].pop()
    with pytest.raises(ValueError):
        score(plan, results)
    results["plan_sha256"] = digest(plan)
    assert not score(plan, results)["complete"]


def test_late_failure_cannot_erase_an_observed_divergence():
    plan, results = fixture()
    row = results["rows"][0]
    row["turns"][0]["observed"]["trace"]["calls"] = []
    row["turns"].append({"observed": {"status": 500}})
    report = score(plan, results)
    assert report["silent_divergences"] == 1
    assert not report["complete"]


def test_matching_noops_do_not_prove_tool_coverage():
    plan, results = fixture()
    turn = results["rows"][0]["turns"][0]
    for trace in (turn["reference"], turn["observed"]["trace"]):
        trace["calls"] = []
    assert "0scripted unobserved tools" in score(plan, results)["coverage_gaps"]


def test_concurrent_state_mismatch_overrides_matching_transcript():
    plan, results = fixture()
    checks = results["rows"][0]["checks"]
    checks["concurrency"] = {"reference": [4, 4, 4, 4], "observed": [1, 1, 1, 1]}
    assert score(plan, results)["scores"]["0scripted"] == "silent divergence"
    del checks["concurrency"]
    assert "0scripted" in score(plan, results)["incomplete"]
