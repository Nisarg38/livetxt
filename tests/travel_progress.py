"""Run both upstream travel programs unmodified. The example server needs MCP 1.x."""

import argparse
import os
from pathlib import Path
import subprocess
import tempfile
from unittest.mock import patch

import httpx
from corpus import scan
from livetxt.testing import serve
from text_score import CLI


def exercise(url):
    state = None
    for i, (name, params) in enumerate(
        [
            (
                "book_flight",
                dict(origin="Paris", destination="Rome", date="2030-06-10"),
            ),
            ("get_weather", dict(location="Rome")),
        ]
    ):
        body = dict(
            conversation="travel",
            id=str(i),
            input="Flight to Rome" if not i else "Weather?",
            model_frames=(["Welcome"] if not i else [])
            + [dict(name=name, args=params), "Done"],
        )
        if state:
            body["state"] = state
        response = httpx.post(url + "/v1/run", json=body, timeout=105, trust_env=False)
        assert response.status_code == 200, response.text[:450]
        data = response.json()
        state = data["state"]
        (tool,) = [e for e in data["events"] if e["type"] == "tool"]
        assert tool["name"] == name and not tool["is_error"], tool
        updates = [e for e in data["events"] if e["type"] == "mcp_progress"]
        if not i:
            assert [e["progress"] for e in updates] == [0, 0.5], updates
            assert (
                "Searching flights" in updates[0]["message"]
                and "Best price" in updates[1]["message"]
            )
            assert (
                "Confirmation: FL-" in tool["output"]
                and "Paris to Rome" in tool["output"]
            )
        else:
            assert not updates and "weather in Rome" in tool["output"]
        duplicate = httpx.post(
            url + "/v1/run", json={**body, "state": state}, timeout=100, trust_env=False
        ).json()
        assert (
            duplicate["duplicate"]
            and not duplicate["events"]
            and duplicate["state"] == state
        )
        print(name, len(updates), "progress events and duplicate passed", flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("archive", type=Path)
    p.add_argument("mcp1_python", type=Path)
    args = p.parse_args()
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        scan(args.archive.read_bytes(), root)
        app = root / "voice_agents/mcp"
        before = {f: f.read_bytes() for f in app.glob("*.py")}
        # This is the fixed loopback address in the upstream agent.
        with (
            (root / "server.log").open("w") as log,
            subprocess.Popen(
                [args.mcp1_python.absolute(), app / "server.py"],
                cwd=root,
                stderr=subprocess.PIPE,
                stdout=log,
                text=True,
                env={"PATH": os.environ["PATH"], "FASTMCP_HOST": "127.0.0.1"},
            ) as server,
        ):
            try:
                for line in server.stderr:
                    log.write(line)
                    if "Uvicorn running on http://127.0.0.1:8000" in line:
                        break
                else:
                    raise RuntimeError("MCP 1.x demo failed to bind localhost:8000")
                with (
                    patch.dict(
                        os.environ, LIVETXT_MCP_PROGRESS="events", LIVETXT_MCP_URL=""
                    ),
                    serve(
                        [
                            CLI,
                            "dev",
                            app / "mcp-agent.py",
                            "--target",
                            "python",
                            "--engine",
                            "sdk",
                            "--simulate",
                        ],
                        root,
                    ) as url,
                ):
                    exercise(url)
                assert all(
                    path.read_bytes() == original for path, original in before.items()
                )
            finally:
                server.terminate()
                server.wait(timeout=10)


if __name__ == "__main__":
    main()
