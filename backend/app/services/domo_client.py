from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.config import get_settings

logger = logging.getLogger("smartplant.domo")


@dataclass
class NarrativeResult:
    text: str
    source: str  # "domo_ai" | "deterministic_fallback"
    model_id: str | None = None
    request_id: str | None = None
    error: str | None = None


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
            if k not in {"phone", "email", "address", "image", "frame", "rtsp", "token"}
        }
        prompt = (
            f"Purpose: {purpose}\n"
            f"All numbers and statuses below are authoritative synthetic system outputs. "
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
        for attempt in range(settings.domo_max_retries + 1):
            try:
                with httpx.Client(timeout=settings.domo_timeout_seconds) as client:
                    resp = client.post(url, json=payload, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    output = (data.get("output") or "").strip()
                    if output:
                        return NarrativeResult(
                            text=output,
                            source="domo_ai",
                            model_id=data.get("modelId") or settings.domo_model,
                            request_id=data.get("requestId"),
                        )
                    last_err = "Empty output from Domo AI"
                elif resp.status_code in {429, 500, 502, 503, 504}:
                    last_err = f"HTTP {resp.status_code} from Domo AI"
                else:
                    last_err = f"HTTP {resp.status_code} from Domo AI"
                    break
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"

            if attempt < settings.domo_max_retries:
                time.sleep(0.4 * (attempt + 1))

        logger.warning("Domo AI unavailable (%s); returning deterministic fallback.", last_err)
        return NarrativeResult(
            text=fallback_text,
            source="deterministic_fallback",
            error=last_err,
        )


domo_client = DomoAIClient()
