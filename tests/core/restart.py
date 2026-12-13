"""Cold container check for the root worker.py image. No published ports or provider."""

import json
import os
import secrets
import subprocess
import sys

CLIENT = """
import http.client, json, os, sys, time
deadline = time.monotonic() + 30
while True:
    try:
        conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=90)
        conn.connect()
        break
    except ConnectionRefusedError:
        if time.monotonic() >= deadline:
            raise
        time.sleep(0.1)
conn.request("POST", "/v1/run", sys.stdin.buffer.read(), {
    "Content-Type": "application/json",
    "Authorization": "Bearer " + os.environ["LIVETXT_TOKEN"],
})
response = conn.getresponse()
print(json.dumps([response.status, json.loads(response.read())]))
"""


def check(image):
    env = dict(
        os.environ,
        LIVETXT_TOKEN=secrets.token_hex(32),
        LIVETXT_KEY=secrets.token_hex(32),
    )

    def cold(request, expected=200):
        container = subprocess.check_output(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--pull=never",
                "--read-only",
                "--network=none",
                "--tmpfs",
                "/tmp",
                "--cap-drop=ALL",
                "-e",
                "LIVETXT_KEY",
                "-e",
                "LIVETXT_TOKEN",
                image,
            ],
            env=env,
            text=True,
        ).strip()
        try:
            raw = subprocess.check_output(
                ["docker", "exec", "-i", container, "python", "-c", CLIENT],
                input=json.dumps(request),
                text=True,
                timeout=125,
            )
            status, result = json.loads(raw)
            assert status == expected, (status, result.get("error"))
            if status != 200:
                assert "state" not in result
            return result
        finally:
            subprocess.run(
                ["docker", "stop", container], check=True, stdout=subprocess.DEVNULL
            )

    request = dict(id="one", conversation="Alice", input="add 5")
    first = cold(request)
    assert first["messages"] == ["Welcome to the shop", "Result 5"]
    retry = dict(request, state=first["state"])
    assert cold(retry) == first
    cold(dict(retry, input="add 6"), 409)
    cold(dict(retry, conversation="Bob"), 409)
    handoff = cold(dict(retry, id="two", input="account"))
    assert handoff["messages"] == ["Specialist joined"]
    assert any(event["type"] == "handoff" for event in handoff["events"])
    last = cold(dict(request, state=handoff["state"], id="three", input="check"))
    assert last["messages"] == ["Account for Alice"]
    assert last["state"]["memory"]["userdata"]["count"] == 5
    delayed = dict(request, state=last["state"])
    assert cold(delayed) == dict(first, state=last["state"])
    cold(dict(delayed, input="add 7"), 409)
    print(
        "Eight fresh containers passed including delayed retry, conflicts and handoff"
    )


if __name__ == "__main__":
    check(sys.argv[1])
