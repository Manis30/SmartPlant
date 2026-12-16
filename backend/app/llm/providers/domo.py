"""Domo AI Services provider adapter (Text Generation, Chat Messages, Tool Calling, Embeddings)."""
from __future__ import annotations

import hashlib
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.core.config import get_settings
from app.services.domo_client import NarrativeResult, _parse_model_info, _reported_tokens, domo_client

logger = logging.getLogger("smartplant.llm.domo")
_EMBEDDING_DIMS = 64


@dataclass(frozen=True)
class DomoChatResponse:
    content: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, int | None] = field(default_factory=dict)
    model_id: str | None = None
    request_id: str | None = None
    latency_ms: float = 0.0
    fallback_used: bool = False
    failure_category: str | None = None


@dataclass(frozen=True)
class DomoEmbeddingResult:
    vectors: list[list[float]]
    source: str  # "domo_embeddings" | "deterministic_hash_projection"
    dimensions: int
    model_id: str | None = None
    latency_ms: float = 0.0
    fallback_used: bool = False
    failure_category: str | None = None


def deterministic_hash_embedding(text: str, *, dims: int = _EMBEDDING_DIMS) -> list[float]:
    """Deterministic unit-normalized local character-trigram projection for offline/fallback retrieval."""
    vec = [0.0] * dims
    cleaned = " ".join(text.lower().split())
    if not cleaned:
        return vec
    padded = f" {cleaned} "
    grams = [padded[i : i + 3] for i in range(max(1, len(padded) - 2))]
    for gram in grams:
        digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "big") % dims
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 0.0:
        return vec
    return [round(v / norm, 6) for v in vec]


def _extract_chat_blocks(data: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    blocks = data.get("content")
    if not isinstance(blocks, list):
        return "", []
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "TEXT" and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
        elif btype == "TOOL_USE":
            tool_calls.append({
                "id": str(block.get("id") or ""),
                "name": str(block.get("name") or ""),
                "input": block.get("input") if isinstance(block.get("input"), dict) else {},
            })
    return "\n".join(text_parts).strip(), tool_calls


class DomoProvider:
    """Provider wrapping Domo AI Services endpoints with bounded retries and deterministic failover."""

    def generate_text(
        self,
        *,
        purpose: str,
        system_prompt: str,
        evidence_context: dict[str, Any],
        fallback_text: str,
    ) -> NarrativeResult:
        return domo_client.generate_advisory_text(
            purpose=purpose,
            system_prompt=system_prompt,
            evidence_context=evidence_context,
            fallback_text=fallback_text,
        )

    def chat(
        self,
        *,
        messages: list[dict[str, Any]],
        system_prompt: str = "",
        tools: list[dict[str, Any]] | None = None,
        fallback_text: str = "",
        deadline_mono: float | None = None,
    ) -> DomoChatResponse:
        settings = get_settings()
        started = time.monotonic()
        if not settings.domo_configured or not settings.domo_use_chat_messages:
            return DomoChatResponse(
                content=fallback_text,
                tool_calls=[],
                usage={"input_tokens": None, "output_tokens": None},
                model_id=None,
                request_id=None,
                latency_ms=round((time.monotonic() - started) * 1000.0, 2),
                fallback_used=True,
                failure_category="domo_chat_disabled_or_unconfigured",
            )

        url = settings.domo_instance_url.rstrip("/") + "/api/ai/v1/messages/chat"
        headers = {
            "X-DOMO-Developer-Token": settings.domo_developer_token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        payload: dict[str, Any] = {
            "input": messages,
            "model": settings.domo_model,
            "temperature": 0.1,
            "maxTokens": settings.domo_max_tokens,
        }
        if system_prompt:
            payload["system"] = [{"type": "TEXT", "text": system_prompt}]
        if tools:
            payload["tools"] = tools

        max_retries = max(0, min(settings.domo_max_retries, 3))
        last_cat = "domo_unavailable"
        for attempt in range(max_retries + 1):
            timeout_sec = float(settings.domo_timeout_seconds)
            if deadline_mono is not None:
                remaining = deadline_mono - time.monotonic()
                if remaining <= 0.05:
                    last_cat = "domo_deadline_exceeded"
                    break
                timeout_sec = max(0.05, min(timeout_sec, remaining))
            try:
                with httpx.Client(timeout=timeout_sec) as client:
                    resp = client.post(url, json=payload, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict) and data.get("stopReason") in {"END_TURN", "STOP_SEQUENCE", "TOOL_USE"}:
                        text, calls = _extract_chat_blocks(data)
                        usage = data.get("modelProviderUsage")
                        model_id = data.get("modelId") or settings.domo_model
                        _parse_model_info(model_id)
                        return DomoChatResponse(
                            content=text or fallback_text,
                            tool_calls=calls,
                            usage={
                                "input_tokens": _reported_tokens(usage, "inputTokens"),
                                "output_tokens": _reported_tokens(usage, "outputTokens"),
                            },
                            model_id=model_id,
                            request_id=data.get("requestId"),
                            latency_ms=round((time.monotonic() - started) * 1000.0, 2),
                            fallback_used=False,
                        )
                    last_cat = "domo_empty_output"
                elif resp.status_code in {429, 500, 502, 503, 504}:
                    last_cat = "domo_rate_limited" if resp.status_code == 429 else "domo_http_5xx"
                else:
                    last_cat = "domo_http_4xx"
                    break
            except httpx.TimeoutException:
                last_cat = "domo_timeout"
            except Exception:
                last_cat = "domo_network_error"
            if attempt < max_retries:
                sleep_sec = 0.4 * 2**attempt
                if deadline_mono is not None and (deadline_mono - time.monotonic()) <= sleep_sec + 0.05:
                    last_cat = "domo_deadline_exceeded"
                    break
                time.sleep(sleep_sec)

        logger.warning("Domo chat request failed (%s); returning deterministic fallback.", last_cat)
        return DomoChatResponse(
            content=fallback_text,
            tool_calls=[],
            usage={"input_tokens": None, "output_tokens": None},
            model_id=None,
            request_id=None,
            latency_ms=round((time.monotonic() - started) * 1000.0, 2),
            fallback_used=True,
            failure_category=last_cat,
        )

    def embed(self, texts: list[str]) -> DomoEmbeddingResult:
        started = time.monotonic()
        settings = get_settings()
        if not texts:
            return DomoEmbeddingResult(
                vectors=[], source="deterministic_hash_projection", dimensions=_EMBEDDING_DIMS, fallback_used=True
            )
        if settings.domo_configured and getattr(settings, "domo_use_embeddings", False):
            url = settings.domo_instance_url.rstrip("/") + "/api/ai/v1/embeddings/text"
            headers = {
                "X-DOMO-Developer-Token": settings.domo_developer_token,
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            payload = {"input": [t[:4000] for t in texts[:64]]}
            try:
                with httpx.Client(timeout=settings.domo_timeout_seconds) as client:
                    resp = client.post(url, json=payload, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    embeddings = data.get("embeddings") if isinstance(data, dict) else None
                    if isinstance(embeddings, list) and len(embeddings) == len(texts) and all(
                        isinstance(vec, list) and vec and all(isinstance(x, (int, float)) for x in vec)
                        for vec in embeddings
                    ):
                        return DomoEmbeddingResult(
                            vectors=[[float(x) for x in vec] for vec in embeddings],
                            source="domo_embeddings",
                            dimensions=len(embeddings[0]),
                            model_id=data.get("modelId"),
                            latency_ms=round((time.monotonic() - started) * 1000.0, 2),
                            fallback_used=False,
                        )
            except Exception as exc:
                logger.warning("Domo embeddings endpoint unavailable (%s); falling back locally.", type(exc).__name__)

        return DomoEmbeddingResult(
            vectors=[deterministic_hash_embedding(t) for t in texts],
            source="deterministic_hash_projection",
            dimensions=_EMBEDDING_DIMS,
            model_id=None,
            latency_ms=round((time.monotonic() - started) * 1000.0, 2),
            fallback_used=True,
            failure_category="domo_embeddings_unavailable_or_disabled",
        )


domo_provider = DomoProvider()
