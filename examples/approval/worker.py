from dataclasses import dataclass
from livekit.agents import (
    Agent,
    AgentSession,
    AgentTask,
    JobContext,
    RunContext,
    WorkerOptions,
    cli,
    function_tool,
)


@dataclass
class Order:
    quantity: int = 0
    confirmed: int = 0


class Confirm(AgentTask[bool]):
    def __init__(self, quantity: int):
        super().__init__(
            instructions="Ask the customer to confirm the requested quantity."
        )
        self.quantity = quantity

    async def on_enter(self):
        await self.session.say(f"Confirm {self.quantity}?")

    @function_tool
    async def answer(self, yes: bool):
        """Submit confirmation."""
        self.complete(yes)


class Quantity(AgentTask[int]):
    def __init__(self):
        super().__init__(instructions="Ask for the quantity")

    async def on_enter(self):
        await self.session.say("How many?")

    @function_tool
    async def choose(self, quantity: int):
        """Select quantity."""
        approved = await Confirm(quantity)
        self.complete(quantity if approved else 0)


class Shop(Agent):
    def __init__(self):
        super().__init__(instructions="Take orders")

    @function_tool
    async def order(self, context: RunContext[Order]) -> str:
        """Take a new order."""
        quantity = await Quantity()
        context.userdata.quantity += quantity
        context.userdata.confirmed += int(quantity > 0)
        return f"Total {context.userdata.quantity}"


async def entrypoint(ctx: JobContext):
    session = AgentSession(userdata=Order(), llm="openai/gpt-4o-mini")
    await session.start(agent=Shop(), room=ctx.room)


if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
