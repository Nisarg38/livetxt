import dataclasses
import hashlib
import inspect
import json
from typing import get_type_hints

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


def dependency(value):
    """Only rebind a freshly constructed, byte-identical resource."""
    if not (
        callable(getattr(type(value), "from_bytes", None))
        and callable(getattr(type(value), "serialize", None))
    ):
        return None
    if inspect.iscoroutinefunction(type(value).serialize):
        raise Unsupported("Resource serialization must be synchronous")
    raw = value.serialize()
    if not isinstance(raw, bytes):
        raise Unsupported("Expected bytes from userdata resource serializer")
    return {"resource": name(value), "sha256": hashlib.sha256(raw).hexdigest()}


def resources(data):
    if not dataclasses.is_dataclass(data):
        return {}
    found = {}
    for field in dataclasses.fields(data):
        value = getattr(data, field.name)
        stamp = dependency(value) or resources(value)
        if stamp:
            found[field.name] = stamp
    return found


def contains_resource(value):
    if isinstance(value, dict):
        if (
            set(value) == {"resource", "sha256"}
            and isinstance(value["sha256"], str)
            and len(value["sha256"]) == 64
        ):
            return True
        return any(map(contains_resource, value.values()))
    return isinstance(value, list) and any(map(contains_resource, value))


def rebind(initial, restored):
    """Keep references captured by the entrypoint and its event handlers."""
    if type(initial) is type(restored) is dict:
        values = {k: rebind(initial.get(k), v) for k, v in restored.items()}
        initial.clear()
        initial.update(values)
        return initial
    if type(initial) is type(restored) is list:
        initial[:] = [
            rebind(initial[i], v) if i < len(initial) else v
            for i, v in enumerate(restored)
        ]
        return initial
    return restored


def convert(value, saved):
    if saved is None:
        return None
    # Rebind entrypoint-created callbacks instead of serializing executable code.
    if dataclasses.is_dataclass(value):
        fields = {f.name: getattr(value, f.name) for f in dataclasses.fields(value)}
        hints = get_type_hints(type(value))
        if saved is DUMP:
            return {
                k: dependency(v) or userdata(v)
                for k, v in fields.items()
                if not inspect.isroutine(v)
            }
        for k, v in fields.items():
            if inspect.isroutine(v):
                if k in saved:
                    raise Unsupported("Userdata callback changed")
                continue
            if (stamp := dependency(v)) is not None:
                if stamp != saved[k]:
                    raise Unsupported(
                        "Rebuilt userdata resource differs from signed state"
                    )
                continue
            if not dataclasses.is_dataclass(v) and contains_resource(saved[k]):
                raise Unsupported("Missing userdata resource initializer")
            restored = (
                userdata(v, saved[k])
                if dataclasses.is_dataclass(v)
                else TypeAdapter(hints[k]).validate_json(json.dumps(saved[k]))
            )
            object.__setattr__(value, k, rebind(v, restored))
        return value
    if saved is not DUMP and contains_resource(saved):
        raise Unsupported("Missing userdata resource initializer")
    codec = TypeAdapter(type(value))
    if saved is not DUMP:
        return rebind(value, codec.validate_json(json.dumps(saved)))
    result = codec.dump_python(value, mode="json")
    if contains_resource(result):
        raise Unsupported("Reserved userdata resource fingerprint")
    return result


def chat_state(agent, session):
    # The active agent may see only a subset of the conversation. Share an
    # item only when its complete serialized value matches, never by ID alone.
    active = agent.chat_ctx.to_dict(exclude_timestamp=False)
    indexes = {item["id"]: i for i, item in enumerate(active["items"])}
    history = []
    for item in session.history.to_dict(exclude_timestamp=False)["items"]:
        i = indexes.get(item["id"])
        history.append(i if i is not None and active["items"][i] == item else item)
    return dict(active, session_items=history)


def snapshot(session):
    session.check_boundary()
    agent = session.current_agent
    data = data_of(session)
    if resources(data) != session.text_resources:
        raise Unsupported(
            "A userdata resource changed during the turn. Persist writes in your backend."
        )
    for item in (*agent.chat_ctx.items, *session.history.items):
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
        chat_ctx=chat_state(agent, session),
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
