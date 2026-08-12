"""LLM wrapper that intercepts calls and returns scripted responses for demo mode.

When contact context has `script_mode: true`, this wrapper checks the latest user message
against the script and returns a hardcoded response instead of calling the real LLM.
Falls back to the real LLM if no script match or script_mode is off.
"""
from __future__ import annotations

from pipecat.services.openai.base_llm import BaseOpenAILLMService
from app.voice.scripted_demo import get_scripted_response


class ScriptedLLMWrapper:
    """
    Wraps the real LLM (Cerebras, Google, etc.) and intercepts calls to check for script mode.

    If the contact is in script mode, it matches the latest user message against predefined
    responses and returns that instead of calling the LLM. No latency, perfect grammar, no tool calls.

    Falls back to the real service for non-scripted calls or if no script match.
    """

    def __init__(self, real_llm: BaseOpenAILLMService, objective: str, context: dict | None = None):
        """
        Args:
            real_llm: The real LLM service (CerebrasLLMService, GoogleLLMService, etc.)
            objective: e.g. OBJECTIVE_PROMO_OFFER
            context: The contact's context dict (may contain script_mode flag)
        """
        # Don't call parent __init__ — we're a wrapper, not a full service
        self.real_llm = real_llm
        self.objective = objective
        self.context = context or {}
        self._tools = []
        self._model = getattr(real_llm, "_model", "scripted-demo")

    @property
    def model(self):
        return self._model

    async def create_completion(
        self,
        messages: list,
        tools: list | None = None,
        tool_choice = None,
        **kwargs,
    ) -> str:
        """
        Intercept LLM calls: if script mode is on, match the user's last message against the
        script and return a hardcoded response. Otherwise, delegate to the real LLM.
        """
        # Extract the latest user message for script matching
        latest_user_msg = None
        for msg in reversed(messages):
            if isinstance(msg, dict) and msg.get("role") == "user":
                latest_user_msg = msg.get("content", "")
                break
            elif hasattr(msg, "role") and msg.role == "user":
                latest_user_msg = getattr(msg, "content", "")
                break

        # Try to get a scripted response
        if latest_user_msg:
            scripted_response = get_scripted_response(self.objective, latest_user_msg, self.context)
            if scripted_response:
                # Return the scripted text as if the LLM produced it
                return scripted_response

        # No script match or not in script mode — fall back to real LLM
        return await self.real_llm.create_completion(
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            **kwargs,
        )

    # Delegate all other methods to the real LLM
    async def push_frame(self, frame):
        return await self.real_llm.push_frame(frame)

    async def _connect(self):
        return await self.real_llm._connect()

    async def _disconnect(self):
        return await self.real_llm._disconnect()

    def set_tools(self, tools):
        self._tools = tools
        return self.real_llm.set_tools(tools)

    def get_tools(self):
        return self.real_llm.get_tools()
