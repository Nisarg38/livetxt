"""Check routing on upstream sources and run the selected SDK fallback locally."""

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from corpus import scan
from text_score import CLI, cases, exercise, run_turns

parser = argparse.ArgumentParser()
parser.add_argument("archive", type=Path)
parser.add_argument(
    "--record",
    type=Path,
    help="Add SDK-only execution to a completed text_score report",
)
args = parser.parse_args()
with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    report = scan(args.archive.read_bytes(), root)

    def plan(name):
        return subprocess.run(
            [CLI, "deploy", root / name, "--plan"],
            cwd=root,
            capture_output=True,
            text=True,
        )

    primary = plan("voice_agents/basic_agent.py")
    assert primary.returncode == 0 and "workers / portable" in primary.stdout
    fallback = "voice_agents/otel_trace.py"
    sdk = plan(fallback)
    assert "Realtime model" in sdk.stderr
    assert (
        sdk.returncode == 0
        and "cloudflare / sdk" in sdk.stdout
        and "opentelemetry" in sdk.stdout
    )
    for name, info in report["results"].items():
        if info["requires"]:
            refusal = plan(name)
            assert refusal.returncode and "Live media required" in refusal.stderr, name
    # The source is unchanged. Only the dependency manifest varies.
    retrieval = "voice_agents/llamaindex-rag/retrieval.py"
    pins = (root / retrieval).with_name("requirements.txt")
    assert not pins.exists()
    missing = plan(retrieval)
    assert missing.returncode and "--requirements" in missing.stderr
    pins.write_text("llama-index==0.12.0\n")
    packaged = plan(retrieval)
    assert (
        packaged.returncode == 0 and "using pinned requirements.txt" in packaged.stdout
    )
    pins.write_text(
        "--extra-index-url https://example.invalid/simple\nllama-index==0.12.0\n"
    )
    unsafe = plan(retrieval)
    assert unsafe.returncode and "exact package" in unsafe.stderr
    pins.unlink()
    assert not (root / ".livetxt").exists()
    entry = root / fallback
    before = hashlib.sha256(entry.read_bytes()).digest()
    # Keep the optional exporter on loopback. This is a test of conversation
    # behavior in a fresh SDK subprocess, not telemetry delivery.
    with patch.dict(
        os.environ,
        OTEL_EXPORTER_OTLP_TRACES_ENDPOINT="http://127.0.0.1:1/v1/traces",
        OTEL_EXPORTER_OTLP_TRACES_TIMEOUT="1",
    ):
        trace = exercise(entry, [cases("otel")], "python", "sdk")
        handoff = run_turns(
            entry,
            [
                [
                    dict(
                        request=dict(
                            input="Transfer me",
                            model_frames=[
                                "Hello",
                                dict(name="transfer_to_alloy", args={}),
                                "Alloy",
                            ],
                        ),
                        expect=dict(
                            messages=["Hello", "Alloy"], state=dict(agent="Alloy")
                        ),
                    ),
                    dict(
                        request=dict(
                            input="Weather in Paris?",
                            model_frames=[
                                dict(
                                    name="lookup_weather", args=dict(location="Paris")
                                ),
                                "Sunny",
                            ],
                        ),
                        expect=dict(messages=["Sunny"], state=dict(agent="Alloy")),
                    ),
                    dict(
                        request=dict(
                            input="Back to Kelly",
                            model_frames=[
                                dict(name="transfer_to_kelly", args={}),
                                "Back",
                            ],
                        ),
                        expect=dict(messages=["Back"], state=dict(agent="Kelly")),
                    ),
                ]
            ],
            "python",
            "sdk",
            {},
            text_model="openai/gpt-4o-mini",
        )
        assert "70 degrees" in handoff[1][3][0][2]
        assert [row[3][0][0] for row in handoff] == [
            "transfer_to_alloy",
            "lookup_weather",
            "transfer_to_kelly",
        ]
    assert [t[0] for t in trace[0][3]] == ["lookup_weather"]
    assert hashlib.sha256(entry.read_bytes()).digest() == before
    print(
        "Direct Worker and SDK container selected, media refused, SDK weather tool and retry passed"
    )

    if args.record:
        scored = json.loads(args.record.read_text())
        assert report["revision"] == scored["revision"] and "e2e" in scored["counts"]
        for name, row in report["results"].items():
            assert all(scored["results"][name][k] == v for k, v in row.items()), name
        row = scored["results"][fallback]
        assert row["e2e"] in ("unverified", "sdk-only")
        row.update(
            e2e="sdk-only",
            turns=len(trace),
            trace_sha256=hashlib.sha256(
                json.dumps(trace, sort_keys=True).encode()
            ).hexdigest(),
        )
        counts = scored["counts"]
        counts["sdk_only"] = sum(
            row.get("e2e") == "sdk-only" for row in scored["results"].values()
        )
        counts["any_engine"] = counts["e2e"] + counts["sdk_only"]
        scored["scope"] = (
            "Scripted HTTP conversations on unchanged upstream sources. e2e counts matching local workerd and roomless SDK traces. sdk_only counts additional roomless CPython runs. No remote deployment."
        )
        args.record.write_text(json.dumps(scored, indent=2) + "\n")
