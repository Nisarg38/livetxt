"""Trusted offline model scripts. The calendar seed is shared by both audio and text."""

import random
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/core")]
from demo import script as script


def call(name, **args):
    return {"name": name, "args": args}


def scenario(desk):
    if not desk:
        return [
            ("Please collect my name", [call("collect_name"), "Your name please"]),
            (
                "Ada Example",
                [
                    call("update_name", first_name="Ada", last_name="Example"),
                    "Is that correct",
                ],
            ),
            ("Yes that is correct", [call("confirm_name"), "Captured"]),
            ("Thank you very much", ["Goodbye"]),
        ]
    import calendar_api

    calendar_api.random = SimpleNamespace(Random=lambda seed: random.Random(57))
    cal = calendar_api.FakeCalendar(timezone="UTC")
    slot = cal._slots[0].unique_hash
    return [
        (
            "What times are available",
            [call("list_available_slots", range="default"), "Here are the options"],
        ),
        (
            "Book the first one",
            [call("schedule_appointment", slot_id=slot), "What is your email"],
        ),
        (
            "Alex at example dot org",
            [call("update_email_address", email="alex@example.org"), "Is that correct"],
        ),
        ("Yes that is correct", [call("confirm_email_address"), "Booked"]),
        ("Thank you very much", ["Goodbye"]),
    ]
