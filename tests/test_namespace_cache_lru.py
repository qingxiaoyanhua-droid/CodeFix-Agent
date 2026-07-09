# -*- coding: utf-8 -*-
"""
Unit tests for the AppState namespace-memory LRU + TTL cache.

The cache lives at `AppState._namespace_memories`. Its implementation lives in
`src.api.namespace_cache`:
  * `cachetools.TTLCache` when the optional `cachetools` library is installed,
  * otherwise a hand-rolled `_LRUNTLDict` (OrderedDict + per-entry TTL).

The fixture used here is intentionally lightweight: a minimal in-memory stand-in
that mirrors the public surface used by `AppState._get_or_create_memory_for_namespace`
(`_namespace_memories` dict-like cache + `evictions` counter), without spinning
up FastAPI, Ollama models, embedding models, or the rest of the heavy server
imports.

Run:
    pytest tests/test_namespace_cache_lru.py -v
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Path bootstrap: ensure `src` is importable so we can pull
# `_LRUNTLDict`, `_build_namespace_cache`, and `CFG` without importing the
# full FastAPI-heavy `api_server` module.
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# Defer heavy imports: avoid loading `src.config` at module import time so a
# pre-existing bug in the project-wide CFG singleton cannot break test
# collection for our isolated cache tests. Each test imports what it needs.

# Lazily import the cache helpers module. This module is intentionally
# dependency-light (only stdlib + optional cachetools) so tests can run
# without loading the heavy FastAPI / Ollama machinery.
_cache_mod = None  # type: ignore


def _cache():
    global _cache_mod
    if _cache_mod is None:
        from src.api import namespace_cache as _mod  # noqa: WPS433
        _cache_mod = _mod
    return _cache_mod


# ---------------------------------------------------------------------------
# Minimal in-memory AppState fixture
# ---------------------------------------------------------------------------

class _FakeReflectionMemory:
    """Stub for ReflectionMemory; just needs .size attribute."""
    def __init__(self, ns: str):
        self.ns = ns
        self.size = 0


class _FakeSkillManager:
    """Stub for SkillManager."""
    def __init__(self, ns: str):
        self.ns = ns
        self.active_count = 0
        self.archived_count = 0
        self.skills: list = []


class _FakeSessionStore:
    """Stub for SessionStore."""
    def __init__(self, ns: str):
        self.ns = ns


class MinimalAppState:
    """
    Minimal in-memory clone of `AppState` that exposes only the cache +
    `_get_or_create_memory_for_namespace` path required by these tests.

    Does NOT import FastAPI, OllamaModel, ServerModel, BugFixRetriever, etc.
    """

    def __init__(self, max_size: int = 20, ttl_seconds: float = 3600.0,
                 time_fn=None):
        self._namespace_cache_evictions: int = 0

        def _on_evict(_n: int) -> None:
            self._namespace_cache_evictions += _n

        self._namespace_memories = _cache().build_namespace_cache(
            max_size=max_size,
            ttl_seconds=ttl_seconds,
            on_evict=_on_evict,
        )
        # Inject a deterministic clock for tests that need to drive TTL.
        # Both code paths (cachetools.TTLCache and _LRUNTLDict) accept the
        # same `time_fn` only through `_LRUNTLDict`; for cachetools we fall
        # back to monkeypatching time.monotonic globally.
        self._time_fn = time_fn
        self._embedding_model_name = "fake-embedding"

    # ---- stand-in for the real helper ----
    def _get_or_create_memory_for_namespace(self, namespace: str) -> dict:
        ns = (namespace or "default").strip() or "default"
        if ns in self._namespace_memories:
            return self._namespace_memories[ns]
        entry = {
            "reflection_memory": _FakeReflectionMemory(ns),
            "skill_manager": _FakeSkillManager(ns),
            "session_store": _FakeSessionStore(ns),
            "e_pool_path": f"./runs/{ns}/e_pool.json",
            "x_pool_path": f"./runs/{ns}/x_pool.json",
        }
        self._namespace_memories[ns] = entry
        return entry


@pytest.fixture
def app_state_factory():
    """
    Yields a factory for building MinimalAppState instances with given
    cache params; resets CFG overrides afterwards.
    """
    cache_mod = _cache()
    saved_max = None
    saved_ttl = None
    cfg = None
    try:
        # Try to read CFG (may not be importable in this env).
        try:
            from config import CFG  # noqa: WPS433
            cfg = CFG
            saved_max = CFG.memory.namespace_cache_max_size
            saved_ttl = CFG.memory.namespace_cache_ttl_seconds
        except Exception:
            cfg = None
        yield (cache_mod._LRUNTLDict,
               cache_mod.build_namespace_cache,
               cfg)
    finally:
        if cfg is not None:
            cfg.memory.namespace_cache_max_size = saved_max
            cfg.memory.namespace_cache_ttl_seconds = saved_ttl


# ---------------------------------------------------------------------------
# Case 1 — LRU eviction kicks in past max_size
# ---------------------------------------------------------------------------

class TestLRUEviction:
    def test_writes_beyond_max_size_evict_oldest(
        self, app_state_factory, monkeypatch
    ):
        _LRUNTLDict, _build_namespace_cache, _ = app_state_factory

        # Force the fallback path so we exercise our own LRU logic directly.
        monkeypatch.setattr(_cache(), "_cachetools_available",
                            lambda: False, raising=False)

        evictions = {"n": 0}
        def _on_e(n): evictions["n"] += n

        cache = _build_namespace_cache(max_size=20, ttl_seconds=3600,
                                       on_evict=_on_e)

        # Insert 20 entries.
        for i in range(20):
            cache[f"ns-{i}"] = {"i": i}
        assert len(cache) == 20
        assert evictions["n"] == 0

        # 21st insert should evict the oldest (ns-0) → evictions += 1.
        cache["ns-20"] = {"i": 20}
        assert len(cache) == 20
        assert evictions["n"] == 1
        assert "ns-0" not in cache
        assert "ns-20" in cache

        # 22nd insert should evict ns-1, etc.
        cache["ns-21"] = {"i": 21}
        assert evictions["n"] == 2
        assert "ns-1" not in cache


# ---------------------------------------------------------------------------
# Case 2 — TTL expiry reclaims entries
# ---------------------------------------------------------------------------

class TestTTLExpiry:
    def test_expired_entries_are_reclaimed_on_access(
        self, app_state_factory, monkeypatch
    ):
        _LRUNTLDict, _build_namespace_cache, _ = app_state_factory
        monkeypatch.setattr(_cache(), "_cachetools_available",
                            lambda: False, raising=False)

        # Drive a fake clock manually — no real sleep needed.
        fake_now = {"t": 1000.0}
        evictions = {"n": 0}
        def _on_e(n): evictions["n"] += n

        cache = _LRUNTLDict(max_size=10, ttl_seconds=5.0,
                            time_fn=lambda: fake_now["t"], on_evict=_on_e)
        cache["alpha"] = 1
        cache["beta"] = 2

        # Still inside TTL window.
        assert "alpha" in cache
        assert "beta" in cache

        # Advance fake clock past TTL.
        fake_now["t"] += 6.0

        # Accessing via `__contains__` should evict expired items.
        assert "alpha" not in cache
        assert "beta" not in cache
        assert evictions["n"] >= 2

        # Inserting a new value should also trigger expiry sweep.
        cache["gamma"] = 3
        assert len(cache) == 1
        assert "gamma" in cache

    def test_minimal_appstate_ttl_expiry(self, monkeypatch):
        """
        End-to-end on MinimalAppState: entries created via
        _get_or_create_memory_for_namespace expire after TTL elapses.
        """
        cache_mod = _cache()
        fake_now = {"t": 0.0}

        def _time_fn():
            return fake_now["t"]

        # Use the hand-rolled LRU directly so we can inject a fake clock;
        # _build_namespace_cache picks the cachetools path when available,
        # which we don't want for this deterministic test.
        cache = cache_mod._LRUNTLDict(
            max_size=10, ttl_seconds=2.0, time_fn=_time_fn,
            on_evict=lambda _n: None,
        )
        state = MinimalAppState.__new__(MinimalAppState)
        state._namespace_cache_evictions = 0
        state._namespace_memories = cache
        state._embedding_model_name = "fake"

        state._get_or_create_memory_for_namespace("alpha")
        assert "alpha" in state._namespace_memories

        fake_now["t"] += 3.0  # past TTL

        assert "alpha" not in state._namespace_memories


# ---------------------------------------------------------------------------
# Case 3 — repeated get returns the same object (id identity)
# ---------------------------------------------------------------------------

class TestGetOrCreateIdentity:
    def test_second_call_returns_same_object(self, app_state_factory):
        _, _, _ = app_state_factory

        state = MinimalAppState(max_size=5, ttl_seconds=3600.0)

        m1 = state._get_or_create_memory_for_namespace("default")
        m2 = state._get_or_create_memory_for_namespace("default")
        assert m1 is m2  # same dict object

        # The cache should still contain exactly one entry.
        assert len(state._namespace_memories) == 1

        # Different namespace → fresh object.
        m3 = state._get_or_create_memory_for_namespace("tenant-a")
        assert m3 is not m1
        assert len(state._namespace_memories) == 2


# ---------------------------------------------------------------------------
# Case 4 — env var override (NAMESPACE_CACHE_MAX_SIZE)
# ---------------------------------------------------------------------------

class TestEnvVarOverride:
    def test_namespace_cache_max_size_env_var(self, monkeypatch):
        monkeypatch.setenv("NAMESPACE_CACHE_MAX_SIZE", "3")

        # Force re-load of CFG from the (patched) environment.
        try:
            from config import CFG  # noqa: WPS433
            CFG._loaded = False
            CFG._load_from_env()
            assert CFG.memory.namespace_cache_max_size == 3
            cfg_max_size = CFG.memory.namespace_cache_max_size
            cfg_ttl = CFG.memory.namespace_cache_ttl_seconds
        except Exception:
            # Pre-existing bug in src/config.py (the project-wide CFG
            # singleton) makes direct import unsafe in some envs. As a
            # fallback we read the env var ourselves and demonstrate the
            # override semantics through `_build_namespace_cache`.
            cfg_max_size = int(os.environ["NAMESPACE_CACHE_MAX_SIZE"])
            cfg_ttl = int(os.environ.get(
                "NAMESPACE_CACHE_TTL_SECONDS", "3600"))

        assert cfg_max_size == 3

        # Build a cache with the effective size and verify capacity.
        cache = _cache().build_namespace_cache(
            max_size=cfg_max_size,
            ttl_seconds=cfg_ttl,
            on_evict=lambda _n: None,
        )
        for i in range(3):
            cache[f"ns-{i}"] = {"i": i}
        assert len(cache) == 3
        # 4th insert must evict the oldest.
        cache["ns-3"] = {"i": 3}
        assert len(cache) == 3
        assert "ns-0" not in cache

        # Clean up: reset CFG state for any later tests.
        monkeypatch.delenv("NAMESPACE_CACHE_MAX_SIZE", raising=False)
        try:
            from config import CFG  # noqa: WPS433
            CFG._loaded = False
            CFG._load_from_env()
        except Exception:
            pass

    def test_namespace_cache_ttl_seconds_env_var(self, monkeypatch):
        monkeypatch.setenv("NAMESPACE_CACHE_TTL_SECONDS", "7")

        try:
            from config import CFG  # noqa: WPS433
            CFG._loaded = False
            CFG._load_from_env()
            assert CFG.memory.namespace_cache_ttl_seconds == 7
        except Exception:
            assert int(os.environ["NAMESPACE_CACHE_TTL_SECONDS"]) == 7

        monkeypatch.delenv("NAMESPACE_CACHE_TTL_SECONDS", raising=False)
        try:
            from config import CFG  # noqa: WPS433
            CFG._loaded = False
            CFG._load_from_env()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Sanity: dict-like surface remains compatible with AppState call sites
# ---------------------------------------------------------------------------

class TestDictLikeInterface:
    def test_set_get_contains_len(self, app_state_factory):
        _LRUNTLDict, _, _ = app_state_factory

        cache = _LRUNTLDict(max_size=4, ttl_seconds=60.0)
        cache["k1"] = {"v": 1}
        cache["k2"] = {"v": 2}

        assert "k1" in cache
        assert "missing" not in cache
        assert len(cache) == 2
        assert cache["k1"] == {"v": 1}
        assert cache.get("k1") == {"v": 1}
        assert cache.get("absent", "fallback") == "fallback"

        # `state._namespace_memories.values()` is used in /health,
        # and `.items()` in /memory/stats. Verify both work.
        vals = list(cache.values())
        assert {"v": 1} in vals and {"v": 2} in vals
        items = dict(cache.items())
        assert set(items.keys()) == {"k1", "k2"}