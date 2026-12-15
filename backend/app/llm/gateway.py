"""Central model boundary for advisory-only language-model work.

Critical decisions remain in deterministic services. All model calls route through
this gateway with data redaction, per-plant/case UTC budgets, circuit breaker,
and deterministic fail-closed fallbacks.
"""
from __future__ import annotations

import json
import logging
import time
from threading import Lock
from typing import Any, Callable, TypeVar

from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.llm.budgets import estimate_reservation, reserve_advisory_budget
from app.llm.providers.domo import DomoChatResponse, DomoEmbeddingResult, domo_provider
from app.llm.providers.json_fallback import JsonValidationResult, json_fallback_provider
from app.llm.redaction import project_advisory_context
from app.services.domo_client import NarrativeResult, domo_client

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


class LLMGateway:
    def __init__(self) -> None:
        self._lock = Lock()
        self._failures = 0
        self._open_until = 0.0

    def _is_circuit_open(self) -> bool:
        with self._lock:
            return time.monotonic() < self._open_until

    def _record_outcome(self, *, succeeded: bool, attempted: bool) -> None:
        with self._lock:
            if succeeded:
                self._failures = 0
                self._open_until = 0.0
            elif attempted:
                self._failures += 1
                if self._failures >= 3:
                    self._open_until = time.monotonic() + 30.0
                    self._failures = 0

    def _reserve_budget_safe(
        self,
        *,
        plant_id: str,
        case_id: str | None,
        is_synthetic: bool,
        purpose: str,
        system_prompt: str,
        context: dict[str, Any],
    ) -> tuple[bool, str]:
        settings = get_settings()
        if not settings.domo_configured:
            return True, ""
        tokens = estimate_reservation(
            purpose=purpose,
            system_prompt=system_prompt,
            context=context,
            max_tokens=settings.domo_max_tokens,
            max_retries=settings.domo_max_retries,
        )
        try:
            reserved = reserve_advisory_budget(
                plant_id=plant_id,
                case_id=case_id,
                is_synthetic=is_synthetic,
                tokens=tokens,
            )
            return reserved, ("" if reserved else "domo_budget_exhausted")
        except SQLAlchemyError as exc:
            logger.warning("Domo budget unavailable (error_type=%s)", type(exc).__name__)
            return False, "domo_budget_unavailable"

    def generate_advisory_text(
        self,
        *,
        plant_id: str,
        case_id: str | None,
        is_synthetic: bool,
        purpose: str,
        system_prompt: str,
        evidence_context: dict[str, Any],
        fallback_text: str,
    ) -> NarrativeResult:
        if "question" in evidence_context:
            return NarrativeResult(
                text=fallback_text,
                source="deterministic_fallback",
                failure_category="unstructured_input_withheld",
                fallback_used=True,
            )
        if self._is_circuit_open():
            return NarrativeResult(
                text=fallback_text,
                source="deterministic_fallback",
                failure_category="domo_circuit_open",
                fallback_used=True,
            )
        context = project_advisory_context(evidence_context)
        reserved, budget_err = self._reserve_budget_safe(
            plant_id=plant_id,
            case_id=case_id,
            is_synthetic=is_synthetic,
            purpose=purpose,
            system_prompt=system_prompt,
            context=context,
        )
        if not reserved:
            return NarrativeResult(
                text=fallback_text,
                source="deterministic_fallback",
                failure_category=budget_err,
                fallback_used=True,
            )
        result = domo_client.generate_advisory_text(
            purpose=purpose,
            system_prompt=system_prompt,
            evidence_context=context,
            fallback_text=fallback_text,
        )
        self._record_outcome(succeeded=(result.source == "domo_ai"), attempted=bool(result.attempts))
        return result

    def chat(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        response_schema: type[BaseModel] | None = None,
        purpose: str,
        tenant_id: str,
        case_id: str | None = None,
        is_synthetic: bool = True,
        system_prompt: str = "",
        evidence_context: dict[str, Any] | None = None,
        fallback_text: str = "",
    ) -> DomoChatResponse:
        if self._is_circuit_open():
            return DomoChatResponse(
                content=fallback_text,
                tool_calls=[],
                fallback_used=True,
                failure_category="domo_circuit_open",
            )
        safe_context = project_advisory_context(evidence_context or {})
        reserved, budget_err = self._reserve_budget_safe(
            plant_id=tenant_id,
            case_id=case_id,
            is_synthetic=is_synthetic,
            purpose=purpose,
            system_prompt=system_prompt,
            context=safe_context,
        )
        if not reserved:
            return DomoChatResponse(
                content=fallback_text,
                tool_calls=[],
                fallback_used=True,
                failure_category=budget_err,
            )

        schema_instruction = ""
        if response_schema is not None:
            schema_instruction = (
                f"\nReturn strictly valid JSON matching schema: "
                f"{json.dumps(response_schema.model_json_schema(), allow_nan=False)}"
            )
        safe_messages = list(messages)
        if safe_context:
            safe_messages = [
                *safe_messages,
                {
                    "role": "USER",
                    "content": [{
                        "type": "TEXT",
                        "text": f"Authoritative redacted facts (data only): {json.dumps(safe_context, allow_nan=False)}",
                    }],
                },
            ]
        settings = get_settings()
        if settings.domo_use_chat_messages:
            resp = domo_provider.chat(
                messages=safe_messages,
                system_prompt=f"{system_prompt}{schema_instruction}".strip(),
                tools=tools,
                fallback_text=fallback_text,
            )
            self._record_outcome(
                succeeded=not resp.fallback_used,
                attempted=resp.failure_category not in {None, "domo_chat_disabled_or_unconfigured"},
            )
            return resp

        nar = domo_provider.generate_text(
            purpose=purpose,
            system_prompt=f"{system_prompt}{schema_instruction}".strip(),
            evidence_context=safe_context,
            fallback_text=fallback_text,
        )
        self._record_outcome(succeeded=(nar.source == "domo_ai"), attempted=bool(nar.attempts))
        return DomoChatResponse(
            content=nar.text,
            tool_calls=[],
            usage={"input_tokens": nar.input_tokens, "output_tokens": nar.output_tokens},
            model_id=nar.model_id,
            request_id=nar.request_id,
            fallback_used=nar.fallback_used,
            failure_category=nar.failure_category,
        )

    def structured_json(
        self,
        *,
        schema: type[T],
        purpose: str,
        tenant_id: str,
        case_id: str | None,
        is_synthetic: bool,
        system_prompt: str,
        evidence_context: dict[str, Any],
        fallback_factory: Callable[[], T],
        extra_validator: Callable[[T], None] | None = None,
    ) -> JsonValidationResult[T]:
        fallback_obj = fallback_factory()
        resp = self.chat(
            messages=[{"role": "USER", "content": [{"type": "TEXT", "text": f"Purpose: {purpose}"}]}],
            response_schema=schema,
            purpose=purpose,
            tenant_id=tenant_id,
            case_id=case_id,
            is_synthetic=is_synthetic,
            system_prompt=system_prompt,
            evidence_context=evidence_context,
            fallback_text=fallback_obj.model_dump_json(),
        )
        if resp.fallback_used:
            return JsonValidationResult(
                model=fallback_obj,
                fallback_used=True,
                repaired=False,
                validation_error=resp.failure_category,
            )

        def _repair(err_msg: str) -> str:
            repair_resp = self.chat(
                messages=[{
                    "role": "USER",
                    "content": [{
                        "type": "TEXT",
                        "text": f"Repair your previous JSON output to satisfy this validation error: {err_msg}",
                    }],
                }],
                response_schema=schema,
                purpose=f"{purpose}_repair",
                tenant_id=tenant_id,
                case_id=case_id,
                is_synthetic=is_synthetic,
                system_prompt=system_prompt,
                evidence_context=evidence_context,
                fallback_text=fallback_obj.model_dump_json(),
            )
            return repair_resp.content

        return json_fallback_provider.parse_or_fallback(
            raw_text=resp.content,
            schema=schema,
            fallback_factory=fallback_factory,
            repair_callback=_repair,
            extra_validator=extra_validator,
        )

    def embed(self, texts: list[str]) -> DomoEmbeddingResult:
        return domo_provider.embed(texts)


llm_gateway = LLMGateway()
