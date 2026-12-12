"""Local stateless compatibility gate. No live providers or remote deployments."""

import argparse
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
CLI = Path(sys.executable).parent / "livetxt"


def run(*args):
    subprocess.run(args, cwd=ROOT, check=True)


def test_cases(agent, cases, target, engine):
    run(CLI, "test", agent, "--cases", cases, "--target", target, "--engine", engine)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--containers",
        action="store_true",
        help="Also build local Docker images, test both HTTP routes and dry-run Wrangler",
    )
    args = parser.parse_args()
    os.environ["WRANGLER_SEND_METRICS"] = "false"
    approval = "examples/approval/worker.py"
    sdk_cases = "examples/approval/sdk.json"
    run(sys.executable, "tests/verify.py")
    run(sys.executable, "tests/workerd_conformance.py")
    run(sys.executable, "tests/concurrent_tasks.py")
    run(sys.executable, "tests/edge.py")
    for target, engine in [
        ("python", "portable"),
        ("python", "sdk"),
        ("workers", "portable"),
    ]:
        test_cases(
            approval,
            sdk_cases if engine == "sdk" else "examples/approval/turns.json",
            target,
            engine,
        )
        test_cases(
            "examples/basic_agent.py", "examples/basic-turns.json", target, engine
        )
        test_cases(
            "examples/upstream/starter/agent.py",
            "examples/starter-turns.json",
            target,
            engine,
        )
        run(sys.executable, "tests/replay.py", target, engine)
    test_cases("examples/shop/worker.py", "examples/shop/turns.json", "python", "sdk")
    test_cases(
        "examples/upstream/data_capture_sim/agent.py",
        "examples/capture-turns.json",
        "python",
        "sdk",
    )
    if args.containers:
        run(sys.executable, "tests/lambda_image.py")
        for target in ["docker", "cloudflare"]:
            test_cases(approval, sdk_cases, target, "sdk")
        run(
            CLI,
            "deploy",
            approval,
            "--target",
            "cloudflare",
            "--engine",
            "sdk",
            "--name",
            "livetxt-approval",
            "--dry-run",
        )
