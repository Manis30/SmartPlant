"""Strict JSON-schema validation with bounded one-attempt repair and deterministic fallback."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Generic, TypeVar

from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)


@dataclass(frozen=True)
class JsonValidationResult(Generic[T]):
    model: T
    fallback_used: bool
    repaired: bool
    validation_error: str | None = None
    provider_used: str = "deterministic_fallback"
    model_id: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: float = 0.0


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    decoder = json.JSONDecoder()
    start = raw_text.find("{")
    if start < 0:
        raise ValueError("json_object_not_found")
    obj, _ = decoder.raw_decode(raw_text[start:])
    if not isinstance(obj, dict):
        raise ValueError("json_top_level_must_be_object")
    return obj


class JsonFallbackProvider:
    """Validates candidate model JSON output against a strict Pydantic schema with max 1 repair retry."""

    def parse_or_fallback(
        self,
        *,
        raw_text: str,
        schema: type[T],
        fallback_factory: Callable[[], T],
        repair_callback: Callable[[str], str] | None = None,
        extra_validator: Callable[[T], None] | None = None,
    ) -> JsonValidationResult[T]:
        def _validate(text: str) -> T:
            parsed = _extract_json_object(text)
            model = schema.model_validate(parsed, strict=False)
            if extra_validator is not None:
                extra_validator(model)
            return model

        try:
            return JsonValidationResult(model=_validate(raw_text), fallback_used=False, repaired=False)
        except (ValueError, ValidationError) as first_err:
            err_msg = f"{type(first_err).__name__}: {first_err}"[:300]
            if repair_callback is not None:
                try:
                    repaired_text = repair_callback(err_msg)
                    return JsonValidationResult(
                        model=_validate(repaired_text),
                        fallback_used=False,
                        repaired=True,
                        validation_error=err_msg,
                    )
                except (ValueError, ValidationError) as second_err:
                    err_msg = f"{type(second_err).__name__}: {second_err}"[:300]
            return JsonValidationResult(
                model=fallback_factory(),
                fallback_used=True,
                repaired=False,
                validation_error=err_msg,
            )


json_fallback_provider = JsonFallbackProvider()
