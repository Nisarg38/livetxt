import dataclasses
import hashlib
import hmac
import inspect
import json
from typing import get_type_hints

from pydantic import BaseModel, SecretBytes, SecretStr, TypeAdapter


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


class Codec:
    """Trusted host code. Only JSON data may cross the process boundary."""

    legacy = False

    def __init__(self, source):
        try:
            module = {"__name__": "livetxt_userdata"}
            exec(compile(source, "<userdata>", "exec"), module)
            self.dump, self.restore = module["dump"], module["restore"]
            functions = [self.dump, self.restore]
            self.build_tool = module.get("build_tool")
            if self.build_tool is not None:
                functions.append(self.build_tool)
            self.has_agent = "dump_agent" in module or "restore_agent" in module
            if self.has_agent:
                self.dump_agent = module["dump_agent"]
                self.restore_agent = module["restore_agent"]
                functions.extend((self.dump_agent, self.restore_agent))
            if not all(
                callable(f) and not inspect.iscoroutinefunction(f) for f in functions
            ):
                raise ValueError
        except Exception:
            raise Unsupported("Invalid userdata codec") from None

    def __call__(self, data, saved=DUMP, *, agent=None):
        try:
            if agent is None:
                dump, restore, args = self.dump, self.restore, (data,)
            else:
                dump, restore, args = self.dump_agent, self.restore_agent, (agent, data)
            if saved is not DUMP:
                expected = json.dumps(saved, allow_nan=False)
                if restore(*args, json.loads(expected)) is not None:
                    raise ValueError
            raw = dump(*args)
            encoded = json.dumps(raw, allow_nan=False)
            result = json.loads(encoded)
            if result != raw:
                raise ValueError
            if saved is DUMP:
                return result
            if self.legacy:
                expected = json.dumps(saved, sort_keys=True)
                encoded = json.dumps(result, sort_keys=True)
            if encoded != expected:
                raise ValueError
            return data
        except Exception:
            raise Unsupported("Userdata codec failed to preserve JSON state") from None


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
    if initial is restored:
        return initial
    record = dataclasses.is_dataclass(initial) or isinstance(initial, BaseModel)
    if record and type(restored) is dict:
        # An untyped container can still have a trusted entrypoint initializer.
        return userdata(initial, restored)
    if record and type(initial) is type(restored):
        # The complete replacement has already passed TypeAdapter validation.
        for field, value in startup_fields(initial).items():
            object.__setattr__(initial, field, rebind(value, getattr(restored, field)))
        return initial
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


def userdata_tag(data, key, models=None):
    """Verify runtime types and shared references without importing types from state."""
    seen = {}

    def shape(value):
        if inspect.isroutine(value):
            return ("routine", getattr(value, "__module__", None), value.__qualname__)
        if isinstance(value, (SecretStr, SecretBytes)):
            raise Unsupported("Masked userdata needs a custom codec")
        record = dataclasses.is_dataclass(value) or isinstance(value, BaseModel)
        if not record and type(value) not in (list, dict, tuple):
            return name(value)
        if id(value) in seen:
            return ("ref", seen[id(value)])
        seen[id(value)] = len(seen)
        if record:
            if isinstance(value, BaseModel):
                if value.model_extra or any(
                    field.exclude or getattr(field, "exclude_if", None)
                    for field in type(value).model_fields.values()
                ):
                    raise Unsupported(
                        "Extra or excluded model fields need a userdata codec"
                    )
                if models is not None:
                    models.append(value)
            children = [(k, shape(v)) for k, v in startup_fields(value).items()]
        elif type(value) is dict:
            # JSON object order can change in transit.
            children = [(name(k), shape(value[k])) for k in sorted(value, key=str)]
        else:
            children = [shape(item) for item in value]
        return name(value), children

    encoded = json.dumps(shape(data)).encode()
    return hmac.digest(key, b"userdata:" + encoded, "sha256").hex()


def restore_model_fields(data, config_key, context):
    models = []
    if userdata_tag(data, config_key, models) != context["userdata_tag"]:
        raise Unsupported(
            "Userdata types or shared references changed. Use typed fields or a userdata codec."
        )
    # Full JSON validation marks every default as explicit. Preserve the
    # original field sets, including assignments equal to a field's default.
    for model, fields in zip(models, context.get("model_fields", []), strict=True):
        model.model_fields_set.clear()
        model.model_fields_set.update(fields)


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


def constructor_bindings(agent, data, ctx):
    """Record references, never copies of arbitrary constructor arguments."""
    if "." in type(agent).__qualname__:
        raise Unsupported("Handoff needs a top-level Agent class")
    values = startup_fields(data)
    sources = {}
    for key, param in inspect.signature(type(agent)).parameters.items():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        value = vars(agent).get(key, DUMP)
        if key == "chat_ctx" and value is DUMP and param.default is None:
            continue  # ChatContext is restored separately.
        if param.kind == param.POSITIONAL_ONLY or value is DUMP:
            raise Unsupported(f"Handoff needs a reproducible constructor field: {key}")
        if value is ctx:
            sources[key] = "job"
        elif data is not None and value is data and key == "userdata":
            sources[key] = "userdata"
        elif (
            key in values
            and not inspect.isroutine(value)
            and same_value(value, values[key])
        ):
            sources[key] = "field"
        elif not same_value(value, param.default):
            raise Unsupported(
                f"Handoff argument {key} must match typed userdata or its default"
            )
    return sources


def same_value(a, b):
    return a is b or (
        type(a) in (str, bool, int, float) and type(a) is type(b) and a == b
    )


def collection_shape(fields, data):
    """Track plain agent containers, treating shared userdata as references."""
    paths = {}

    def locate(value, path):
        if type(value) in SCALARS or id(value) in paths:
            return
        paths[id(value)] = path
        children = (
            enumerate(value)
            if type(value) in (list, tuple)
            else startup_fields(value).items()
        )
        for k, item in children:
            locate(item, (*path, k))

    locate(data, ())
    seen = {}

    def shape(value):
        if type(value) in SCALARS:
            return value
        if id(value) in paths:
            return ("userdata", paths[id(value)])
        if id(value) in seen:
            return ("ref", seen[id(value)])
        seen[id(value)] = len(seen)
        if type(value) is dict:
            return ("dict", [(shape(k), shape(v)) for k, v in value.items()])
        if type(value) in (list, tuple):
            return (name(value), [shape(v) for v in value])
        raise Unsupported("Opaque agent collection. Use an agent codec.")

    return shape(fields)


def agent_tag(agent, key, data, convert):
    # A conversation-specific MAC avoids exposing low-entropy settings in state.
    fields = {
        k: v
        for k, v in vars(agent).items()
        if not k.startswith("_") and type(v) in SCALARS
    }
    containers = {}
    if not (isinstance(convert, Codec) and convert.has_agent):
        containers = {
            k: v
            for k, v in vars(agent).items()
            if not k.startswith("_") and type(v) in (list, dict, tuple)
        }
    try:
        if containers:
            fields = [fields, collection_shape(containers, data)]
        payload = json.dumps(fields, sort_keys=True, allow_nan=False).encode()
    except (ValueError, TypeError, RecursionError) as exc:
        raise Unsupported("Invalid agent field") from exc
    return hmac.digest(key, payload, "sha256").hex()


def rebuild_tool(codec, agent, tool_id):
    from livekit.agents import llm

    if isinstance(codec, Codec) and codec.build_tool:
        try:
            tool = codec.build_tool(agent, tool_id)
            if isinstance(tool, llm.FunctionTool) and tool.id == tool_id:
                return tool
        except Exception as exc:
            raise Unsupported("Tool factory failed") from exc
    raise Unsupported("Cannot rebuild the active agent's tools")


def tool_contract(agent, key):
    return tools_tag(agent.tools, key)


def tools_tag(tools, key):
    from livekit.agents import llm
    from livekit.agents.llm.utils import build_legacy_openai_schema

    definitions = []
    try:
        for tool in tools:
            if isinstance(tool, llm.RawFunctionTool):
                schema = tool.info.raw_schema
            elif isinstance(tool, llm.FunctionTool):
                schema = build_legacy_openai_schema(tool, internally_tagged=True)
            else:
                continue  # Toolsets discover their members during setup.
            info = tool.info
            definitions.append(
                [
                    tool.id,
                    schema,
                    info.flags.value,
                    info.on_duplicate,
                    info.duplicate_scope,
                ]
            )
        raw = json.dumps(definitions, sort_keys=True, allow_nan=False).encode()
    except Exception as exc:
        raise Unsupported("Cannot snapshot the function tool contract") from exc
    return hmac.digest(key, b"tools.v1:" + raw, "sha256").hex()


def agent_state(session):
    agent = session.current_agent
    _, tag, original = session.text_agents[id(agent)]
    if (
        agent_tag(agent, session.text_key, data_of(session), session.text_userdata)
        != tag
    ):
        raise Unsupported(
            "Agent fields changed. Keep mutable state in session userdata."
        )
    tools = [t.id for t in agent.tools]
    if len(set(tools)) != len(tools):
        raise Unsupported("Duplicate agent tool IDs")
    codec = session.text_userdata
    if isinstance(codec, Codec) and codec.build_tool:
        for tool in agent.tools:
            if tool.id not in original:
                rebuilt = rebuild_tool(codec, agent, tool.id)
                if tools_tag([tool], session.text_key) != tools_tag(
                    [rebuilt], session.text_key
                ):
                    raise Unsupported("Tool factory changed the tool contract")
            elif original[tool.id] is not tool:
                raise Unsupported("Replaced tools cannot be rebuilt")
    elif any(original.get(t.id) is not t for t in agent.tools):
        raise Unsupported(
            "Added or replaced tools cannot be rebuilt. Declare tools in the constructor."
        )
    bindings = (
        None
        if agent is session.text_entry
        else constructor_bindings(agent, data_of(session), session.text_job)
    )
    current = {"id": agent.id, "tools": tools, "bindings": bindings, "config": tag}
    current["tool_contract"] = tool_contract(agent, session.text_key)
    if isinstance(codec, Codec) and codec.has_agent:
        current["data"] = codec(data_of(session), agent=agent)
    return current


def chat_state(agent, session):
    # The active agent may see only a subset of the conversation. Share an
    # item only when its complete serialized value matches, never by ID alone.
    active = agent.chat_ctx.to_dict(exclude_timestamp=False)
    indexes = {item["id"]: i for i, item in enumerate(active["items"])}
    history = []
    for item in session.history.to_dict(exclude_timestamp=False)["items"]:
        i = indexes.get(item["id"])
        history.append(i if i is not None and active["items"][i] == item else item)
    if session.text_userdata is userdata:
        models = []
        active["userdata_tag"] = userdata_tag(
            data_of(session), session.text_key, models
        )
        if models:
            active["model_fields"] = [sorted(m.model_fields_set) for m in models]
    return dict(
        active,
        session_items=history,
        current=agent_state(session),
        defaults=session.text_defaults,
    )


def snapshot(session):
    session.check_boundary()
    agent = session.current_agent
    data = data_of(session)
    if session.text_resources is not None and resources(data) != session.text_resources:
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
        userdata=session.text_userdata(data),
    )


def startup_fields(data):
    if isinstance(data, BaseModel):
        return {key: getattr(data, key) for key in type(data).model_fields}
    if dataclasses.is_dataclass(data):
        return {f.name: getattr(data, f.name) for f in dataclasses.fields(data)}
    return data if type(data) is dict else {}


SCALARS = (str, bool, int, float, type(None))


def defaults_tag(data, key):
    values = {k: v for k, v in startup_fields(data).items() if type(v) in SCALARS}
    raw = json.dumps(values, sort_keys=True, allow_nan=False).encode()
    return hmac.digest(key, b"startup:" + raw, "sha256").hex()


def references(data):
    if type(data) in SCALARS:
        return
    yield data
    children = (
        data if isinstance(data, (list, tuple)) else startup_fields(data).values()
    )
    for child in children:
        yield from references(child)


def startup_guard(session):
    """Keep signed state authoritative through the remainder of the entrypoint."""
    agent = session.current_agent
    data = data_of(session)
    original = startup_fields(data).copy()
    bound = list(references(data))

    def encoded():
        return json.dumps(snapshot(session), allow_nan=False)

    expected = encoded()

    def verify():
        if session.current_agent is not agent or data_of(session) is not data:
            raise Unsupported(
                "Entrypoint replaced the restored agent or userdata after start"
            )
        live = list(references(data))
        if len(live) != len(bound) or any(a is not b for a, b in zip(live, bound)):
            raise Unsupported("Entrypoint replaced restored references after start")
        if encoded() == expected:
            return
        # Only a repeat of the first startup's scalar defaults may be undone.
        if session.text_defaults == defaults_tag(data, session.text_key):
            current = startup_fields(data)
            for key, value in original.items():
                if type(value) in SCALARS and type(current.get(key, DUMP)) in SCALARS:
                    if type(data) is dict:
                        data[key] = value
                    else:
                        object.__setattr__(data, key, value)
            if encoded() == expected:
                return
        raise Unsupported("Entrypoint changed restored state after start")

    return verify


def reply(items, policy=None):
    changes = list(events(items, policy))
    return dict(
        events=changes,
        messages=[
            e["text"]
            for e in changes
            if e["type"] == "message" and e["role"] == "assistant"
        ],
    )


def events(items, policy=None):
    routes = (policy or {}).get("escalate", {})
    seen = set()
    for item in items:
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
            if (
                routes
                and not item.is_error
                and item.name
                and item.name.startswith("request_")
                and item.name[8:] in routes
            ):
                source = item.name[8:]
                yield dict(
                    type="escalation",
                    tool=source,
                    destination=routes[source],
                    call_id=item.call_id,
                )
        elif item.type == "agent_handoff":
            yield dict(type="handoff", agent=item.new_agent_id)
