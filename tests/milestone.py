"""Score frozen independent scenarios against SDK observations, never HTTP status alone.

No repository data belongs here. Store private source, plans, observations and
results in the caller's private directory. Only publish sanitized aggregates.
"""

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

LABELS = ("pass", "clear refusal", "silent divergence")
FIELDS = {"agent", "userdata", "history", "messages", "calls", "outputs", "handoffs"}
STRESS = {"cold", "duplicate", "changed_retry", "crash_after_write", "concurrency"}


def canonical(x):
    return json.dumps(x, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(x):
    return hashlib.sha256(canonical(x).encode()).hexdigest()


def classify(expected, observed):
    """An unobserved effect, exception or bad oracle is an incomplete test."""
    if not isinstance(observed, dict):
        raise TypeError("missing observation")
    status = observed["status"]
    if type(status) is not int:
        raise ValueError("status must be an integer")
    if not 200 <= status < 300:
        if (
            status in {400, 403, 409, 413, 422, 501}
            and observed.get("reason")
            and observed.get("unsupported") is True
            and observed.get("unchanged") is True
            and observed.get("effects") == []
            and not observed.get("messages")
            and not observed.get("events")
            and "state" not in observed
        ):
            return LABELS[1]
        raise ValueError("unexpected failure or unverified refusal")
    if not isinstance(expected, dict) or not FIELDS <= expected.keys():
        raise ValueError("incomplete SDK reference")
    actual = observed.get("trace")
    if not isinstance(actual, dict) or not FIELDS <= actual.keys():
        return LABELS[2]
    return LABELS[0] if canonical(expected) == canonical(actual) else LABELS[2]


def missing_coverage(plan, results):
    """A green subset can never open the five-application release gate."""
    repos = plan.get("repos", [])
    gaps = []
    ids = {repo["id"] for repo in repos}
    if len(ids) != 5 or len(repos) != 5:
        gaps.append("five distinct targets required")
    if len([r for r in repos if r.get("initial_role") == "holdout"]) != 3:
        gaps.append("three original holdouts required")
    if {case["repo"] for case in plan["cases"]} != ids:
        gaps.append("repository inventory mismatch")
    if any(
        c["model"] not in ("scripted", "provider")
        or c["engine"] not in ("workers", "sdk-container")
        or not c["turns"]
        for c in plan["cases"]
    ):
        gaps.append("invalid scenario matrix")
    for repo in repos:
        name = repo["id"]
        cases = [c for c in plan["cases"] if c["repo"] == name]
        engine = repo["engine"]
        if (
            not repo.get("commit")
            or not repo.get("source_sha256")
            or not repo.get("scenario_sha256")
            or not repo.get("agents")
        ):
            gaps.append(name + " missing source or independent inventory")
        if any(c["source_sha256"] != repo["source_sha256"] for c in cases):
            gaps.append(name + " different source")
        scripted = [
            c for c in cases if c["engine"] == engine and c["model"] == "scripted"
        ]
        if not any(c["model"] == "provider" and c["engine"] == engine for c in cases):
            gaps.append(name + " missing provider run")
        needs = STRESS | {"long", "dry_run"}
        for requirement in needs:
            if not any(requirement in c.get("checks", []) for c in scripted):
                gaps.append(name + " missing " + requirement)
        for field in ("agents", "tools", "handoffs"):
            for item in repo[field]:
                if not any(item in c.get(field, []) for c in scripted):
                    gaps.append(name + " uncovered " + field)
        for c in cases:
            if c["id"] not in results:
                continue
            row = results[c["id"]]
            # Naming a tool in a script does not prove the SDK executed it.
            traces = [
                t.get("reference") for t in row.get("turns", []) if isinstance(t, dict)
            ]
            traces = [t for t in traces if isinstance(t, dict)]
            observed = {
                "agents": [t.get("agent") for t in traces],
                "tools": [
                    call[0]
                    for t in traces
                    for call in (t.get("calls") or [])
                    if isinstance(call, list) and call
                ],
                "handoffs": [h for t in traces for h in (t.get("handoffs") or [])],
            }
            for field, seen in observed.items():
                if any(item not in seen for item in c.get(field, [])):
                    gaps.append(c["id"] + " unobserved " + field)
            if not set(c.get("checks", [])) <= set(row.get("verified", [])):
                gaps.append(c["id"] + " missing stress or deployment evidence")
    return gaps


def score(plan, results):
    if results["plan_sha256"] != digest(plan):
        raise ValueError("plan changed")
    rows = {}
    for r in results["rows"]:
        if r["id"] in rows:
            raise ValueError("duplicate evidence")
        rows[r["id"]] = r
    gaps = missing_coverage(plan, rows)
    buckets = defaultdict(Counter)
    missing = {}
    scored = {}
    scopes = set()
    for case in plan["cases"]:
        key = case["id"]
        if key in scored or key in missing:
            raise ValueError("duplicate scenario")
        mode = case["model"]
        if mode not in {"scripted", "provider"}:
            raise ValueError("unknown inference mode")
        repo, engine = case["repo"], case["engine"]
        scopes.add((repo, engine, mode))
        groups = [(repo, engine, mode), (repo, "*", mode), ("*", engine, mode)]
        for group in groups:
            buckets[group]["planned"] += 1
        result = rows.pop(key, None)
        outcomes = []
        try:
            if not result:
                raise ValueError("missing run or harness failure")
            if not (
                case["source_sha256"]
                == result["source_before"]
                == result["source_after"]
            ):
                raise ValueError("source changed")
            if not result["turns"]:
                raise ValueError("no turns")
            for index, t in enumerate(result["turns"]):
                label = classify(t.get("reference"), t["observed"])
                outcomes.append(label)
                if label == LABELS[1] and index != len(result["turns"]) - 1:
                    raise ValueError("scenario continued after refusal")
            # A matching transcript can conceal lost writes or cross-user state.
            for check in case.get("checks", []):
                proof = result.get("checks", {}).get(check)
                if (
                    not isinstance(proof, dict)
                    or not {"reference", "observed"} <= proof.keys()
                ):
                    raise ValueError("missing evidence for " + check)
                if proof["reference"] is None or proof["observed"] is None:
                    raise ValueError("unobserved check " + check)
                if canonical(proof["reference"]) != canonical(proof["observed"]):
                    outcomes.append(LABELS[2])
            if result.get("error"):
                raise ValueError("harness failure")
            if LABELS[2] in outcomes:
                label = LABELS[2]
            elif outcomes[-1] == LABELS[1]:
                label = LABELS[1]
            elif len(result["turns"]) != case["turns"]:
                raise ValueError("incomplete turn sequence")
            else:
                label = LABELS[0]
        except (KeyError, ValueError, TypeError) as e:
            missing[key] = str(e)
            if LABELS[2] not in outcomes:
                continue
            label = LABELS[2]
        scored[key] = label
        for group in groups:
            buckets[group][label] += 1
    if rows:
        raise ValueError("unplanned results")
    breakdown = []
    for (repo, engine, model), counts in sorted(buckets.items()):
        n = sum(counts[k] for k in LABELS)
        breakdown.append(
            dict(
                repo=repo,
                engine=engine,
                model=model,
                planned=counts["planned"],
                scored=n,
                pass_rate=counts["pass"] / counts["planned"],
                **{k: counts[k] for k in LABELS},
            )
        )
    return {
        "coverage_gaps": gaps,
        "scores": scored,
        "incomplete": missing,
        "breakdown": breakdown,
        "silent_divergences": sum(v == LABELS[2] for v in scored.values()),
        "complete": bool(scopes) and not missing and not gaps,
    }


def main():
    parser = argparse.ArgumentParser()
    for a in ("plan", "results", "output"):
        parser.add_argument(a, type=Path)
    args = parser.parse_args()
    result = score(
        json.loads(args.plan.read_text()), json.loads(args.results.read_text())
    )
    with args.output.open("x") as out:
        json.dump(result, out, indent=2)
    if not result["complete"] or result["silent_divergences"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
