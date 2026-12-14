"""Start a shared Agent without dispatching the voice worker."""

import inspect
import os

from livetxt import enter_context

from .state import Unsupported


def text_model(*, tools=True):
    """LiveKit inference by default, or an explicitly configured chat endpoint."""
    if not os.getenv("LIVETXT_OPENAI_BASE_URL"):
        return os.getenv("LIVETXT_MODEL", "openai/gpt-4.1-mini")
    from livekit.plugins import openai

    if not os.getenv("LIVETXT_MODEL") or not os.getenv("LIVETXT_MODEL_KEY"):
        raise Unsupported(
            "Set LIVETXT_MODEL and LIVETXT_MODEL_KEY for the configured endpoint"
        )
    return openai.LLM(
        model=os.environ["LIVETXT_MODEL"],
        base_url=os.environ["LIVETXT_OPENAI_BASE_URL"],
        api_key=os.environ["LIVETXT_MODEL_KEY"],
        **({"tool_choice": "auto", "parallel_tool_calls": False} if tools else {}),
    )


async def start_agent(factory, ctx, *, probe=False):
    """Accept an Agent, (Agent, userdata), or a preconfigured (Agent, AgentSession)."""
    from livekit import agents

    if not callable(factory):
        raise Unsupported("Select a top-level Agent class or callable factory")
    signature = inspect.signature(factory)
    kwargs = {k: ctx for k in ("ctx", "job_context") if k in signature.parameters}
    try:
        signature.bind(**kwargs)
    except TypeError as exc:
        raise Unsupported(
            f"Factory needs application dependencies ({exc}). Supply them in a build(ctx) function."
        ) from exc
    value = factory(**kwargs)
    if inspect.isawaitable(value):
        value = await value
    if hasattr(value, "__aenter__"):
        value = await enter_context(value)
    agent, data = (
        value if isinstance(value, tuple) and len(value) == 2 else (value, None)
    )
    if not isinstance(agent, agents.Agent):
        raise Unsupported(
            "Factory must return an Agent or (Agent, userdata or AgentSession)"
        )
    if isinstance(data, agents.AgentSession):
        session = data
    else:
        options = {}
        if not probe and os.getenv("LIVETXT_OPENAI_BASE_URL"):
            # Local endpoints can take longer than the SDK's first-chunk deadline.
            # Bound the attempt inside the overall turn timeout, without resubmitting.
            options["conn_options"] = agents.SessionConnectOptions(
                llm_conn_options=agents.APIConnectOptions(timeout=60, max_retry=0)
            )
        model = "openai/gpt-4.1-mini" if probe else text_model(tools=bool(agent.tools))
        session = agents.AgentSession(llm=model, userdata=data, **options)
    await session.start(agent=agent)
