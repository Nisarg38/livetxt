"""Exercise a release build against a real local model, without frame overrides."""

from pathlib import Path
import argparse
import os
import secrets
import sqlite3
import sys
import tempfile
import json
import uuid
import httpx
from livetxt.testing import serve

ROOT = Path(__file__).resolve().parents[1]
CLI = Path(sys.executable).parent / "livetxt"


def exercise(target, engine, port, model):
    import subprocess

    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        (tmp / "node_modules").symlink_to(ROOT / "node_modules")
        worker = ROOT / "examples/shop/worker.py"
        subprocess.run(
            [
                CLI,
                "build",
                worker,
                "--target",
                target,
                "--name",
                "real-shop",
                "--engine",
                engine,
            ],
            cwd=tmp,
            check=True,
        )
        root = (
            tmp
            / ".livetxt"
            / (
                "real-shop-release"
                if target == "workers"
                else "real-shop-python-sdk-release"
                if engine == "sdk"
                else "real-shop-python-release"
            )
        )
        config = dict(
            LIVETXT_KEY=secrets.token_hex(32),
            LIVETXT_TOKEN=secrets.token_hex(32),
            LIVETXT_BASE_URL=f"http://127.0.0.1:{port}/v1",
            LIVETXT_MODEL=model,
        )
        env = os.environ.copy()
        try:
            if target == "workers":
                (root / ".dev.vars").write_text(
                    "".join(f"{k}={json.dumps(v)}\n" for k, v in config.items())
                )
                cmd = [
                    ROOT / "node_modules/.bin/wrangler",
                    "dev",
                    "--local",
                    "--ip",
                    "127.0.0.1",
                    "--show-interactive-dev-session=false",
                ]
            else:
                os.environ.update(config)
                cmd = [
                    sys.executable,
                    "-c",
                    "import main,sys;sys.argv.pop(1);main.serve()",
                ]
            with serve(cmd, root) as url:
                worker_port = url.split(":")[-1]
                os.environ["LIVETXT_TOKEN"] = config["LIVETXT_TOKEN"]
                caller = [
                    sys.executable,
                    ROOT / "src/livetxt/playground.py",
                    "--worker-port",
                    worker_port,
                ]
                with serve(caller, tmp) as client_url:
                    conversation(client_url, tmp / ".livetxt/playground.sqlite")
        finally:
            os.environ.clear()
            os.environ.update(env)


def conversation(url, db):
    thread = str(uuid.uuid4())
    with httpx.Client(
        base_url=url, headers={"X-LiveTxt": "playground"}, timeout=105, trust_env=False
    ) as client:
        for index, (message, tool, agent, qty) in enumerate(
            [
                ("Start a new order", "order", "Ordering", 0),
                ("Add 3 units to my cart", "add", "Ordering", 3),
                ("Return to the previous agent", "back", "Router", 3),
            ],
            1,
        ):
            req = dict(thread=thread, id=str(uuid.uuid4()), route="sms", input=message)
            res = client.post("/turn", json=req)
            assert res.status_code == 200, res.text[:150]
            result = res.json()
            print(result, flush=True)
            assert (
                result["agent"] == agent
                and result["tools"] == [tool]
                and result["version"] == index
            )
            assert "state" not in result
            assert client.post("/turn", json=req).json() == dict(result, duplicate=True)
            with sqlite3.connect(db) as conn:
                state = json.loads(
                    conn.execute(
                        "SELECT state FROM turns WHERE thread=? AND id=?",
                        (thread, req["id"]),
                    ).fetchone()[0]
                )
                assert state["userdata"]["cart"]["quantity"] == qty
                assert state["userdata"]["name"] == "+12025550101"
        assert client.post("/turn", json=dict(req, input="changed")).status_code == 400


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="qwen3")
    parser.add_argument("--port", type=int, default=18921)
    parser.add_argument("--sdk", action="store_true")
    args = parser.parse_args()
    exercise(
        "python" if args.sdk else "workers",
        "sdk" if args.sdk else "portable",
        args.port,
        args.model,
    )
