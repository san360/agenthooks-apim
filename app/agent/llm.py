"""Model client: the Foundry model deployment via chat completions with Entra auth."""

from __future__ import annotations

import json
from functools import lru_cache

from app.config import settings


class AzureLLM:
    def __init__(self):
        from openai import AsyncAzureOpenAI

        from app.azure_auth import cognitive_token

        if not settings.openai_endpoint:
            raise RuntimeError("AZURE_OPENAI_ENDPOINT is not configured (run azd up, then scripts/write-env)")
        self.client = AsyncAzureOpenAI(
            azure_endpoint=settings.openai_endpoint,
            azure_ad_token_provider=cognitive_token,
            api_version="2024-10-21",
        )
        self.model = settings.model_deployment

    async def chat(self, messages: list[dict], tools: list[dict] | None, json_mode: bool = False) -> dict:
        kw = {"model": self.model, "messages": messages, "temperature": 0}
        if tools:
            kw["tools"] = tools
        if json_mode:
            kw["response_format"] = {"type": "json_object"}
        r = await self.client.chat.completions.create(**kw)
        m = r.choices[0].message
        calls = []
        for tc in m.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {"_raw": tc.function.arguments}
            calls.append({"id": tc.id, "name": tc.function.name, "args": args})
        usage = r.usage.model_dump() if r.usage else {}
        return {"content": m.content or "", "tool_calls": calls, "usage": usage, "request_id": r.id}


@lru_cache(maxsize=1)
def get_llm() -> AzureLLM:
    return AzureLLM()


def model_id() -> str:
    return settings.model_deployment
