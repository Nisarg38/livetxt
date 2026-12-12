"""Interleave nested SDK tasks and try injecting another sender's signed state."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile

import httpx
from livetxt.testing import serve


def verify():
    worker = Path(__file__).resolve().parents[1] / "examples/approval/worker.py"
    command = [
        sys.executable,
        "-m",
        "livetxt.cli",
        "dev",
        worker,
        "--target",
        "python",
        "--engine",
        "sdk",
        "--simulate",
    ]
    with (
        tempfile.TemporaryDirectory() as temp,
        serve(command, Path(temp)) as base,
        httpx.Client(base_url=base, trust_env=False, timeout=45) as client,
        ThreadPoolExecutor(max_workers=3) as pool,
    ):

        def send(user, index, state, frames, status=200):
            req = dict(
                conversation=f"thread-{user}",
                id=str(index),
                input="next",
                state=state,
                model_frames=frames,
            )
            reply = client.post("/v1/run", json=req)
            assert reply.status_code == status, reply.text[:200]
            return reply.json()

        def run(user):
            first = send(user, 1, None, [dict(name="order", args={})])
            second = send(
                user, 2, first["state"], [dict(name="choose", args=dict(quantity=user))]
            )
            assert second["messages"] == [f"Confirm {user}?"]
            return second["state"]

        users = [3, 7, 11]
        pending = dict(zip(users, pool.map(run, users)))
        send(3, 3, pending[7], [], 409)

        def finish(user):
            yes = user != 7
            frames = [dict(name="answer", args=dict(yes=yes)), f"ack {user}"]
            final = send(user, 3, pending[user], frames)
            assert final["messages"] == [f"ack {user}"]
            assert final["state"]["userdata"] == dict(
                quantity=user if yes else 0, confirmed=int(yes)
            )
            assert send(user, 3, final["state"], frames)["duplicate"]

        list(pool.map(finish, users))
        print(
            "Concurrent SDK tasks passed with separate quantities, rejection, retry and rejected state swap"
        )


if __name__ == "__main__":
    verify()
