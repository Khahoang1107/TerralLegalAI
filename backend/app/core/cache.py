"""Best-effort Redis cache for context-free RAG responses.

Redis is an optimisation only: a connection failure must never prevent a
citizen from receiving a response from the RAG pipeline.
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

try:
    import redis.asyncio as redis
    _REDIS_ERROR = redis.RedisError
except ImportError:  # pragma: no cover - optional in lightweight local venvs
    redis = None  # type: ignore[assignment]
    _REDIS_ERROR = Exception  # type: ignore[assignment]

from backend.app.core.config import settings

logger = logging.getLogger(__name__)

_PREFIX = "rag:response:v1:"
_TTL_SECONDS = 6 * 60 * 60
_client: Any = None


def _cache_key(question: str, procedure_filter: str | None) -> str:
    normalized_question = " ".join(question.casefold().split())
    payload = f"{normalized_question}|{procedure_filter or 'all'}"
    return _PREFIX + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _get_client() -> Any:
    global _client
    if redis is None:
        return None
    if _client is None:
        _client = redis.from_url(settings.redis_url, encoding="utf-8", decode_responses=True)
    return _client


def _discard_client() -> None:
    """Force a fresh Docker-DNS lookup after a transient Redis failure."""
    global _client
    _client = None


async def get_cached_response(question: str, procedure_filter: str | None) -> dict[str, Any] | None:
    """Return a cached response, or ``None`` when absent/unavailable."""
    client = _get_client()
    if client is None:
        return None
    try:
        raw = await client.get(_cache_key(question, procedure_filter))
        return json.loads(raw) if raw else None
    except (_REDIS_ERROR, json.JSONDecodeError) as exc:
        _discard_client()
        logger.warning("RAG cache read skipped: %s", exc)
        return None


async def set_cached_response(
    question: str, procedure_filter: str | None, response_data: dict[str, Any]
) -> None:
    """Cache a context-free response; failures are intentionally non-fatal."""
    client = _get_client()
    if client is None:
        return
    try:
        payload = json.dumps(response_data, ensure_ascii=False, separators=(",", ":"))
        await client.setex(_cache_key(question, procedure_filter), _TTL_SECONDS, payload)
    except (_REDIS_ERROR, TypeError, ValueError) as exc:
        _discard_client()
        logger.warning("RAG cache write skipped: %s", exc)


async def clear_rag_cache() -> int:
    """Invalidate all cached RAG responses (e.g. after expert knowledge updates)."""
    client = _get_client()
    if client is None:
        return 0
    try:
        keys_to_delete: list[str] = []
        async for key in client.scan_iter(match=f"{_PREFIX}*", count=200):
            keys_to_delete.append(key)
        if not keys_to_delete:
            return 0
        deleted = await client.delete(*keys_to_delete)
        logger.info("🧹 Cleared %s cached RAG response(s) from Redis", deleted)
        return int(deleted)
    except _REDIS_ERROR as exc:
        _discard_client()
        logger.warning("RAG cache clear skipped: %s", exc)
        return 0


async def get_cache_stats() -> dict[str, Any]:
    """Return compact cache diagnostics without exposing cached legal content."""
    client = _get_client()
    if client is None:
        return {"available": False}
    try:
        info = await client.info("memory")
        keys = 0
        async for _ in client.scan_iter(match=f"{_PREFIX}*", count=100):
            keys += 1
        return {"available": True, "entries": keys, "memory": info.get("used_memory_human", "unknown")}
    except _REDIS_ERROR as exc:
        logger.warning("RAG cache stats unavailable: %s", exc)
        return {"available": False}
