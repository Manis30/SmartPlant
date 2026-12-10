from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.config import get_settings

logger = logging.getLogger("smartplant.domo")


def _parse_model_info(model_id: str | None) -> tuple[str | None, str | None]:
    if not model_id:
        return None, None
    provider = "domo_ai"
    if ":" in model_id:
        provider = f"domo_ai:{model_id.rsplit(':', 1)[-1]}"
    m = re.search(r"(v\d+(?:\.\d+)*)", model_id)
    version = m.group(1) if m else None
    return provider, version


@dataclass
class NarrativeResult:
    text: str
    source: str  # "domo_ai" | "deterministic_fallback"
    model_id: str | None = None
    model_provider: str | None = None
    model_version: str | None = None
    request_id: str | None = None
    error: str | None = None
    failure_category: str | None = None
    attempts: int = 0
    fallback_used: bool = False


class DomoAIClient:
    """
    Bounded client for Domo AI Service Layer text generation.

    Advisory-only:
    - Never decides alarm state, authoritative calculations, eligibility, approval, or equipment control.
    - Never logs or exposes DOMO_DEVELOPER_TOKEN.
    - Never sends camera images, personal contact details, or unnecessary employee data.
    - Falls back cleanly to deterministic evidence-grounded text on outage or missing config.
    """

    def generate_advisory_text(
        self,
        *,
        purpose: str,
        system_prompt: str,
        evidence_context: dict[str, Any],
        fallback_text: str,
    ) -> NarrativeResult:
        settings = get_settings()
        if not settings.domo_configured:
            return NarrativeResult(
                text=fallback_text,
                source="deterministic_fallback",
                error="Domo AI credentials not configured; using deterministic fallback.",
                failure_category="domo_not_configured",
                attempts=0,
                fallback_used=True,
            )

        url = settings.domo_instance_url.rstrip("/") + "/api/ai/v1/text/generation"
        headers = {
            "X-DOMO-Developer-Token": settings.domo_developer_token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        # Strip any sensitive keys defensively before building prompt
        safe_context = {
            k: v
            for k, v in evidence_context.items()
            if k not in {"phone", "email", "address", "image", "frame", "rtsp", "token", "secret", "password", "gender"}
        }
        prompt = (
            f"Purpose: {purpose}\n"
            f"All numbers and statuses below are authoritative SmartPlant system outputs; respect the supplied synthetic/live provenance. "
            f"Do not invent metrics or approve actions.\n"
            f"Context: {safe_context}"
        )
        payload = {
            "input": prompt,
            "system": system_prompt,
            "model": settings.domo_model,
            "modelConfiguration": {
                "temperature": 0.1,
                "maxTokens": settings.domo_max_tokens,
            },
        }

        last_err: str | None = None
        last_cat: str = "domo_unavailable"
        attempts_made = 0
        for attempt in range(settings.domo_max_retries + 1):
            attempts_made += 1
            try:
                with httpx.Client(timeout=settings.domo_timeout_seconds) as client:
                    resp = client.post(url, json=payload, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    output = (data.get("output") or "").strip()
                    if output:
                        resolved_model = data.get("modelId") or settings.domo_model
                        prov, ver = _parse_model_info(resolved_model)
                        return NarrativeResult(
                            text=output,
                            source="domo_ai",
                            model_id=resolved_model,
                            model_provider=prov,
                            model_version=ver,
                            request_id=data.get("requestId"),
                            attempts=attempts_made,
                            fallback_used=False,
                        )
                    last_err = "Empty output from Domo AI"
                    last_cat = "domo_empty_output"
                elif resp.status_code in {429, 500, 502, 503, 504}:
                    last_err = f"HTTP {resp.status_code} from Domo AI"
                    last_cat = "domo_rate_limited" if resp.status_code == 429 else "domo_http_5xx"
                else:
                    last_err = f"HTTP {resp.status_code} from Domo AI"
                    last_cat = "domo_http_4xx"
                    break
            except httpx.TimeoutException:
                last_err = "Timeout waiting for Domo AI"
                last_cat = "domo_timeout"
            except Exception as exc:
                last_err = f"{type(exc).__name__}"
                last_cat = "domo_network_error"

            if attempt < settings.domo_max_retries:
                time.sleep(0.4 * (attempt + 1))

        logger.warning("Domo AI unavailable (category=%s, attempts=%d); returning deterministic fallback.", last_cat, attempts_made)
        return NarrativeResult(
            text=fallback_text,
            source="deterministic_fallback",
            error=last_err,
            failure_category=last_cat,
            attempts=attempts_made,
            fallback_used=True,
        )


domo_client = DomoAIClient()
