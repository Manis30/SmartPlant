"""LangChain Core BaseChatModel wrapper delegating all calls through SmartPlant's LLMGateway."""
from __future__ import annotations

from typing import Any, Callable, Sequence

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import Field

from app.llm.gateway import llm_gateway


class DomoChatModel(BaseChatModel):
    """Advisory LangChain chat model routed strictly through LLMGateway with redaction and budgets."""

    tenant_id: str = Field(...)
    case_id: str | None = Field(default=None)
    is_synthetic: bool = Field(default=True)
    purpose: str = Field(default="langchain_advisory")
    bound_tools: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "smartplant-domo-gateway"

    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Callable[..., Any] | BaseTool],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> "DomoChatModel":
        converted: list[dict[str, Any]] = []
        for tool in tools:
            spec = convert_to_openai_tool(tool) if not isinstance(tool, dict) else dict(tool)
            fn = spec.get("function", spec)
            converted.append({
                "name": str(fn.get("name", "tool")),
                "description": str(fn.get("description", "")),
                "inputSchema": fn.get("parameters", {"type": "object", "properties": {}}),
            })
        return DomoChatModel(
            tenant_id=self.tenant_id,
            case_id=self.case_id,
            is_synthetic=self.is_synthetic,
            purpose=self.purpose,
            bound_tools=converted,
        )

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        system_chunks: list[str] = []
        formatted: list[dict[str, Any]] = []
        for msg in messages:
            text = msg.text() if hasattr(msg, "text") else str(msg.content)
            if msg.type == "system":
                system_chunks.append(text)
            else:
                role = "ASSISTANT" if msg.type == "ai" else "USER"
                formatted.append({"role": role, "content": [{"type": "TEXT", "text": text[:4000]}]})

        resp = llm_gateway.chat(
            messages=formatted,
            tools=self.bound_tools or None,
            purpose=self.purpose,
            tenant_id=self.tenant_id,
            case_id=self.case_id,
            is_synthetic=self.is_synthetic,
            system_prompt="\n".join(system_chunks),
            fallback_text="Deterministic fallback active; Domo gateway unavailable.",
        )
        tool_calls = [
            {
                "id": call.get("id") or f"call_{idx}",
                "name": call.get("name", ""),
                "args": call.get("input", {}),
                "type": "tool_call",
            }
            for idx, call in enumerate(resp.tool_calls)
            if call.get("name")
        ]
        ai_msg = AIMessage(
            content=resp.content,
            tool_calls=tool_calls,
            response_metadata={
                "model_id": resp.model_id,
                "request_id": resp.request_id,
                "fallback_used": resp.fallback_used,
                "failure_category": resp.failure_category,
                "latency_ms": resp.latency_ms,
            },
        )
        return ChatResult(generations=[ChatGeneration(message=ai_msg)])
