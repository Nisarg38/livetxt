"""Shared email and booking stages inserted into the pinned front desk."""

from dataclasses import dataclass, field
import datetime
from livekit.agents import Agent, RunContext, ToolError, function_tool
from calendar_api import AvailableSlot, SlotUnavailableError


@dataclass
class Userdata:
    available: dict[str, str] = field(default_factory=dict)
    durations: dict[str, int] = field(default_factory=dict)
    selected: str = ""
    email: str = ""
    bookings: dict[str, str] = field(default_factory=dict)
    slot_unavailable_count: int = 0
    notice: str = ""


class Email(Agent):
    def __init__(self):
        super().__init__(
            instructions="Ask for the attendee email address and call update_email_address."
        )

    async def on_enter(self):
        await self.session.generate_reply()

    @function_tool
    async def update_email_address(self, email: str):
        """Propose the attendee email for confirmation."""
        if email.count("@") != 1 or not all(email.split("@")):
            raise ToolError("Provide a valid email")
        self.session.userdata.email = email
        return VerifyEmail()


class VerifyEmail(Agent):
    def __init__(self):
        super().__init__(
            instructions="Confirm or correct the attendee email before booking."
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
    async def confirm_email_address(self, ctx: RunContext[Userdata]):
        """Book only after explicit confirmation."""
        d = ctx.userdata
        if ctx.speech_handle.interrupted:
            return None
        ctx.disallow_interruptions()
        slot = AvailableSlot(
            datetime.datetime.fromisoformat(d.available[d.selected]),
            d.durations[d.selected],
        )
        cal = self.session.calendar
        try:
            await cal.schedule_appointment(
                start_time=slot.start_time, attendee_email=d.email
            )
        except SlotUnavailableError:
            d.slot_unavailable_count += 1
            d.notice = "The selected slot is no longer available. Offer another time."
        else:
            d.bookings[d.selected] = d.email
            d.notice = f"Confirm the appointment at {slot.start_time.isoformat()}."
            if self.session.ui is not None:
                self.session.ui.appointment_booked(slot, cal.tz)
        del d.available[d.selected], d.durations[d.selected]
        d.email = d.selected = ""
        return FrontDeskAgent()  # noqa: F821 - provided by the host worker
