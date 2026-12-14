"""Reproduce the two reviewed prompt-only candidates from the pinned archive."""

import hashlib

import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
HASHES = {
    "frontdesk": "d51515944bc46b11d2a3ab8eafde90d375a5ab410499f5893e76ab33fdadf270",
    "data_capture_sim": "4535b391db184a5d4a3fb524974803016597e7b22b03800a67f636ff25ffe2e5",
}


def frontdesk(s, stages):
    # Retain the upstream desk prompt, listing, providers and lifecycle.
    s = s.replace(
        "import simulation\n",
        'if os.getenv("LIVETXT_CHANNEL") != "text":\n    import simulation\n',
    ).replace(
        "from ui_view import UIView",
        'if os.getenv("LIVETXT_CHANNEL") != "text":\n    from ui_view import UIView',
    )
    a = s.index("@dataclass\nclass Userdata")
    b = s.index("logger =", a)
    s = (
        s[:a]
        + stages[stages.index("@dataclass") :].replace(
            "class Userdata:",
            "class Userdata:\n    inventory: dict[str,int]=field(default_factory=dict)",
        )
        + "\n\n"
        + s[b:]
    )
    s = s.replace(
        "from dataclasses import dataclass", "from dataclasses import dataclass, field"
    )
    a = s.index("    def __init__(", s.index("class FrontDeskAgent"))
    b = s.index("        super().__init__(", a)
    s = (
        s[:a]
        + """    def __init__(self):
        self.tz = ZoneInfo("UTC")
"""
        + s[b:]
    )
    a = s.index("        self._slots_map:")
    b = s.index("        hour =", a)
    s = (
        s[:a]
        + """    async def on_enter(self) -> None:
        d = self.session.userdata
        if d.notice:
            notice,d.notice=d.notice,""
            await self.session.generate_reply(instructions=notice)
            return
        cal=self.session.calendar
        if isinstance(cal,FakeCalendar):
            now=cal.now()
            slots=await cal.list_available_slots(start_time=now,end_time=now+datetime.timedelta(days=90))
            d.inventory={slot.start_time.isoformat():slot.duration_min for slot in slots}
"""
        + s[b:]
    )
    s = s.replace("self._now()", "self.session.calendar.now()")
    a = s.index("    async def schedule_appointment(")
    b = s.index("    @function_tool\n    async def list_available_slots", a)
    s = (
        s[:a]
        + '''    async def schedule_appointment(self, ctx: RunContext[Userdata], slot_id: str):
        """Select an offered slot and ask for the attendee email."""
        if slot_id not in ctx.userdata.available:
            raise ToolError("Choose a listed slot")
        ctx.userdata.selected=slot_id
        return Email()

'''
        + s[b:]
    )
    s = s.replace(
        "ctx.userdata.cal.list_available_slots",
        "self.session.calendar.list_available_slots",
    ).replace(
        "self._slots_map[slot.unique_hash] = slot",
        """ctx.userdata.available[slot.unique_hash] = slot.start_time.isoformat()
            ctx.userdata.durations[slot.unique_hash] = slot.duration_min""",
    )
    s = (
        s.replace("ctx.userdata.ui", "self.session.ui")
        .replace("primary_session.userdata.cal", "primary_session.calendar")
        .replace(
            "if userdata.cal.scheduled_appointments:",
            "if ctx.primary_session.calendar.scheduled_appointments:",
        )
    )
    s = s.replace(
        "userdata = Userdata(cal=cal, ui=UIView(ctx))", "userdata = Userdata()"
    )
    s = s.replace(
        "    idle_task:",
        """    session.calendar=cal
    session.ui=None
    if os.getenv("LIVETXT_CHANNEL") != "text":
        session.ui=UIView(ctx)

    idle_task:""",
    )
    s = s.replace(
        "    mock_tools(FrontDeskAgent, tool_mocks, session=session)",
        "    if tool_mocks:\n        mock_tools(FrontDeskAgent, tool_mocks, session=session)",
    )
    s = s.replace(
        "FrontDeskAgent(timezone=timezone, now=cal.now), room=ctx.room)",
        """FrontDeskAgent(), room=ctx.room)
    if isinstance(cal,FakeCalendar) and not ctx.simulation_context():
        slots=[AvailableSlot(datetime.datetime.fromisoformat(start),duration)
               for start,duration in session.userdata.inventory.items()]
        session.calendar=FakeCalendar(timezone=timezone,slots=[slot for slot in slots if slot.unique_hash not in session.userdata.bookings])""",
    )
    return s


def prepare(source, dst):
    for name, digest in HASHES.items():
        file = source / name / "agent.py"
        if hashlib.sha256(file.read_bytes()).hexdigest() != digest:
            raise ValueError("Use the pinned examples")
        root = dst / name
        root.mkdir(parents=True)
        s = file.read_text()
        stages = (HERE / (name + ".py")).read_text()
        if name == "frontdesk":
            s = frontdesk(s, stages)
        else:
            s = (
                s[: s.index("# Simulation harness")]
                + stages
                + "\n\n"
                + s[s.index("server = AgentServer()") :]
            )
            s = s.replace(
                "session = AgentSession(",
                "session = AgentSession(\n        userdata=Intake(),",
            )
        (root / "agent.py").write_text(s)


if __name__ == "__main__":
    prepare(Path(sys.argv[1]), Path(sys.argv[2]))
