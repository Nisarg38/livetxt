"""Synthetic store desk. No customer records, telephony or outbound delivery."""

from dataclasses import dataclass
import json

from livekit import agents, rtc
from livekit.agents import Agent, AgentSession, RunContext, function_tool

server = agents.AgentServer()
LINES = {"+12025550101": "North", "+12025550102": "South"}


@dataclass
class Visit:
    store: str
    sender: str
    locale: str
    reference: str = ""
    requested: bool = False


class Desk(Agent):
    def __init__(self, store, locale):
        super().__init__(
            instructions=(
                f"You help customers of the {store} store in {locale}. "
                "When asked for a reference always call issue_reference exactly once. "
                "Give the reference verbatim. When asked for a person use request_transfer. "
                "A transfer is only a request. Never claim someone has been connected."
            )
        )

    @function_tool
    async def issue_reference(self, context: RunContext[Visit]) -> str:
        """Issue or retrieve the current customer's store reference."""
        visit = context.userdata
        if not visit.reference:
            visit.reference = f"{visit.store}-4826"
        return visit.reference

    @function_tool
    async def request_transfer(self, context: RunContext[Visit]) -> str:
        """Request human follow-up at the current store. Does not connect a call."""
        visit = context.userdata
        if not visit.requested:
            visit.requested = True
            room = agents.get_job_context().room
            await room.local_participant.set_attributes(
                {"handoff.request": visit.store}
            )
        return f"Follow-up requested for {visit.reference}. A human has not joined."


@server.rtc_session()
async def handle(ctx: agents.JobContext):
    await ctx.connect()
    await ctx.wait_for_participant()
    callers = [
        p
        for p in ctx.room.remote_participants.values()
        if p.kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP
    ]
    if len(callers) != 1:
        raise ValueError("Expected exactly one inbound line")
    attrs = callers[0].attributes
    store = LINES[attrs["sip.trunkPhoneNumber"]]
    config = json.loads(ctx.job.metadata)
    visit = Visit(store, attrs["sip.phoneNumber"], config.get("locale", "English"))
    session = AgentSession(userdata=visit, llm="openai/gpt-4o-mini")
    await session.start(agent=Desk(store, visit.locale), room=ctx.room)


if __name__ == "__main__":
    agents.cli.run_app(server)
