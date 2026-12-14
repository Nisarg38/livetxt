"""Terminal client for a local Docker /v1/run endpoint. SSE shows completed items, not token deltas."""

import argparse
import json
import os
import secrets
import subprocess
import time
import urllib.error
import urllib.request


def turn(url, token, request):
    headers = {"Accept": "text/event-stream", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url + "/v1/run", json.dumps(request).encode(), headers)
    with urllib.request.urlopen(req, timeout=100) as response:
        event = None
        for line in response:
            if line.startswith(b"event: "):
                event = line[7:].strip()
            elif line.startswith(b"data: "):
                item = json.loads(line[6:])
                if event == b"result":
                    return item
                if event == b"error":
                    raise RuntimeError(item["error"])
                if event == b"preview":
                    kind = item["type"]
                    if kind == "message":
                        print("Agent>", item["text"], flush=True)
                    elif kind == "escalation":
                        print("Escalation requested>", item["destination"], flush=True)
                    elif kind == "handoff":
                        print("→", item["agent"], flush=True)
                    elif kind.startswith("tool_"):
                        print(
                            kind,
                            item["name"],
                            item.get("output", item.get("arguments")),
                            flush=True,
                        )
    raise RuntimeError("No final result received")


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument(
        "--restart",
        metavar="CONTAINER",
        help="Restart this local demo container after turn two",
    )
    args = parser.parse_args(argv)
    if args.restart and not args.demo:
        parser.error("--restart requires --demo")
    url = f"http://127.0.0.1:{args.port}"
    token = os.getenv("LIVETXT_TOKEN")
    state = None
    conversation = secrets.token_hex(12)
    script = ["hello", "add 3", "account", "balance"]
    for i in range(1, 101):
        if args.demo:
            if i > len(script):
                break
            text = script[i - 1]
            print("You>", text, flush=True)
        else:
            try:
                text = input("You> ")
            except EOFError:
                break
            if text in ("", "/quit"):
                break
        request = dict(id=str(i), conversation=conversation, input=text, state=state)
        request["from"] = "Ada"
        result = turn(url, token, request)
        state = result["state"]
        if args.demo:
            expected = (
                ["Welcome to the shop", "Ada said hello"]
                if i == 1
                else ["Result 3"]
                if i == 2
                else ["Specialist joined"]
                if i == 3
                else ["Account for Ada"]
            )
            if result["messages"] != expected:
                raise RuntimeError(f"Unexpected demo messages: {result['messages']}")
            if i == 2:
                if args.restart:
                    subprocess.run(
                        ["docker", "restart", "--", args.restart], check=True
                    )
                    for _ in range(300):
                        try:
                            with urllib.request.urlopen(
                                url + "/health", timeout=1
                            ) as response:
                                if response.status == 200:
                                    break
                        except OSError:
                            time.sleep(0.1)
                if turn(url, token, dict(request, state=state)) != result:
                    raise RuntimeError("Retry result changed")
                print("Retry matched. Count remains 3.", flush=True)
        print("Signed state", len(json.dumps(state).encode()), "bytes", flush=True)
