"""Cerebras LLM primary, with a Sarvam LLM fallback.

If Cerebras times out or errors on a turn, we retry that SAME turn on Sarvam's OpenAI-compatible
chat endpoint so the caller hears a reply instead of dead air. Sarvam's LLMs are slower (~5s), so
this is a safety net — not the primary path. Only the API call is swapped; messages/tools are reused.
"""
from __future__ import annotations

import asyncio

from loguru import logger
from openai import AsyncOpenAI

from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.services.cerebras.llm import CerebrasLLMService
from pipecat.services.settings import assert_given


class CerebrasSarvamFallbackLLM(CerebrasLLMService):
    """Cerebras with a Sarvam LLM fallback on timeout/error."""

    def __init__(self, *, fallback_api_key: str, fallback_base_url: str, fallback_model: str, **kwargs):
        super().__init__(**kwargs)
        self._fb_client = AsyncOpenAI(api_key=fallback_api_key, base_url=fallback_base_url)
        self._fb_model = fallback_model

    async def get_chat_completions(self, context: LLMContext):  # noqa: D102 (overrides base)
        adapter = self.get_llm_adapter()
        params_from_context = adapter.get_llm_invocation_params(
            context,
            system_instruction=assert_given(self._settings.system_instruction),
            convert_developer_to_user=not self.supports_developer_role,
        )
        params = self.build_chat_completion_params(params_from_context)

        # Primary: Cerebras, capped by the retry timeout so a stall becomes a fast failover.
        try:
            return await asyncio.wait_for(
                self._client.chat.completions.create(**params),
                timeout=self._retry_timeout_secs,
            )
        except Exception as e:  # noqa: BLE001 — timeout OR any API error -> fail over to Sarvam
            logger.warning(
                f"{self}: primary Cerebras failed [{type(e).__name__}] — falling back to Sarvam LLM {self._fb_model}"
            )

        # Fallback: same messages/tools, Sarvam model + endpoint.
        fb = dict(params)
        fb["model"] = self._fb_model
        fb.pop("seed", None)  # Sarvam may reject it
        # Sarvam-105b is a REASONING model: it spends tokens on hidden reasoning (returned in a
        # separate reasoning_content field, so it's never spoken) before the answer. The tight
        # Cerebras cap (~90) would starve it and return EMPTY content — so give it real headroom.
        fb.pop("max_completion_tokens", None)  # Sarvam uses max_tokens
        fb["max_tokens"] = 400
        try:
            return await self._fb_client.chat.completions.create(**fb)
        except Exception as e2:  # noqa: BLE001
            logger.error(f"{self}: Sarvam fallback also failed [{type(e2).__name__}]: {e2}")
            raise
