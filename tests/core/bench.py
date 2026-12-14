"""Run the packaged offline worker inside Docker without network or a published port."""

import http.client
import json
import math
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path


def inside(start):
    token = secrets.token_hex(32)
    command = json.loads(sys.argv[3])
    started = time.monotonic()
    server = subprocess.Popen(
        command,
        env=dict(os.environ, LIVETXT_KEY=secrets.token_hex(32), LIVETXT_TOKEN=token),
        stdout=sys.stderr,
    )
    stop = threading.Event()
    peak = 0

    def monitor():
        nonlocal peak
        while not stop.wait(0.01):
            rss = 0
            for file in Path("/proc").glob("[0-9]*/status"):
                if file.parent.name == str(os.getpid()):
                    continue
                try:
                    for line in file.read_text().splitlines():
                        if line.startswith("VmRSS:"):
                            rss += int(line.split()[1])
                except OSError:
                    continue
            peak = max(peak, rss)

    monitor_thread = threading.Thread(target=monitor)
    monitor_thread.start()

    def send(body=None, bearer=token):
        conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=90)
        try:
            if body is None:
                conn.request("GET", "/health")
            else:
                conn.request(
                    "POST",
                    "/v1/run",
                    json.dumps(body),
                    {
                        "Authorization": "Bearer " + bearer,
                        "Content-Type": "application/json",
                    },
                )
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    try:
        while True:
            try:
                if send()[0] == 200:
                    break
            except OSError:
                if server.poll() is not None or time.monotonic() - started > 30:
                    raise
            time.sleep(0.01)
        cold = time.monotonic()
        assert send({}, "wrong")[0] == 401
        state = None
        sizes = []
        times = []
        for i in range(20):
            if i:
                time.sleep(float(os.getenv("BENCH_PAUSE", "0")))
            before = time.monotonic()
            status, out = send(
                dict(id=str(i), input="add 1", conversation="bench", state=state)
            )
            times.append(round(1000 * (time.monotonic() - before)))
            assert status == 200 and out["messages"][-1] == f"Result {i + 1}", out
            state = out["state"]
            assert state["memory"]["userdata"]["count"] == i + 1
            sizes.append(len(json.dumps(state, separators=(",", ":")).encode()))

        def percentile(q):
            return sorted(times[1:])[math.ceil(q * 19) - 1]

        print(
            json.dumps(
                dict(
                    docker_to_health_ms=round(1000 * (cold - start)),
                    process_to_health_ms=round(1000 * (cold - started)),
                    first_ms=times[0],
                    warm_p50_ms=percentile(0.50),
                    warm_p95_ms=percentile(0.95),
                    peak_rss_kib=peak,
                    state_bytes=sizes,
                    turn_ms=times,
                )
            )
        )
    finally:
        server.terminate()
        server.wait(timeout=10)
        stop.set()
        monitor_thread.join()


if __name__ == "__main__":
    if sys.argv[1] == "inside":
        inside(float(sys.argv[2]))
    else:
        image = sys.argv[1]
        cmd = subprocess.check_output(
            ["docker", "image", "inspect", image, "--format", "{{json .Config.Cmd}}"],
            text=True,
        )
        subprocess.run(
            [
                "docker",
                "run",
                "--pull=never",
                "--rm",
                "--network",
                "none",
                "--read-only",
                "-e",
                "LIVETXT_WARM_WORKERS",
                "-e",
                "BENCH_PAUSE",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--tmpfs",
                "/tmp:rw,nosuid,size=128m",
                "-i",
                "--entrypoint",
                "python",
                image,
                "-",
                "inside",
                str(time.monotonic()),
                cmd,
            ],
            input=Path(__file__).read_bytes(),
            check=True,
        )
