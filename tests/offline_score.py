"""Unmodified upstream SDK applications under a local, simulated I/O policy."""

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch
import httpx
from corpus import scan
from text_score import CLI
from livetxt.testing import serve


def tool(name, **args):
    return {"name": name, "args": args}


def exercise(entry, root):
    args = [
        CLI,
        "dev",
        entry,
        "--target",
        "python",
        "--engine",
        "sdk",
        "--simulate",
        "--offline-sdk",
    ]
    for asset in sorted((entry.parent / "policies").glob("*.md")):
        args.extend(["--asset", asset])
    state = None
    trace = []

    def step(text, frames, expected, tools):
        nonlocal state
        body = dict(
            conversation="local", id=str(len(trace)), input=text, model_frames=frames
        )
        if state:
            body["state"] = state
        r = httpx.post(url + "/v1/run", json=body, timeout=100)
        assert r.status_code == 200, r.text[:300]
        data = r.json()
        state = data["state"]
        events = data["events"]
        calls = [e for e in events if e["type"] == "tool"]
        assert [e["name"] for e in calls] == tools and not any(
            e["is_error"] for e in calls
        ), calls
        assert data["messages"] == expected, data["messages"]
        retry = httpx.post(
            url + "/v1/run", json={**body, "state": state}, timeout=100
        ).json()
        assert retry["duplicate"] and not retry["events"] and retry["state"] == state
        trace.append([state["agent"], expected, tools])
        return calls, events

    with patch.dict(os.environ, CAL_API_KEY=""), serve(args, root) as url:
        if entry.parent.name == "drive_thru":
            calls, _ = step(
                "Medium fries",
                [tool("order_regular_item", item_id="fries", size="M"), "Added"],
                ["Added"],
                ["order_regular_item"],
            )
            item = json.loads(calls[0]["output"].split(": ", 1)[1])
            assert item["item_id"] == "fries" and item["size"] == "M"
            calls, _ = step(
                "What is in my cart?",
                [tool("list_order_items"), "Fries"],
                ["Fries"],
                ["list_order_items"],
            )
            assert json.loads(calls[0]["output"]) == item
            calls, _ = step(
                "Remove them",
                [tool("remove_order_item", order_id=[item["order_id"]]), "Removed"],
                ["Removed"],
                ["remove_order_item"],
            )
            assert item["order_id"] in calls[0]["output"]
        elif entry.parent.name == "frontdesk":
            calls, _ = step(
                "What time is it?",
                ["Welcome", tool("get_current_time"), "Today"],
                ["Welcome", "Today"],
                ["get_current_time"],
            )
            assert "UTC" in calls[0]["output"]
            calls, _ = step(
                "Any openings?",
                [tool("list_available_slots", range="default"), "Dates"],
                ["Dates"],
                ["list_available_slots"],
            )
            slot = calls[0]["output"].split()[0]
            assert slot.startswith("ST_")
            step(
                "First slot",
                [tool("schedule_appointment", slot_id=slot), "Email?"],
                ["Email?"],
                [],
            )
            assert state["waiting"]
            calls, events = step(
                "ada@example.org",
                [tool("update_email_address", email="ada@example.org"), "Booked"],
                ["Booked"],
                ["update_email_address", "schedule_appointment"],
            )
            assert (
                not state["waiting"] and "successfully scheduled" in calls[-1]["output"]
            )
            assert [e["tag"] for e in events if e["type"] == "tag"] == [
                "appointment:booked"
            ]
        else:
            calls, _ = step(
                "Cancellation policy?",
                [
                    "Welcome",
                    "[]",
                    tool("lookup_policy", topic="cancellation"),
                    "Policy",
                    "[]",
                ],
                ["Welcome", "Policy"],
                ["lookup_policy"],
            )
            assert "Cancellation:" in calls[0]["output"]
            calls, _ = step(
                "Call back",
                [
                    tool(
                        "record_followup",
                        kind="callback",
                        caller_name="Ada",
                        caller_phone="101",
                        summary="Call back",
                    ),
                    "Recorded",
                    "[]",
                ],
                ["Recorded"],
                ["record_followup"],
            )
            assert "recorded; reference" in calls[0]["output"]
            calls, _ = step(
                "Spa hours?",
                [tool("lookup_policy", topic="spa"), "Hours", "[]"],
                ["Hours"],
                ["lookup_policy"],
            )
            assert "Spa hours:" in calls[0]["output"]
    return trace


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("--record", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        baseline = scan(args.archive.read_bytes(), root)
        report = json.loads(args.record.read_text()) if args.record else baseline
        assert report["revision"] == baseline["revision"]
        for app in ("drive_thru", "frontdesk", "hotel_receptionist"):
            name = app + "/agent.py"
            entry = root / name

            def sources():
                return {p: p.read_bytes() for p in entry.parent.rglob("*.py")}

            before = sources()
            trace = exercise(entry, root)
            assert sources() == before
            row = report["results"][name]
            assert row["sdk_errors"] == baseline["results"][name]["sdk_errors"]
            row.update(
                e2e="offline-sdk",
                policy="--offline-sdk with simulated inference and local state only",
                turns=len(trace),
                trace_sha256=hashlib.sha256(
                    json.dumps(trace, sort_keys=True).encode()
                ).hexdigest(),
            )
            print(app, len(trace), "turns and duplicate retries passed", flush=True)
        if args.record:
            report["scope"] += (
                " offline_sdk counts local simulated SDK runs with guarded I/O only. These apps remain blocked for deployment."
            )
            counts = report["counts"]
            counts["offline_sdk"] = sum(
                row.get("e2e") == "offline-sdk" for row in report["results"].values()
            )
            counts["any_engine"] = (
                counts["e2e"] + counts["sdk_only"] + counts["offline_sdk"]
            )
            args.record.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
