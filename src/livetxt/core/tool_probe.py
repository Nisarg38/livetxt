"""Standalone, side-effect-free tool for testing a real text endpoint."""

import secrets

from livekit import agents


class Probe(agents.Agent):
    def __init__(self):
        super().__init__(
            instructions="Use the lookup tool once. Answer with its returned code."
        )

    @agents.function_tool
    async def lookup(self, product: str) -> str:
        """Look up the product code by product name."""
        return secrets.token_hex(4)
