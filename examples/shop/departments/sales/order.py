from livekit.agents import Agent, RunContext, function_tool
from ..models import Cart


class Ordering(Agent):
    def __init__(self, parent, cart: Cart):
        super().__init__(instructions="Edit the order")
        self.parent = parent
        self.cart = cart
        self.edits = 0

    async def on_enter(self):
        await self.session.say(f"Ordering at {self.parent.store}")

    @function_tool
    async def add(self, context: RunContext, quantity: int) -> str:
        """Add units to the shared cart."""
        if context.userdata.cart is not self.cart:
            raise RuntimeError("Lost shared cart")
        self.edits += 1
        self.cart.quantity += quantity
        await self.update_instructions(f"Review {self.cart.quantity} items")
        return f"{self.parent.store}: {self.cart.quantity} in {self.edits} edits"

    @function_tool
    async def back(self):
        """Return to the previous agent."""
        return self.parent
