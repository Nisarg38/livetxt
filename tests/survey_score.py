"""Run the upstream survey through all five tasks and deliver one caller-owned CSV."""

import argparse
import csv
import hashlib
import io
import json
import subprocess
import tempfile
from pathlib import Path

import httpx
from corpus import scan
from text_score import CLI

from livetxt.testing import serve


def tool(fn, **args):
    return {"name": fn, "args": args}


STEPS = [
    ["Hello", "Welcome", "Name?"],
    [
        "Ada, software engineer",
        tool("record_intro", name="Ada", intro_notes="Software engineer"),
        "Email?",
    ],
    [
        "ada@example.org",
        tool("update_email_address", email="ada@example.org"),
        "Commute?",
    ],
    [
        "I take a bus",
        tool("record_commute_flexibility", can_commute=True, commute_method="bus"),
        "Experience?",
    ],
    [
        "Six years",
        tool(
            "record_experience",
            years_of_experience=6,
            experience_description="Development",
        ),
        "Strengths?",
    ],
    ["Focus", tool("record_strengths", strengths_summary="Focus"), "Weaknesses?"],
    ["Time", tool("record_weaknesses", weaknesses_summary="Time"), "Work style?"],
    [
        "Team",
        tool("record_work_style", work_style="team_player"),
        "Summary",
        "Evaluation",
        "Done",
    ],
]


def exercise(root, entry):
    flags = ["--append-event", "results.csv"]
    entry.with_name("requirements.txt").write_text("aiocsv==1.4.0\n")
    refused = subprocess.run(
        [CLI, "deploy", entry, "--plan"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert refused.returncode and "aiofiles.open" in refused.stderr
    routed = subprocess.run(
        [CLI, "deploy", entry, "--plan", *flags],
        cwd=root,
        capture_output=True,
        check=False,
        text=True,
    )
    assert not routed.returncode and "cloudflare / sdk" in routed.stdout, routed.stderr
    cmd = [
        CLI,
        "dev",
        entry,
        "--target",
        "python",
        "--engine",
        "sdk",
        "--simulate",
        *flags,
    ]
    trace = []
    outputs = []
    with serve(cmd, root) as url:
        state = None
        for i, (text, *frames) in enumerate(STEPS):
            body = {
                "id": str(i),
                "conversation": "interview",
                "input": text,
                "model_frames": frames,
            }
            if state:
                body["state"] = state
            r = httpx.post(url + "/v1/run", json=body, timeout=100)
            assert r.status_code == 200, r.text[:340]
            data = r.json()
            state = data["state"]
            tools = [e for e in data["events"] if e["type"] == "tool"]
            assert [e["name"] for e in tools] == [
                f["name"] for f in frames if isinstance(f, dict)
            ]
            assert not any(e["is_error"] for e in tools)
            assert data["messages"] == (["Welcome", "Name?"] if not i else [frames[-1]])
            outputs.extend(e for e in data["events"] if e["type"] == "file_append")
            trace.append([state["agent"], data["messages"], [e["name"] for e in tools]])
            duplicate = httpx.post(
                url + "/v1/run", json={**body, "state": state}, timeout=100
            ).json()
            assert (
                duplicate["duplicate"]
                and not duplicate["events"]
                and state == duplicate["state"]
            )
        assert state["agent"] == "SurveyAgent" and not state["waiting"]
        (event,) = outputs
        assert event["filename"] == "results.csv" and event["id"]
        (row,) = csv.DictReader(io.StringIO(event["text"]))
        assert (
            row["name"] == "Ada"
            and "Summary" in row["summary"]
            and row["evaluation"] == "Evaluation"
        ), row
        for field, text in [
            ("get_email_task", "ada@example.org"),
            ("commute_task", "bus"),
            ("experience_task", "Development"),
            ("behavorial_task", "team_player"),
        ]:
            assert text in row[field], row[field]
        assert not (root / "results.csv").exists()
        # Replay after the append is part of the test. It must emit no second fragment.
        closed = httpx.post(
            url + "/v1/run",
            json={
                "conversation": "interview",
                "id": "end",
                "input": "",
                "end": True,
                "state": state,
                "model_frames": [],
            },
            timeout=100,
        ).json()
        assert closed.get("state", {}).get("closed") and not any(
            e["type"] == "file_append" for e in closed["events"]
        ), str(closed)[:300]
    return trace


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("--record", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        report = scan(args.archive.read_bytes(), root)
        name = "survey/agent.py"
        entry = root / name
        original = entry.read_bytes()
        trace = exercise(root, entry)
        assert entry.read_bytes() == original
        if args.record:
            scored = json.loads(args.record.read_text())
            assert report["revision"] == scored["revision"]
            row = scored["results"][name]
            assert all(row[k] == v for k, v in report["results"][name].items())
            row.update(
                e2e="sdk-only",
                policy="--append-event results.csv",
                turns=len(trace),
                trace_sha256=hashlib.sha256(
                    json.dumps(trace, sort_keys=True).encode()
                ).hexdigest(),
            )
            counts = scored["counts"]
            counts["sdk_only"] = sum(
                item.get("e2e") == "sdk-only" for item in scored["results"].values()
            )
            counts["any_engine"] = counts["e2e"] + counts["sdk_only"]
            args.record.write_text(json.dumps(scored, indent=2) + "\n")
        print(
            "Survey passed, five tasks and one CSV fragment across eight user turns, duplicate retries and close."
        )


if __name__ == "__main__":
    main()
