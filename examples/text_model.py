"""Server-configured text provider for workers that construct inference.LLM."""

import os

from livekit.plugins import openai
from livekit.agents import APIConnectOptions


class TextModel(openai.LLM):
    def chat(self, **kwargs):
        kwargs["conn_options"] = APIConnectOptions(timeout=75, max_retry=0)
        return super().chat(**kwargs)


def create_model(*args, **kwargs):
    return TextModel(
        model=os.environ["OPENAI_MODEL"],
        api_key=os.environ["OPENAI_API_KEY"],
        base_url=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        temperature=0,
        parallel_tool_calls=False,
    )
