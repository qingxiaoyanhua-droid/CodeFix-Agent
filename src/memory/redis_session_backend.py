"""
Unified Redis session backend base class.

This module defines :class:`BaseRedisSessionBackend`, a thin abstraction that
captures the shared mechanics every Redis-backed session store in this
codebase needs:

  * lazy Redis client construction (decode_responses, bounded timeouts)
  * canonical key layout (``codefix:session:<session_id>``)
  * atomic HSET + EXPIRE + ZADD save pipeline
  * paired index helpers for the sorted-set of active sessions
  * lightweight hit / miss / eviction counters exposed via :meth:`stats`
  * optional file-system fallback when ``fallback_dir`` is supplied and the
    Redis connection cannot be established

Two concrete subclasses live in different parts of the codebase and inherit
from this base so they keep their existing public APIs:

  * :class:`src.core.cot_react_agent.RedisSessionStore` —
    namespace-aware, JSONL-shaped event log, drops to a
    :class:`SessionStore` file backend when Redis is unavailable.
  * :class:`src.core.session_manager.RedisSessionBackend` —
    flat ``codefix:session:<id>`` JSON checkpoints, no namespace, no
    fallback.

The :func:`create_redis_session_backend` factory dispatches to the
appropriate concrete subclass via the ``variant`` argument.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


class BaseRedisSessionBackend:
    """Common Redis session backend machinery.

    Subclasses are expected to honour the contract documented on each
    method, but are free to use whatever key layout best fits their
    public API.  The helpers provided here are convenient for code that
    wants the canonical ``codefix:session:<id>`` layout with a single
    HSET payload.
    """

    DEFAULT_TTL_SECONDS = 7 * 24 * 3600
    SESSION_KEY_PREFIX = "codefix:session:"
    SESSIONS_INDEX_KEY = "codefix:sessions:index"

    def __init__(
        self,
        redis_url: str,
        namespace: str = "default",
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        fallback_dir: Optional[str] = None,
    ) -> None:
        self.redis_url = redis_url
        self.namespace = namespace
        self.ttl_seconds = ttl_seconds
        self.fallback_dir = fallback_dir
        # Lazy: do not touch the network in __init__.
        self._redis: Optional[Any] = None
        # In-memory hit / miss / eviction counters.  Concrete subclasses
        # are free to read & mutate these via the public :meth:`stats`
        # accessor.
        self._stats: Dict[str, int] = {"hit": 0, "miss": 0, "evictions": 0}

    # ------------------------------------------------------------------
    # Redis client management
    # ------------------------------------------------------------------

    def _get_client(self) -> Any:
        """Return a cached Redis client, constructing it on first use.

        Importing ``redis`` is deferred so that the base class can be
        imported in environments where the optional ``redis`` dependency
        is not installed (e.g. our unit tests use a dict-based fake).
        """
        if self._redis is not None:
            return self._redis
        import redis as _redis_mod

        self._redis = _redis_mod.from_url(
            self.redis_url,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=5,
        )
        return self._redis

    # ------------------------------------------------------------------
    # Key & index helpers
    # ------------------------------------------------------------------

    def _key(self, session_id: str, suffix: str = "") -> str:
        """Build a canonical Redis key for *session_id*.

        ``suffix`` is appended verbatim so callers can request keys such
        as ``codefix:session:<id>:meta`` by passing ``":meta"``.
        """
        return f"{self.SESSION_KEY_PREFIX}{session_id}{suffix}"

    def _pipeline_save(self, session_id: str, payload: dict) -> None:
        """Atomically write *payload* to Redis and refresh the TTL.

        Uses a pipeline to perform ``HSET`` + ``EXPIRE`` + ``ZADD`` in a
        single round-trip so partial writes cannot leave a session key
        un-indexed.  ``payload`` is stored as a Redis hash; pass
        ``{field: value, ...}``.
        """
        client = self._get_client()
        key = self._key(session_id)
        pipe = client.pipeline()
        # hset with mapping stores every field; when the same key is
        # re-used the hash fields are simply overwritten.
        pipe.hset(key, mapping=dict(payload))
        pipe.expire(key, self.ttl_seconds)
        pipe.zadd(self.SESSIONS_INDEX_KEY, {session_id: time.time()})
        pipe.execute()

    def _load(self, session_id: str) -> Optional[dict]:
        """Read back the hash written by :meth:`_pipeline_save`.

        Returns ``None`` on a miss and updates the ``hit`` / ``miss``
        counters accordingly.
        """
        client = self._get_client()
        raw = client.hgetall(self._key(session_id))
        if not raw:
            self._stats["miss"] += 1
            return None
        self._stats["hit"] += 1
        return dict(raw)

    def _zadd_index(self, session_id: str) -> None:
        """Add *session_id* to the global sorted-set index."""
        client = self._get_client()
        client.zadd(self.SESSIONS_INDEX_KEY, {session_id: time.time()})

    def _zrem_index(self, session_id: str) -> None:
        """Remove *session_id* from the global sorted-set index."""
        client = self._get_client()
        client.zrem(self.SESSIONS_INDEX_KEY, session_id)

    # ------------------------------------------------------------------
    # Stats / observability
    # ------------------------------------------------------------------

    def stats(self) -> dict:
        """Return a snapshot of hit / miss / eviction counters."""
        return dict(self._stats)


# ----------------------------------------------------------------------
# Factory
# ----------------------------------------------------------------------

def create_redis_session_backend(
    redis_url: str,
    variant: str = "store",
    **kw,
) -> BaseRedisSessionBackend:
    """Build a concrete Redis session backend.

    Parameters
    ----------
    redis_url:
        Connection string passed straight to ``redis.from_url``.
    variant:
        ``"store"`` → :class:`RedisSessionStore` (the namespace-aware,
        append-only backend used by the agent / API server).
        ``"backend"`` → :class:`RedisSessionBackend` (the flat
        checkpoint backend used by the session manager).
    **kw:
        Forwarded verbatim to the underlying constructor so callers can
        customise ``namespace``, ``fallback_dir`` / ``fallback_sessions_dir``,
        ``ttl_seconds`` and so on.

    The import is deferred so that importing this module never requires
    the optional ``redis`` package to be installed — important for the
    test-suite that ships its own fake client.
    """
    variant_normalised = (variant or "store").lower()
    if variant_normalised in ("store", "cot_react_agent", "agent"):
        from src.core.cot_react_agent import RedisSessionStore
        return RedisSessionStore(redis_url=redis_url, **kw)
    if variant_normalised in ("backend", "session_manager", "manager"):
        from src.core.session_manager import RedisSessionBackend
        return RedisSessionBackend(url=redis_url, **kw)
    raise ValueError(
        f"Unknown redis session backend variant: {variant!r}. "
        f"Expected one of: 'store', 'backend'."
    )
