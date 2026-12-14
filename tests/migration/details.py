"""Additional cold-text coverage for the five other capture paths, using synthetic inputs."""

import os
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scenario import call, script

CASES = [
    ("email", "email", "update_email_address", {"email": "ada@example.org"}),
    (
        "phone number",
        "phone_number",
        "update_phone_number",
        {"phone_number": "+12025550111"},
    ),
    ("mailing address", "address", "update_address", {"address": "1 Example Lane"}),
    ("date of birth", "date_of_birth", "update_date_of_birth", {"day": "2000-01-02"}),
    (
        "simulated card reference",
        "credit_card",
        "update_card_reference",
        {"reference": "test_blue"},
    ),
]


def create_model(*args, **kwargs):
    index, step = map(int, os.environ["LIVETXT_REQUEST_ID"].split("-"))
    kind, topic, update, fields = CASES[index]
    model = script()
    model.frames = [
        ["Hello", call("collect_" + topic), "Please provide " + kind],
        [call(update, **fields), "Correct?"],
        [call("confirm_detail"), "Captured"],
    ][step]
    return model


if __name__ == "__main__":
    from livetxt.core import run_turn

    key = secrets.token_bytes(32)
    for index, (kind, _, _, fields) in enumerate(CASES):
        state = None
        value = next(iter(fields.values()))
        for step, text in enumerate((kind, value, "Yes")):
            result = run_turn(
                Path(sys.argv[1]),
                dict(
                    id=f"{index}-{step}",
                    input=text,
                    conversation=str(index),
                    state=state,
                ),
                key=key,
                model_factory=__file__,
            )
            assert all(not e.get("error") for e in result["events"])
            state = result["state"]
            assert state["memory"]["userdata"]["confirmed"] is (step == 2)
        assert state["memory"]["userdata"]["captured"] == {kind: value}
        print(kind, "passed", flush=True)
