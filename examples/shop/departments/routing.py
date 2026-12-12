from livekit.agents import Agent, function_tool, RunContext


class Router(Agent):
    def __init__(self, store):
        super().__init__(instructions=f"Route enquiries for {store}")
        self.store = store
        self.visits = 0

    async def on_enter(self):
        self.visits += 1
        await self.session.say(f"{self.store} visit {self.visits}")

    @function_tool
    async def order(self, context: RunContext):
        """Start editing the customer's order."""
        from .sales import Ordering

        return Ordering(self, context.userdata.cart)
