"""Unmodified upstream retrieval agents with real indexes and offline inference."""

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx
from agent_harness import MockOpenAI
from corpus import scan
from text_score import CLI

from livetxt.testing import serve

GREETING = "Hey, how can I help you today?"
MARKER = "Cloud Architecture"
QUESTIONS = ["What is LiveKit Cloud?", "What is the SFU?"]


def response(body, index):
    return {
        "choices": [{"message": {"role": "assistant", "content": "Context received"}}]
    }


def exercise(entry, index, work):
    name = entry.stem
    folder = entry.parent / (
        "retrieval-engine-storage"
        if name == "retrieval"
        else name.replace("_", "-") + "-storage"
    )
    index.storage_context.persist(persist_dir=str(folder))
    flags = [
        part for f in sorted(folder.glob("*.json")) for part in ("--asset", str(f))
    ]
    assert flags
    plan = subprocess.run(
        [CLI, "deploy", entry, "--plan", *flags],
        cwd=work,
        text=True,
        capture_output=True,
        check=False,
    )
    assert plan.returncode == 0 and "cloudflare / sdk" in plan.stdout, plan.stderr
    cmd = [CLI, "dev", entry, "--target", "python", "--engine", "sdk", *flags]
    if name != "retrieval":
        cmd.append("--simulate")
    trace = []
    with (
        MockOpenAI(response) as model,
        patch.dict(
            os.environ,
            LIVETXT_MODEL="local",
            LIVETXT_BASE_URL=f"http://127.0.0.1:{model.port}/v1",
            LIVETXT_PROVIDER_KEY="local-only",
        ),
        serve(cmd, work) as url,
    ):
        # Even the original index files are unavailable to subsequent SDK children.
        folder.rename(folder.with_suffix(".offline"))
        state = None
        for i, q in enumerate(QUESTIONS):
            body = {"conversation": "reader", "id": str(i), "input": q}
            if name == "query_engine":
                body["model_frames"] = [
                    {"name": "query_info", "args": {"query": q}},
                    "Answer",
                ]
            if name == "chat_engine":
                body["model_frames"] = []
            if state:
                body["state"] = state
            r = httpx.post(url + "/v1/run", json=body, timeout=100)
            assert r.status_code == 200, r.text[:340]
            data = r.json()
            state = data["state"]
            messages = data["messages"]
            assert messages.count(GREETING) == int(i == 0)
            if name == "retrieval":
                assert len(model.received) == i + 1
                context = json.dumps(model.received[-1][2]["messages"])
                assert messages[-1] == "Context received"
            elif name == "query_engine":
                (tool,) = [e for e in data["events"] if e["type"] == "tool"]
                assert tool["name"] == "query_info" and not tool["is_error"]
                context = tool["output"]
                assert messages[-1] == "Answer"
            else:
                context = messages[-1]
            assert MARKER in context and q in context, (name, context[:180])
            trace.append([q, messages, MARKER])
            duplicate = httpx.post(
                url + "/v1/run", json={**body, "state": state}, timeout=100
            ).json()
            assert (
                duplicate["duplicate"]
                and not duplicate["events"]
                and duplicate["state"] == state
            )
        assert len(model.received) == (2 if name == "retrieval" else 0)
    return trace


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("--record", type=Path)
    args = parser.parse_args()
    with (
        tempfile.TemporaryDirectory() as directory,
        patch.dict(os.environ, IS_TESTING="1", OPENBLAS_NUM_THREADS="1"),
    ):
        from llama_index.core import Document, VectorStoreIndex

        work = Path(directory)
        root = work / "upstream"
        report = scan(args.archive.read_bytes(), root)
        path = root / "voice_agents/llamaindex-rag"
        (path / "requirements.txt").write_text("llama-index-core==0.12.52.post1\n")
        text = (path / "data/raw_data.txt").read_text()
        assert MARKER in text
        index = VectorStoreIndex.from_documents([Document(text=text)])
        scored = json.loads(args.record.read_text()) if args.record else report
        assert scored["revision"] == report["revision"]
        for stem in ("retrieval", "query_engine", "chat_engine"):
            entry = path / (stem + ".py")
            before = entry.read_bytes()
            name = entry.relative_to(root).as_posix()
            row = scored["results"][name]
            assert all(row[k] == v for k, v in report["results"][name].items())
            trace = exercise(entry, index, work)
            assert entry.read_bytes() == before
            row.update(
                e2e="sdk-only",
                turns=len(trace),
                trace_sha256=hashlib.sha256(
                    json.dumps(trace, sort_keys=True).encode()
                ).hexdigest(),
            )
            print(
                name, "passed with bundled data and duplicate suppression", flush=True
            )
        if args.record:
            counts = scored["counts"]
            counts["sdk_only"] = sum(
                row.get("e2e") == "sdk-only" for row in scored["results"].values()
            )
            counts["any_engine"] = counts["e2e"] + counts["sdk_only"]
            args.record.write_text(json.dumps(scored, indent=2) + "\n")


if __name__ == "__main__":
    main()
