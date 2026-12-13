import dataclasses
import json
from typing import get_type_hints

from livekit import agents
from pydantic import TypeAdapter


class Unsupported(Exception):
    pass


def name(agent):
    cls = type(agent)
    return f"{cls.__module__}:{cls.__qualname__}"


DUMP = object()


def data_of(session):
    try:
        return session.userdata
    except ValueError:
        return None


def userdata(value, saved=DUMP):
    from pydantic import PydanticSchemaGenerationError
    from pydantic_core import PydanticSerializationError

    try:
        return convert(value, saved)
    except (
        KeyError,
        TypeError,
        ValueError,
        PydanticSchemaGenerationError,
        PydanticSerializationError,
    ) as exc:
        raise Unsupported(
            f"Cannot carry userdata of type {type(value).__name__}. Use JSON-compatible fields."
        ) from exc


def convert(value, saved):
    if saved is None:
        return None
    # Rebind entrypoint-created callbacks instead of serializing executable code.
    if dataclasses.is_dataclass(value):
        fields = {f.name: getattr(value, f.name) for f in dataclasses.fields(value)}
        hints = get_type_hints(type(value))
        if saved is DUMP:
            return {k: userdata(v) for k, v in fields.items() if not callable(v)}
        for k, v in fields.items():
            if callable(v):
                if k in saved:
                    raise Unsupported("Userdata callback changed")
                continue
            restored = (
                userdata(v, saved[k])
                if dataclasses.is_dataclass(v)
                else TypeAdapter(hints[k]).validate_json(json.dumps(saved[k]))
            )
            object.__setattr__(value, k, restored)
        return value
    codec = TypeAdapter(type(value))
    return (
        codec.dump_python(value, mode="json")
        if saved is DUMP
        else codec.validate_json(json.dumps(saved))
    )


def snapshot(session):
    agent = session.current_agent
    if isinstance(agent, agents.AgentTask):
        raise Unsupported("A suspended task requires a live session")
    data = data_of(session)
    for item in agent.chat_ctx.items:
        if item.type == "message" and any(
            not isinstance(part, str) for part in item.content
        ):
            raise Unsupported(
                "Audio, images and other media cannot be carried in text state"
            )
    return dict(
        agent=name(agent),
        instructions=agent.instructions
        if isinstance(agent.instructions, str)
        else vars(agent.instructions),
        chat_ctx=agent.chat_ctx.to_dict(
            exclude_timestamp=False, exclude_config_update=True
        ),
        userdata=userdata(data),
    )


def events(session, seen):
    for item in session.history.items:
        if item.id in seen:
            continue
        seen.add(item.id)
        if item.type == "message":
            yield dict(type="message", role=item.role, text=item.text_content)
        elif item.type == "function_call":
            yield dict(
                type="tool_call",
                name=item.name,
                arguments=item.arguments,
                call_id=item.call_id,
            )
        elif item.type == "function_call_output":
            yield dict(
                type="tool_output",
                name=item.name,
                output=item.output,
                error=item.is_error,
                call_id=item.call_id,
            )
        elif item.type == "agent_handoff":
            yield dict(type="handoff", agent=item.new_agent_id)
