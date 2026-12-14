"""Text intake for the name-confirmation scenario. Other capture stays on voice."""

from dataclasses import dataclass

from livekit.agents import Agent, AgentSession, ToolError, function_tool, inference


@dataclass
class Intake:
    first: str = ""
    last: str = ""
    confirmed: bool = False


class IntakeAgent(Agent):
    def __init__(self):
        super().__init__(
            instructions="Collect names only. For other details refer to the voice channel. Never ask for payment data."
        )

    @function_tool
    async def collect_name(self):
        """Begin collecting first and last name."""
        return Name()


class Name(Agent):
    def __init__(self):
        super().__init__(
            instructions="Ask for first and last name. Use update_name to record them."
        )

    async def on_enter(self):
        await self.session.generate_reply()

    @function_tool
    async def update_name(self, first_name: str, last_name: str):
        """Record both names before asking for confirmation."""
        if not first_name.strip() or not last_name.strip():
            raise ToolError("Both names are required")
        data = self.session.userdata
        data.first, data.last, data.confirmed = (
            first_name.strip(),
            last_name.strip(),
            False,
        )
        return Confirm()


class Confirm(Agent):
    def __init__(self):
        super().__init__(
            instructions="Read back the name and ask for explicit confirmation or correction."
        )

    async def on_enter(self):
        d = self.session.userdata
        await self.session.generate_reply(instructions=f"Confirm {d.first} {d.last}.")

    @function_tool
    async def correct_name(self):
        """Ask for the corrected name."""
        return Name()

    @function_tool
    async def confirm_name(self):
        """Only after the user explicitly confirms."""
        d = self.session.userdata
        d.confirmed = True
        return Done()


class Done(IntakeAgent):
    async def on_enter(self):
        d = self.session.userdata
        await self.session.generate_reply(
            instructions=f"Name captured: {d.first} {d.last}."
        )


async def start(ctx):
    session = AgentSession(userdata=Intake(), llm=inference.LLM("openai/gpt-4.1-mini"))
    await session.start(agent=IntakeAgent())
    await session.generate_reply(instructions="Greet and ask what to capture.")
