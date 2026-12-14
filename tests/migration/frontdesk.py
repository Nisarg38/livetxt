"""Synthetic front desk only. No shared calendar credentials."""

import datetime as dt
import os
from dataclasses import dataclass, field

from calendar_api import AvailableSlot, FakeCalendar
from livekit.agents import Agent, AgentSession, ToolError, function_tool, inference


@dataclass
class DeskData:
    available: dict[str, str] = field(default_factory=dict)
    selected: str = ""
    email: str = ""
    bookings: dict[str, str] = field(default_factory=dict)


class Desk(Agent):
    async def on_enter(self):
        data = self.session.userdata
        cal = FakeCalendar(timezone="UTC")
        now = cal.now()
        slots = await cal.list_available_slots(
            start_time=now, end_time=now + dt.timedelta(days=14)
        )
        data.available = {s.unique_hash: s.start_time.isoformat() for s in slots}

    def __init__(self):
        super().__init__(
            instructions="Offer available times and ask the user to select one. This is a simulation."
        )

    @function_tool
    async def list_available_slots(self, range: str = "default"):
        """Show available slot IDs and UTC times."""
        return self.session.userdata.available

    @function_tool
    async def schedule_appointment(self, slot_id: str):
        """Continue only with an offered slot."""
        d = self.session.userdata
        if slot_id not in d.available:
            raise ToolError("Choose an available slot")
        d.selected = slot_id
        return Email()


class Email(Agent):
    def __init__(self):
        super().__init__(
            instructions="Ask for the attendee email address and call update_email_address."
        )

    async def on_enter(self):
        await self.session.generate_reply()

    @function_tool
    async def update_email_address(self, email: str):
        """Book the selected time on the synthetic calendar."""
        d = self.session.userdata
        if email.count("@") != 1 or not all(email.split("@")):
            raise ToolError("Provide a valid email")
        d.email = email
        return VerifyEmail()


class VerifyEmail(Agent):
    def __init__(self):
        super().__init__(
            instructions="Ask the user to confirm or correct the address before booking."
        )

    async def on_enter(self):
        await self.session.generate_reply(
            instructions=f"Confirm {self.session.userdata.email}."
        )

    @function_tool
    async def correct_email(self):
        """Ask for another address."""
        return Email()

    @function_tool
    async def confirm_email_address(self):
        """Only book after explicit confirmation."""
        d = self.session.userdata
        email = d.email
        slot = AvailableSlot(dt.datetime.fromisoformat(d.available[d.selected]), 30)
        cal = FakeCalendar(timezone="UTC", slots=[slot])
        await cal.schedule_appointment(start_time=slot.start_time, attendee_email=email)
        d.bookings[d.selected] = cal.scheduled_appointments[0].attendee_email
        del d.available[d.selected]
        d.selected = d.email = ""
        return Booked()


class Booked(Desk):
    async def on_enter(self):
        await self.session.generate_reply(instructions="Confirm the simulated booking.")


async def start(ctx):
    if os.getenv("CAL_API_KEY"):
        raise ValueError("Only the synthetic calendar is supported")
    session = AgentSession(
        userdata=DeskData(), llm=inference.LLM("google/gemma-4-31b-it")
    )
    await session.start(agent=Desk())
    await session.generate_reply(instructions="Welcome the visitor.")
