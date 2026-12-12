"""Score unchanged upstream applications against roomless LiveKit SDK transcripts."""

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx
from corpus import scan
from mcp_oracle import endpoint

from livetxt.testing import match, serve

ROOT = Path(__file__).resolve().parents[1]
CLI = Path(sys.executable).parent / "livetxt"


def cases(name):
    return json.loads((ROOT / "examples" / (name + "-turns.json")).read_text())


def greeting(agent):
    return [
        {
            "request": {"input": text, "model_frames": frames},
            "expect": {"messages": frames, "state": {"agent": agent}},
        }
        for text, frames in [
            ("hello", ["Hello", "How can I help?"]),
            ("thanks", ["Welcome"]),
        ]
    ]


def transfer(agent):
    return [
        [
            {
                "request": {
                    "input": "Yes, get a human",
                    "model_frames": [
                        "Hello",
                        {"name": "transfer_to_human", "args": {}},
                        "Follow-up requested.",
                    ],
                },
                "expect": {
                    "messages": [
                        "Hello",
                        "Please hold while I connect you to a human agent.",
                        "Follow-up requested.",
                    ],
                    "state": {"agent": agent},
                },
            },
            {
                "request": {"input": "Thanks", "model_frames": ["Welcome"]},
                "expect": {"messages": ["Welcome"], "state": {"agent": agent}},
            },
        ]
    ]


SCENARIOS = {
    "voice_agents/mcp/mcp-agent.py": [
        [
            {
                "request": {
                    "input": "Airport for Paris?",
                    "model_frames": [
                        "Hello",
                        {"name": "airport", "args": {"city": "Paris"}},
                        "CDG",
                    ],
                },
                "expect": {"messages": ["Hello", "CDG"], "state": {"agent": "MyAgent"}},
            },
            {
                "request": {"input": "Thanks", "model_frames": ["Welcome"]},
                "expect": {"messages": ["Welcome"], "state": {"agent": "MyAgent"}},
            },
        ]
    ],
    "healthcare/agent.py": [cases("group")],
    "warm-transfer/warm_transfer.py": transfer("SIPSupportAgent"),
    "warm-transfer/twilio_connector_warm_transfer.py": transfer("TwilioSupportAgent"),
    "voice_agents/basic_agent.py": [cases("basic")[:2]],
    "data_capture_sim/agent.py": [cases("capture"), cases("email")],
    "expressive_agent/agent.py": [greeting("Friend")],
    "inference/agent.py": [greeting("InferenceAgent")],
    "homepage/agent.py": [greeting("Assistant")],
}


def exercise(entry, scenarios, target, engine):
    if entry.parent.name == "mcp":
        with endpoint() as (url, calls, expected):
            trace = run_turns(
                entry, scenarios, target, engine, {"LIVETXT_MCP_URL": url}
            )
            assert calls == ["Paris", "Paris"], calls
            assert trace[0][3][0][2] == expected, (trace, expected)
            return trace
    return run_turns(entry, scenarios, target, engine, {})


def run_turns(entry, scenarios, target, engine, bindings, *, text_model=None):
    with tempfile.TemporaryDirectory() as run:
        folder = Path(run)
        (folder / "node_modules").symlink_to(ROOT / "node_modules")
        cmd = [CLI, "dev", entry, "--simulate", "--target", target, "--engine", engine]
        if text_model:
            cmd += ["--text-model", text_model]
        if entry.parent.name == "warm-transfer":
            bindings = dict(
                LIVETXT_WARM_TRANSFER="request",
                LIVEKIT_SIP_OUTBOUND_TRUNK="synthetic",
                LIVEKIT_SUPERVISOR_PHONE_NUMBER="+12025550125",
                LIVEKIT_SIP_NUMBER="+12025550126",
                TWILIO_FROM_NUMBER="+12025550126",
                TWILIO_ACCOUNT_SID="synthetic",
                TWILIO_AUTH_TOKEN="synthetic",
            )
        if bindings:
            cmd += ["--name", "integration-demo"]
            root = folder / ".livetxt" / "integration-demo-dev"
            root.mkdir(parents=True)
            (root / ".dev.vars").write_text(
                "".join(f'{k}="{v}"\n' for k, v in bindings.items())
            )
        trace = []
        with (
            patch.dict(os.environ, bindings),
            serve(cmd, folder) as url,
            httpx.Client(base_url=url, trust_env=False, timeout=100) as client,
        ):
            for n, scenario in enumerate(scenarios):
                state = None
                for i, step in enumerate(scenario):
                    request = dict(
                        step["request"],
                        conversation=f"case-{n}",
                        id=str(i + 1),
                        state=state,
                    )
                    response = client.post("/v1/run", json=request)
                    data = response.json()
                    if response.status_code != 200:
                        raise ValueError(
                            (
                                response.status_code,
                                data.get("error"),
                                data.get("detail"),
                            )
                        )
                    state = data["state"]
                    expected = step["expect"]
                    match(data, expected, f"scenario {n} turn {i + 1}")
                    tools = [
                        (e["name"], e["args"], e["output"], e["is_error"])
                        for e in data["events"]
                        if e["type"] == "tool"
                    ]
                    handoffs = [
                        e for e in data["events"] if e["type"] == "handoff_requested"
                    ]
                    if "LIVETXT_WARM_TRANSFER" in bindings and i == 0:
                        assert (
                            len(handoffs) == 1
                            and handoffs[0]["connected"] is False
                            and handoffs[0]["id"]
                        ), data["events"]
                        assert (
                            len(tools) == 1
                            and tools[0][-1]
                            and "No phone connection" in tools[0][2]
                        )
                    elif handoffs or any(e[-1] for e in tools):
                        raise ValueError(f"tool failed: {tools}")
                    retry = client.post(
                        "/v1/run", json=dict(request, state=state)
                    ).json()
                    assert (
                        retry["duplicate"]
                        and not retry["messages"]
                        and not retry["events"]
                        and retry["state"] == state
                    )
                    trace.append(
                        [data["messages"], state["agent"], state["userdata"], tools]
                    )
        return trace


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("--only", nargs="+")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    os.environ["WRANGLER_SEND_METRICS"] = "false"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        report = scan(args.archive.read_bytes(), root)

        def hashes():
            return {
                p: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in root.rglob("*")
                if p.is_file()
            }

        before = hashes()
        passed = 0
        for name, row in report["results"].items():
            if row["requires"]:
                assert all(
                    "Live media required" in errors[0]
                    for errors in (row["errors"], row["sdk_errors"])
                )
                continue
            row["e2e"] = "unverified"
            if name not in SCENARIOS or (args.only and name not in args.only):
                continue
            try:
                entry = root / name
                scenarios = SCENARIOS[name]
                sdk = exercise(entry, scenarios, "python", "sdk")
                worker = exercise(entry, scenarios, "workers", "portable")
                if sdk != worker:
                    raise ValueError(f"trace mismatch {sdk!r} != {worker!r}")
                assert before == hashes(), "source changed"
                passed += 1
                row.update(
                    e2e="matched",
                    turns=len(sdk),
                    trace_sha256=hashlib.sha256(
                        json.dumps(sdk, sort_keys=True).encode()
                    ).hexdigest(),
                )
                print(name, "matched", len(sdk), "turns", flush=True)
            except Exception as exc:
                row["e2e"] = "failed"
                print(name, "failed", str(exc)[:420], flush=True)
        print(
            "Matched",
            passed,
            "of",
            report["counts"]["text_meaningful"],
            "text entrypoints",
        )
        if args.output and not args.only:
            report["counts"]["e2e"] = passed
            report["scope"] = (
                "Unmodified text entrypoints matched on local workerd and roomless SDK with scripted inference. Compile counts are diagnostic only."
            )
            args.output.write_text(json.dumps(report, indent=2) + "\n")
        if passed != len(args.only or SCENARIOS):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
