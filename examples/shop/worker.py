import json
from livekit.agents import AgentServer, AgentSession
from departments import Router
from departments.models import Cart, Customer

server = AgentServer()


@server.rtc_session()
async def job(ctx):
    await ctx.connect()
    participant = await ctx.wait_for_participant()
    config = json.loads(ctx.room.metadata)
    store = config.get(
        "store", participant.attributes.get("sip.trunkPhoneNumber", "default")
    )
    customer = Customer(participant.identity, Cart())
    session = AgentSession(userdata=customer, llm="openai/gpt-4o-mini")
    await session.start(agent=Router(store), room=ctx.room)


if __name__ == "__main__":
    from livekit.agents import cli

    cli.run_app(server)
