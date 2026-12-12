"""Each step is a new HTTP request. Frames provide inference decisions only."""

import httpx


def scenario(url, name):
    state = None
    trace = dict(states=[], messages=[], tools=[])
    count = 0

    def send(*frames, status=200, **extra):
        nonlocal state, count
        count += 1
        data = dict(
            conversation="shop",
            id=str(count),
            input="next",
            state=state,
            model_frames=list(frames),
            **extra,
        )
        r = httpx.post(url + "/v1/run", json=data, timeout=30, trust_env=False)
        assert r.status_code == status, (name, count, r.status_code, r.text[:400])
        result = r.json()
        if status == 200:
            state = result["state"]
            if name == "shop":
                trace["states"].append(
                    [state["agent"], state["userdata"]["cart"]["quantity"]]
                )
                trace["messages"].extend(result["messages"])
                trace["tools"].extend(
                    [
                        [e["name"], e["output"]]
                        for e in result["events"]
                        if e["type"] == "tool"
                    ]
                )
        return result

    def call(tool_name, **args):
        return dict(name=tool_name, args=args)

    def tool(result):
        return next(e["output"] for e in result["events"] if e["type"] == "tool")

    if name == "shop":
        first = send(call("order"), metadata={"store": "store-42"})
        assert first["messages"] == ["store-42 visit 1", "Ordering at store-42"]
        assert tool(send(call("add", quantity=2), "ok")) == "store-42: 2 in 1 edits"
        assert tool(send(call("add", quantity=3), "ok")) == "store-42: 5 in 2 edits"
        assert state["userdata"]["cart"]["quantity"] == 5
        assert send(call("back"))["messages"] == ["store-42 visit 2"]
        assert send(call("order"))["messages"] == ["Ordering at store-42"]
        assert tool(send(call("add", quantity=1), "ok")) == "store-42: 6 in 1 edits"
    elif name == "expressive":
        first = send(
            "welcome", "answer", metadata={"tts": "cartesia", "expressive": False}
        )
        assert first["messages"] == ["welcome", "answer"]
        event = next(
            e for e in first["events"] if e["type"] == "participant_attributes"
        )
        assert event["attributes"]["tts_provider"] == "cartesia"
        assert event["attributes"]["expressive"] == "false"
        assert send("again")["messages"] == ["again"]
    elif name == "multi_agent":
        first = send(
            "intro",
            call("information_gathered", name="Sam", location="Rome"),
            "handoff",
            "story",
        )
        assert first["messages"] == ["intro", "handoff", "story"]
        assert state["agent"] == "StoryAgent"
        assert state["userdata"] == {"name": "Sam", "location": "Rome"}
        assert send("second")["messages"] == ["second"]
        assert any("Sam, from Rome" in str(n) for n in state["snapshot"]["nodes"])
        assert "unavailable" in send(call("story_finished"), "bye", status=409)["error"]
    elif name == "annotated_tool_args":
        assert (
            tool(send(call("toggle_light", room="office", switch_to="on"), "ok"))
            == "The light in the office is now on."
        )
        send(call("toggle_light", room="roof", switch_to="on"), status=422)
        send(call("toggle_light", room="office", switch_to="wrong"), status=422)
        assert (
            tool(send(call("get_number", value=43), "ok")) == "The number value is 43."
        )
    elif name == "dynamic_tool_creation":
        assert "Oslo" in tool(send(call("get_weather", location="Oslo"), "ok"))
        assert "Data_Science" in tool(
            send(
                call(
                    "get_course_info",
                    info={"course": "Data Science", "location": "online"},
                ),
                "ok",
            )
        )
        send(
            call("get_course_info", info={"course": "invalid", "location": "online"}),
            status=422,
        )
    else:
        raise ValueError(name)
    print(name, count, "steps passed", flush=True)
    return trace
