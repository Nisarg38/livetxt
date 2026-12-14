"""Local test inputs. Only the model decision is scripted. Tools run normally."""

import ast
import json
from uuid import uuid4


def scripted_model(decide):
    """Call decide(chat_ctx) for each SDK inference, including tool follow-ups."""
    from .compat import local_model

    return local_model(decide)


def tool_call(name, /, **arguments):
    """Request a real SDK tool invocation with JSON arguments."""
    from livekit.agents import llm

    return llm.FunctionToolCall(
        name=name, arguments=json.dumps(arguments, allow_nan=False), call_id=uuid4().hex
    )


def tool_result(item):
    """Decode trusted SDK output from a local fixture, preserving plain text."""
    if item.type != "function_call_output" or item.is_error:
        raise ValueError("Expected a successful function_call_output")
    raw = item.output
    if not isinstance(raw, str) or len(raw) > 100_000:
        raise ValueError("Expected a small text tool result")
    if not raw.strip().startswith(("{", "[")):
        return raw
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # Some SDK versions stringify Python tool results with repr().
        try:
            value = ast.literal_eval(raw)
            return value if isinstance(value, (list, dict)) else raw
        except (SyntaxError, ValueError, RecursionError):
            return raw
