import asyncio
import hashlib
import json
import os
from pathlib import Path
import statistics
import time

import httpx
import pytest
from oracle import oracle, FRAMES, demo_oracle

DEMO = os.getenv("DEMO", "http://127.0.0.1:8792")
BASIC = os.getenv("BASIC", "http://127.0.0.1:8791")
client = httpx.Client(timeout=30, trust_env=False)


def post(payload, route="run", status=200, host=DEMO):
    response = client.post(host + "/v1/" + route, json=payload)
    assert response.status_code == status, response.text[:500]
    return response.json()


def normalize(history):
    events = []
    for i in history["items"]:
        if i["type"] == "message" and i["role"] != "system":
            events.append((i["role"], i["content"]))
        if i["type"] == "function_call":
            events.append((i["name"], json.loads(i["arguments"])))
        if i["type"] == "function_call_output":
            events.append((i["name"], i["output"], i["is_error"]))
    return events


def test_oracle():
    source = Path("examples/basic_agent.py")
    expected = "f0dd3e16159e02f8441b7aea20194a9a8434f848982f2107ecde7bb2d5f59b82"
    assert hashlib.sha256(source.read_bytes()).hexdigest() == expected
    first = post(
        dict(id="1", conversation="a", input="weather", model_frames=FRAMES[:3]),
        host=BASIC,
    )
    second = post(
        dict(
            id="2",
            conversation="a",
            input="repeat",
            model_frames=FRAMES[3:],
            state=first["state"],
            end=True,
        ),
        host=BASIC,
    )
    assert first["messages"] == ["hello", "done"]
    assert second["messages"] == ["again"]
    assert normalize(second["state"]["history"]) == normalize(asyncio.run(oracle()))
    from livekit.agents.llm import ChatContext

    history = second["state"]["history"]
    assert normalize(ChatContext.from_dict(history).to_dict()) == normalize(history)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == expected


def test_state():
    data = dict(id="1", conversation="a", input="add 42", metadata={"store": "Market"})
    first = post(data)
    assert first["messages"] == ["Welcome to Market", "Result 42"]
    data["state"] = first["state"]
    assert post(data) == dict(
        duplicate=True, events=[], messages=[], state=first["state"]
    )
    post(dict(data, input="add 2"), status=409)
    post(dict(data, conversation="b"), status=409)
    post(data, "webhook", 409)
    second = post(dict(data, id="2", input="add 2"))
    assert second["messages"] == ["Result 44"]
    assert second["state"]["userdata"]["tools"] == 2
    assert post(dict(data, state=second["state"]))["duplicate"]
    data["state"]["userdata"]["count"] = 999
    post(dict(data, id="3"), status=409)


def test_handoff_and_shutdown():
    data = dict(id="1", conversation="bob", input="account")
    first = post(data)
    assert first["messages"][-1:] == ["Specialist joined"]
    second = post(dict(data, id="2", input="help", state=first["state"], end=True))
    assert second["messages"] == ["Account for bob"]
    assert second["events"][-1]["type"] == "closed"
    post(dict(data, id="3", state=second["state"]), status=409)


def test_errors():
    data = dict(conversation="a", id="1", input="fail")
    assert post(data, status=500)["error"] == "RuntimeError"
    assert "state" not in post(dict(data, transfer=True), status=409)
    assert post(dict(data, input="add -1"))["messages"][-1] == "Result Negative amount"
    post(dict(data, model_frames=["foo"]), status=403)
    post({}, status=422)
    first = post(dict(data, input=""))
    assert first["messages"] == ["Welcome to the shop"]
    cancel = post(dict(data, id="2", state=first["state"], cancel=True))
    assert cancel["events"][-1]["type"] == "interrupted"
    assert cancel["state"]["version"] == first["state"]["version"] + 1


@pytest.mark.parametrize("channel", ["sms", "whatsapp"])
def test_form(channel):
    data = dict(From="+123", To="+456", MessageSid="m", Body="add 2")
    first = client.post(DEMO + "/v1/" + channel, data=data).json()
    assert first["state"]["userdata"]["sender"] == "+123"
    assert first["state"]["userdata"]["recipient"] == "+456"
    retry = client.post(
        DEMO + "/v1/" + channel, data=dict(data, state=json.dumps(first["state"]))
    )
    assert retry.json()["duplicate"]


def test_stream():
    payload = dict(id="1", conversation="carol", input="hello")
    res = client.post(DEMO + "/v1/stream", json=payload)
    events = [json.loads(s[6:]) for s in res.text.splitlines() if s]
    assert [i["text"] for i in events if i["type"] == "delta"] == [
        "carol said ",
        "hello",
    ]
    assert events[-1]["result"] == post(payload)


def test_concurrent():
    async def run():
        async with httpx.AsyncClient(timeout=30, trust_env=False) as c:

            async def user(i):
                state = None
                for j in range(2):
                    r = await c.post(
                        DEMO + "/v1/webhook",
                        json=dict(
                            conversation=str(i),
                            id=str(j),
                            input=f"add {i}",
                            state=state,
                        ),
                    )
                    state = r.json()["state"]
                    assert state["userdata"]["count"] == (j + 1) * i
                    assert state["userdata"]["sender"] == str(i)

            await asyncio.gather(*(user(i) for i in range(20)))

    asyncio.run(run())


def test_serial():
    state = None
    ms = []
    for i in range(50):
        start = time.perf_counter()
        state = post(dict(id=str(i), conversation="test", input="add 1", state=state))[
            "state"
        ]
        ms.append((time.perf_counter() - start) * 1000)
        assert state["userdata"]["count"] == i + 1
    print(
        f"50 serial turns HTTP median {statistics.median(ms):.1f} ms, max {max(ms):.1f} ms"
    )


def test_demo_oracle():
    first = post(
        dict(id="1", conversation="bob", input="add 27", metadata={"store": "shop"})
    )
    second = post(
        dict(id="2", conversation="bob", input="account", state=first["state"])
    )
    history, count, agent = asyncio.run(demo_oracle())
    assert normalize(history) == normalize(second["state"]["history"])
    assert second["state"]["userdata"]["count"] == count
    assert second["state"]["agent"] == agent


def test_same_conversation(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from examples.caller import submit
    import sqlite3

    db = tmp_path / "caller.db"
    data = dict(id="one", conversation="duplicate", input="add 1")
    with ThreadPoolExecutor(max_workers=8) as pool:
        replies = list(pool.map(lambda _: submit(db, DEMO, data), range(8)))
    assert sum(bool(x) for x in replies) == 1
    with pytest.raises(ValueError):
        submit(db, DEMO, dict(data, input="add 42"))
    assert submit(db, DEMO, dict(data, id="two")) == ["Result 2"]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone() == (2,)


def test_rejected_tools():
    data = dict(conversation="a", id="1", input="weather")
    for name, args, code in [
        ("end_call", {}, 409),
        ("lookup_weather", {}, 422),
        ("lookup_weather", dict(FRAMES[1]["args"], context={}), 422),
        ("bogus", {}, 422),
    ]:
        failure = post(
            dict(data, model_frames=["hi", dict(name=name, args=args)]),
            host=BASIC,
            status=code,
        )
        assert "state" not in failure
