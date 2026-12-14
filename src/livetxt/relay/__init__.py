"""Optional review contracts and independent cold-turn checks for LiveTxt."""

import argparse
import contextlib
import copy
import difflib
import io
import json
import os
import subprocess
import tempfile
from pathlib import Path

from .inspect_project import digest, inputs, scan
from .planner import propose, rules, validate


def encoded(data):
    return (json.dumps(data, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
    os.replace(f.name, path)


def cases(path):
    if not path:
        return []
    original = json.loads(path.read_text())
    if not isinstance(original, list) or not original:
        raise ValueError("Expected nonempty transcript")
    steps = []
    last = None
    for i, step in enumerate(original, 1):
        if (
            not isinstance(step, dict)
            or not isinstance(step.get("request"), dict)
            or step.get("status", 200) != 200
        ):
            raise ValueError(f"Use livetxt test for negative HTTP cases at turn {i}")
        req = dict(step["request"])
        identity = req.pop("id", str(i))
        if "input" not in req or set(req) - {"input", "metadata", "model_frames"}:
            raise ValueError(
                "Relay supports a single text conversation with scripted frames"
            )
        expect = step.get("expect", {})
        if not isinstance(expect, dict):
            raise ValueError("Expected an object in expect")
        if expect.get("duplicate"):
            if not steps or last != (identity, req):
                raise ValueError("Expected exact duplicate of preceding turn")
            steps[-1]["retry_expect"] = expect
            continue
        if identity in {s["id"] for s in steps}:
            raise ValueError("Unexpected duplicate ID")
        last = (identity, req)
        steps.append({"id": identity, "request": req, "expect": expect})
    return steps


def expand(steps, plan):
    scenarios = {"baseline": steps}
    if plan is not None:
        validate(plan, len(steps))
        extra = []
        for n in plan["steps"]:
            row = copy.deepcopy(steps[n - 1]["request"])
            for frame in row.get("model_frames", []):
                if isinstance(frame, dict):
                    for call in frame.get("calls", [frame]):
                        for k, v in call.get("args", {}).items():
                            if type(v) is int and v > 0:
                                call["args"][k] = v * plan["scale"]
            extra.append({"request": row})
        if extra == [{"request": s["request"]} for s in steps]:
            raise ValueError("Proposal repeats baseline")
        scenarios["proposal"] = extra
    return scenarios


def execute(args):
    from ..cli import build

    entry = args.worker.resolve()
    review = entry.with_suffix(".relay.json")
    lock = entry.with_suffix(".relay.lock")
    out = entry.parent / ".livetxt" / ("relay-" + entry.stem)
    if args.action != "diff":
        (out / "evidence.json").unlink(missing_ok=True)
    baseline = args.cases or entry.with_name("turns.json")
    if args.cases is None and not baseline.exists():
        baseline = None
    steps = cases(baseline)
    facts = scan(entry)
    plan = None
    if args.agent:
        if not steps:
            raise ValueError("Provide --cases for scenario planning")
        rows = [s["request"] for s in steps]
        if args.agent == "codex":
            print(
                "Sharing names and scripted tool shapes with your Codex provider",
                flush=True,
            )
            plan = propose(inputs(facts, rows))
        else:
            plan = rules(rows)
    elif review.exists() and args.action != "analyze":
        plan = json.loads(review.read_text())["proposal"]
    scenarios = expand(steps, plan)
    manifest = encoded(
        dict(
            format=1,
            entry=entry.name,
            application=facts,
            proposal=plan,
            cases_sha256=digest(encoded(steps)),
            turns={k: len(v) for k, v in scenarios.items()},
        )
    )
    if args.action == "analyze":
        write(review, manifest)
        print("Review", review)
        return
    if args.action == "diff":
        diff = "".join(
            difflib.unified_diff(
                review.read_text().splitlines(True),
                manifest.decode().splitlines(True),
                "reviewed",
                "current",
            )
        )
        print(diff or "Manifest matches inputs.")
        if diff:
            raise SystemExit(1)
        return
    if not review.exists() or manifest != review.read_bytes():
        raise ValueError(
            "Missing or stale manifest. Run livetxt relay analyze and review changes."
        )
    ignore = out.parent / ".gitignore"
    if not ignore.exists():
        write(ignore, b"*\n")
    with tempfile.TemporaryDirectory() as tmp:
        # Use the current LiveTxt builder. Never ship the lab's runtime fork.
        with contextlib.chdir(tmp), contextlib.redirect_stdout(io.StringIO()):
            bundle = build(entry, "relay", dev=True, simulate=True, target="python")
            release = build(entry, "relay", target="python")
        binary = (release / "main.py").read_bytes()
        contract = encoded(
            dict(
                manifest=digest(manifest),
                portable_python=digest(binary),
                simulated_python=digest((bundle / "main.py").read_bytes()),
                verifier=digest(
                    encoded(
                        {
                            f.name: digest(f.read_bytes())
                            for f in Path(__file__).parent.glob("*.py")
                        }
                    )
                ),
            )
        )
        if args.action == "compile":
            write(lock, contract)
            write(out / "main.py", binary)
            print("Portable Python release", out / "main.py", "review", lock)
            return
        if not lock.exists() or contract != lock.read_bytes():
            raise ValueError(
                "Lock mismatch. Run livetxt relay compile and review the change."
            )
        if not steps:
            raise ValueError("Verification requires --cases or a sibling turns.json")
        if facts["replay_risks"]:
            raise ValueError("Unsafe replay: " + str(facts["replay_risks"]))
        if not args.sdk and not all(s["expect"] for s in steps):
            raise ValueError("Supply baseline expectations or opt into --sdk")
        if args.sdk:
            from importlib.metadata import PackageNotFoundError, version

            try:
                sdk_version = version("livekit-agents")
            except PackageNotFoundError:
                raise ValueError(
                    "Optional --sdk comparison requires livetxt[sdk]"
                ) from None
        from .verify import verify

        trace = verify(entry, bundle, scenarios, sdk=args.sdk)
        if (
            scan(entry) != facts
            or cases(baseline) != steps
            or lock.read_bytes() != contract
            or review.read_bytes() != manifest
        ):
            raise ValueError("Inputs changed during verification")
        write(out / "main.py", binary)
        write(
            out / "evidence.json",
            encoded(
                dict(
                    lock=digest(contract),
                    sdk=sdk_version if args.sdk else None,
                    trace=trace,
                )
            ),
        )
        print("Evidence", out / "evidence.json")


def main(argv):
    parser = argparse.ArgumentParser(prog="livetxt relay", description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    parser.set_defaults(agent=None, sdk=False)
    simulate = commands.add_parser(
        "simulate", help="Reconstruct trusted offline SDK tasks in fresh interpreters"
    )
    simulate.add_argument("worker", type=Path)
    simulate.add_argument("--cases", required=True, type=Path)
    simulate.add_argument("--fixture", type=Path)
    simulate.add_argument(
        "--checkpoint",
        action="store_true",
        help="Save completed SDK turns and replay only the pending segment",
    )
    simulate.add_argument(
        "--codec", type=Path, help="Trusted userdata module for checkpoints"
    )
    simulate.add_argument(
        "--replay-safe",
        required=True,
        action="store_true",
        help="Confirm that replaying every earlier tool is safe",
    )
    for action in ("analyze", "diff", "compile", "verify"):
        cmd = commands.add_parser(action)
        cmd.add_argument("worker", type=Path)
        cmd.add_argument("--cases", type=Path)
        if action == "analyze":
            cmd.add_argument(
                "--agent",
                choices=("rules", "codex"),
                help="Optional scenario proposal. Codex shares symbol names and tool shapes with its model provider.",
            )
        if action == "verify":
            cmd.add_argument(
                "--sdk",
                action="store_true",
                help="Additionally run the original project with the roomless SDK twice",
            )
    try:
        args = parser.parse_args(argv)
        if args.action == "simulate":
            from .tasks import transcript

            return transcript(
                args.worker,
                cases(args.cases),
                args.fixture,
                checkpoint=args.checkpoint,
                codec=args.codec,
            )
        execute(args)
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        SyntaxError,
        OSError,
        subprocess.SubprocessError,
    ) as exc:
        parser.error(str(exc))
