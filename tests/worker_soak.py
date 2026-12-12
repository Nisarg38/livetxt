"""Optional local workerd load test with deterministic inference and no provider calls."""

import json
from concurrent.futures import ThreadPoolExecutor
from time import monotonic

from test_boundaries import http_post, run_workerd_agent

src = """
from dataclasses import dataclass
from livekit.agents import Agent,AgentSession,RunContext,WorkerOptions,cli,function_tool

@dataclass
class Bag:
    total:int=0

class Shop(Agent):
    @function_tool
    async def add(self,ctx:RunContext[Bag],qty:int)->str:
        ctx.userdata.total+=qty
        return str(ctx.userdata.total)

async def entrypoint(ctx):
    await AgentSession(userdata=Bag(),llm="openai/gpt-4o-mini").start(agent=Shop(instructions="help"))
if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))
"""


def main():
    with run_workerd_agent(src, True) as url:
        import functools

        def exercise(n, turns):
            state = None
            for i in range(turns):
                data = {
                    "conversation": str(n),
                    "id": str(i),
                    "state": state,
                    "input": "order",
                    "model_frames": [{"name": "add", "args": {"qty": n}}, "ok"],
                }
                _, _, body = http_post(url + "/v1/run", data)
                result = json.loads(body)
                state = result["state"]
                assert state["mode"] == "snapshot" and state["userdata"][
                    "total"
                ] == n * (i + 1)
                if i % 20 == 0:
                    _, _, retry = http_post(url + "/v1/run", dict(data, state=state))
                    dup = json.loads(retry)
                    assert (
                        dup["duplicate"]
                        and dup["state"] == state
                        and not dup["messages"]
                        and not dup["events"]
                    )
            return len(json.dumps(state))

        start = monotonic()
        with ThreadPoolExecutor(max_workers=10) as pool:
            list(pool.map(functools.partial(exercise, turns=10), range(1, 41)))
        print(
            "40 identities, 10 turns + 1 duplicate each, 10 concurrent callers, elapsed",
            round(monotonic() - start, 1),
            flush=True,
        )
        print(
            "long conversation, 200 turns + 10 duplicate retries, final JSON chars",
            exercise(41, 200),
        )


if __name__ == "__main__":
    main()
