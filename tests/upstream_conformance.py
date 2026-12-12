"""Run selected unmodified examples from a pinned local python-agents-examples checkout."""

import argparse
import hashlib
from pathlib import Path
from agent_harness import run_agent

REVISION = "2d0b212b2dfefd46f32eabfd49b03938f4872048"
DIGESTS = {
    "update_tools": "2d1ae1e667ec472d110c814515f473bbfcd54bf971e327a5742033b7874263aa",
    "exit_message": "7d0ebe318f185261d0907b9a1ced53df6cf06f73b9d4b88ea0ed3654f724346d",
    "llm_powered_content_filter": "d7e887357a0c33e0481399b28c41f57739d9b97b9b0c22c6a654ef8cc22cabac",
    "simple_content_filter": "6fcba14376d549b85d5bcce179e69ade30690d6a89051127dac0f073616474ad",
    "change_agent_instructions": "5940372b040fd2291e6ba235969bce37bf301c87007edc981c551217b56463bc",
    "replacing_llm_output": "5024c7b45a97f4a91569ecd9272912ef2eca8bb63561c86b42744ef5211e6234",
}


def exercise(root, name, engine, frames, expected, closed=False):
    source = root / "docs" / "examples" / name / (name + ".py")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    assert digest == DIGESTS[name], f"Expected {name} at {REVISION}"
    turns = [dict(input="test", model_frames=f) for f in frames]
    result = run_agent(source.resolve(), engine=engine, turns=turns)
    assert [s for s, b in result] == [200] * len(expected), (name, result)
    assert [b["messages"] for s, b in result] == expected, (name, result)
    assert result[-1][1]["state"]["closed"] is closed
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest
    print(name, engine, len(result), "turns passed")


def main(root):
    exercise(
        root,
        "update_tools",
        "sdk",
        [["Hi!", dict(name="random_number", args={}), "Rolled"], ["Next"]],
        [["Hi!", "Rolled"], ["Next"]],
    )
    exercise(
        root,
        "exit_message",
        "sdk",
        [[dict(name="end_session", args={})]],
        [["Goodbye!"]],
        closed=True,
    )
    exercise(
        root,
        "llm_powered_content_filter",
        "portable",
        [["Welcome.", "APPROPRIATE", "Strawberries.", "INAPPROPRIATE"]],
        [["Welcome.", "Content filtered."]],
    )
    exercise(
        root,
        "simple_content_filter",
        "portable",
        [["Welcome.", "fail"]],
        [["Welcome.", "CONTENT FILTERED"]],
    )
    exercise(
        root,
        "change_agent_instructions",
        "portable",
        [["Welcome.", "Hello"]],
        [["Welcome.", "Hello"]],
    )
    exercise(
        root,
        "replacing_llm_output",
        "portable",
        [["Welcome.", "<think>Hello"]],
        [["Welcome.", "Hello"]],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    main(parser.parse_args().checkout)
