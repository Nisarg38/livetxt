"""Shared intake stages for the upstream simulation. No raw payment credentials."""

from dataclasses import dataclass, field
from datetime import date, time
from livekit.agents import Agent, ToolError, function_tool


@dataclass
class Intake:
    first: str = ""
    last: str = ""
    kind: str = ""
    pending: str = ""
    confirmed: bool = False
    captured: dict[str, str] = field(default_factory=dict)


class DataCaptureAgent(Agent):
    def __init__(self):
        super().__init__(
            instructions="Collect only the offered detail using its collect tool. Support name, email, phone, address, birth date and simulated card references. Never request card numbers or security codes."
        )

    async def on_enter(self):
        d = self.session.userdata
        message = (
            f"Confirm completion for {d.kind}: {d.captured[d.kind]}. Ask what else is needed."
            if d.confirmed
            else "Greet the user and ask which detail they want to provide."
        )
        await self.session.generate_reply(instructions=message)

    @function_tool
    async def collect_name(self):
        """Collect first and last name."""
        return Name()

    @function_tool
    async def collect_email(self):
        """Collect an email address."""
        return Email()

    @function_tool
    async def collect_address(self):
        """Collect a mailing address."""
        return Address()

    @function_tool
    async def collect_phone_number(self):
        """Collect a phone number."""
        return Phone()

    @function_tool
    async def collect_date_of_birth(self):
        """Collect birth date and optional time."""
        return Birth()

    @function_tool
    async def collect_credit_card(self):
        """Use a simulated payment reference only. Never accept card credentials."""
        return Card()


class Collect(Agent):
    kind = ""

    def __init__(self):
        super().__init__(
            instructions=f"Ask for {self.kind} and use the update tool. Never request a card number or security code."
        )

    async def on_enter(self):
        d = self.session.userdata
        d.kind = self.kind
        d.confirmed = False
        d.pending = ""
        await self.session.generate_reply()

    def propose(self, value):
        if not value.strip():
            raise ToolError("A value is required")
        self.session.userdata.pending = value.strip()
        return Confirm()


class Name(Collect):
    kind = "name"

    @function_tool
    async def update_name(self, first_name: str, last_name: str):
        """Propose both names."""
        if not first_name.strip() or not last_name.strip():
            raise ToolError("Both names are required")
        d = self.session.userdata
        d.first, d.last = first_name.strip(), last_name.strip()
        return self.propose(d.first + " " + d.last)


class Email(Collect):
    kind = "email"

    @function_tool
    async def update_email_address(self, email: str):
        """Propose an email."""
        if email.count("@") != 1 or not all(email.split("@")):
            raise ToolError("Invalid email")
        return self.propose(email)


class Phone(Collect):
    kind = "phone number"

    @function_tool
    async def update_phone_number(self, phone_number: str):
        """Propose a phone number."""
        if not 7 <= sum(c.isdigit() for c in phone_number) <= 15:
            raise ToolError("Invalid number")
        return self.propose(phone_number)


class Address(Collect):
    kind = "mailing address"

    @function_tool
    async def update_address(self, address: str):
        """Propose a mailing address."""
        return self.propose(address)


class Birth(Collect):
    kind = "date of birth"

    @function_tool
    async def update_date_of_birth(self, day: str, clock: str = ""):
        """Propose an ISO date and optional HH:MM birth time."""
        try:
            value = date.fromisoformat(day).isoformat()
            if clock:
                value += " at " + time.fromisoformat(clock).strftime("%H:%M")
        except ValueError:
            raise ToolError("Invalid date or time") from None
        return self.propose(value)


class Card(Collect):
    kind = "simulated card reference"

    @function_tool
    async def update_card_reference(self, reference: str):
        """Use only a synthetic test reference like test_blue."""
        if not reference.startswith("test_") or not reference[5:].isalpha():
            raise ToolError("Use a synthetic reference")
        return self.propose(reference)


class Confirm(Agent):
    def __init__(self):
        super().__init__(
            instructions="Read back the proposed value. Ask for confirmation. Use confirm_name for a name, confirm_detail otherwise. Offer correction."
        )

    async def on_enter(self):
        d = self.session.userdata
        await self.session.generate_reply(
            instructions=f"Confirm the {d.kind}: {d.pending}"
        )

    @function_tool
    async def correct_detail(self):
        """Ask for the corrected value."""
        return next(
            stage
            for stage in (Name, Email, Address, Phone, Birth, Card)
            if stage.kind == self.session.userdata.kind
        )()

    @function_tool
    async def confirm_name(self):
        """Only after explicit name confirmation."""
        if self.session.userdata.kind != "name":
            raise ToolError("Confirm the active detail")
        return self.finish()

    @function_tool
    async def confirm_detail(self):
        """Only after explicit confirmation of the current detail."""
        return self.finish()

    def finish(self):
        d = self.session.userdata
        d.captured[d.kind] = d.pending
        d.confirmed = True
        d.pending = ""
        return DataCaptureAgent()
