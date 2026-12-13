"""Cold SDK turns must preserve Pydantic records captured by worker callbacks."""

import secrets
from pathlib import Path

from livetxt.core import run_turn

ROOT = Path(__file__).resolve().parents[2]


def test_pydantic_callback_preserves_record_and_fields_set(tmp_path):
    source = (ROOT / "examples/local/worker.py").read_text()
    source = (
        source.replace(
            "@dataclass\nclass Counter:\n    count: int = 0",
            """from pydantic import BaseModel, Field

class Event(BaseModel):
    count: int = 0
    observed: list[int] = Field(default_factory=list)

class Counter(BaseModel):
    row: Event = Field(default_factory=Event)
    other: int = 0
    bonus: int = 0""",
        )
        .replace(
            "ctx.userdata.count += 1\n        return ctx.userdata.count",
            """data = ctx.userdata
        if data.row.count == 0:
            data.bonus = 0
        data.row.count += 1
        return data.row.count""",
        )
        .replace(
            "session = AgentSession[Counter](llm=Offline(), userdata=Counter())",
            """data = Counter()
    row = data.row
    observed = row.observed
    session = AgentSession[Counter](llm=Offline(), userdata=data)

    @session.on("function_tools_executed")
    def callback(event):
        observed.append(row.count)
        if (session.userdata is not data or data.row is not row or
                data.model_fields_set != {"bonus"} or row.model_fields_set != {"count"}):
            session.userdata.other = -1""",
        )
    )
    worker = tmp_path / "agent.py"
    worker.write_text(source)
    key = secrets.token_bytes(32)
    state = None
    for i in range(1, 4):
        result = run_turn(
            worker,
            dict(conversation="model", input="hi", id=str(i), state=state),
            key=key,
        )
        state = result["state"]
        assert state["memory"]["userdata"] == {
            "row": {"count": i, "observed": list(range(1, i + 1))},
            "other": 0,
            "bonus": 0,
        }


def test_shared_model_rebuilt_with_nested_collection_and_handoff():
    from pydantic import BaseModel, Field

    from livetxt.core.state import (
        constructor_bindings,
        restore_model_fields,
        userdata,
        userdata_tag,
    )

    class Line(BaseModel):
        units: int = 0
        label: str = "guest"

    class Order(BaseModel):
        line: Line
        items: list[Line] = Field(default_factory=list)

    key = secrets.token_bytes(32)
    line = Line(units=0)
    previous = Order(line=line, items=[line, Line(label="special")])
    models = []
    context = dict(userdata_tag=userdata_tag(previous, key, models))
    context["model_fields"] = [sorted(m.model_fields_set) for m in models]
    assert context["model_fields"] == [["items", "line"], ["units"], ["label"]]
    item = Line()
    fresh = Order(line=item, items=[item])
    items = fresh.items
    restored = userdata(fresh, userdata(previous))
    restore_model_fields(restored, key, context)
    assert restored is fresh and restored.items is items
    assert restored.line is restored.items[0] is item
    assert restored.model_dump(exclude_unset=True) == previous.model_dump(
        exclude_unset=True
    )
    assert constructor_bindings(Specialist(items), restored, object()) == {
        "items": "field"
    }


class Specialist:
    def __init__(self, items):
        self.items = items


def test_detached_model_fields_rejected():
    import pytest
    from pydantic import BaseModel

    from livetxt.core.state import Unsupported, restore_model_fields, userdata_tag

    class Model(BaseModel):
        value: int = 0

    key = secrets.token_bytes(32)
    shared = Model()
    context = dict(userdata_tag=userdata_tag([shared, shared], key), model_fields=[[]])
    with pytest.raises(Unsupported, match="shared references"):
        restore_model_fields([Model(), Model()], key, context)


def test_masked_or_unserialized_model_values_refused():
    import pytest
    from pydantic import BaseModel, Field, SecretStr

    from livetxt.core.state import Unsupported, userdata_tag

    class Excluded(BaseModel):
        hidden: str = Field(exclude=True)

    class Extra(BaseModel, extra="allow"):
        pass

    class Masked(BaseModel):
        token: SecretStr

    for obj in (
        Excluded(hidden="example"),
        Extra(key="example"),
        Masked(token="example"),
    ):
        with pytest.raises(Unsupported) as exc:
            userdata_tag(obj, secrets.token_bytes(32))
        assert "example" not in str(exc.value)


def test_specialist_shares_restored_model_field_across_handoff(tmp_path):
    worker = tmp_path / "agent.py"
    source = (ROOT / "worker.py").read_text()
    worker.write_text(
        source.replace(
            "@dataclass\nclass Profile:",
            """from pydantic import BaseModel, Field

class Profile(BaseModel):
    visits: list[int] = Field(default_factory=list)""",
        )
        .replace(
            "    def __init__(self):",
            """    def __init__(self, visits: list[int]):
        self.visits = visits""",
            1,
        )
        .replace(
            'await self.session.say("Specialist joined")',
            'self.visits.append(1)\n        await self.session.say("Specialist joined")',
        )
        .replace(
            "return Specialist()", "return Specialist(self.session.userdata.visits)"
        )
        .replace(
            'yield "Account for "',
            """assert self.visits is self.session.userdata.visits
        self.visits.append(len(self.visits) + 1)
        yield f"Visit {len(self.visits)} for " """,
        )
    )
    key = secrets.token_bytes(32)
    req = dict(input="account", id="1", conversation="Anne")
    first = run_turn(worker, req, key=key)
    assert first["state"]["memory"]["agent"].endswith(":Specialist")
    assert first["state"]["memory"]["userdata"]["visits"] == [1]
    second = run_turn(
        worker, dict(req, input="check", id="2", state=first["state"]), key=key
    )
    assert second["messages"] == ["Visit 2 for Anne"]
    assert second["state"]["memory"]["userdata"]["visits"] == [1, 2]
