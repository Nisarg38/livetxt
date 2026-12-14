"""Exercise a running Luna image without publishing any ports."""

import json
import subprocess
import sys
import uuid

CLIENT = """
import os, sys, urllib.request as u, time
url="http://127.0.0.1:8080"
for _ in range(150):
    try:
        u.urlopen(url+"/health",timeout=1).close()
        break
    except OSError:
        time.sleep(.2)
req=u.Request(url+"/v1/run",data=sys.stdin.buffer.read(),headers={"Authorization":"Bearer "+os.environ["LIVETXT_TOKEN"],"Content-Type":"application/json"})
try:
    print(u.urlopen(req,timeout=100).read().decode())
except u.HTTPError as e:
    raise SystemExit(e.read())
"""


def send(container, body):
    return json.loads(
        subprocess.check_output(
            ["docker", "exec", "-i", container, "python", "-c", CLIENT],
            input=json.dumps(body).encode(),
        )
    )


def main(container):
    state = None
    conversation = uuid.uuid4().hex
    for i, text in enumerate(
        [
            "Hello! Please use adjust_rapport to raise rapport by 12.",
            "Use return_to_main now to start over.",
            "Tell me a short local legend.",
        ]
    ):
        body = dict(id=str(i), conversation=conversation, input=text, state=state)
        result = send(container, body)
        state = result["state"]
        events = result["events"]
        print(
            i,
            result["messages"],
            [e for e in events if e["type"] != "message"],
            state["memory"]["userdata"]["rapport"],
            flush=True,
        )
        assert result["messages"]
        assert all(not e.get("error") for e in events)
        if i == 0:
            assert any(
                e.get("name") == "adjust_rapport" and e["type"] == "tool_output"
                for e in events
            )
            assert state["memory"]["userdata"]["rapport"] == 12
        if i == 1:
            assert any(
                e.get("name") == "return_to_main" and e["type"] == "tool_output"
                for e in events
            )
            assert any(e["type"] == "handoff" for e in events)
            subprocess.run(["docker", "restart", container], check=True)
        assert send(container, dict(body, state=state)) == result
        print("Signed retry matched", flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
