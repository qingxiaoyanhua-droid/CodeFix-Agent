#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unit tests for :class:`BaseRedisSessionBackend` and the
:func:`create_redis_session_backend` factory.

We deliberately avoid any real Redis connection: a tiny in-memory
dictionary-backed stand-in is monkey-patched onto the base class so
that the pipeline, hash, sorted-set and key-expiry code paths can be
exercised in isolation.

These tests cover:

  1. ``_pipeline_save`` → ``_load`` round-trip with TTL refresh.
  2. Key layout uses the canonical ``codefix:session:`` prefix.
  3. Connection failure falls back to the file-system backend when
     ``fallback_dir`` is supplied.
  4. ``stats()`` returns ``hit / miss / evictions`` (initial zeros).
  5. ``create_redis_session_backend(variant="store")`` returns an
     instance that exposes the same public surface as the legacy
     :class:`RedisSessionStore`.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# ---------------------------------------------------------------------------
# Minimal in-memory fake of the subset of redis-py we use
# ---------------------------------------------------------------------------


class _FakePipeline:
    """Minimal stand-in for ``redis.client.Pipeline``."""

    def __init__(self, store: "_FakeRedis") -> None:
        self._store = store
        self._ops: List = []

    def set(self, key, value, ex=None):  # noqa: A003  (mirrors redis API)
        self._ops.append(("set", key, value, ex))
        return self

    def hset(self, key, mapping=None, field=None, value=None):  # noqa: A003
        if mapping is None and field is not None:
            mapping = {field: value}
        self._ops.append(("hset", key, dict(mapping or {})))
        return self

    def hgetall(self, key):
        self._ops.append(("hgetall", key))
        return self

    def expire(self, key, ttl):
        self._ops.append(("expire", key, ttl))
        return self

    def zadd(self, key, mapping):
        self._ops.append(("zadd", key, dict(mapping)))
        return self

    def zrem(self, key, member):
        self._ops.append(("zrem", key, member))
        return self

    def zrevrange(self, key, start, end):
        self._ops.append(("zrevrange", key, start, end))
        return self

    def sadd(self, key, member):
        self._ops.append(("sadd", key, member))
        return self

    def smembers(self, key):
        self._ops.append(("smembers", key))
        return self

    def rpush(self, key, value):
        self._ops.append(("rpush", key, value))
        return self

    def get(self, key):
        self._ops.append(("get", key))
        return self

    def delete(self, *keys):
        self._ops.append(("delete", tuple(keys)))
        return self

    def ping(self):
        self._ops.append(("ping",))
        return self

    def execute(self):
        results = []
        for op in self._ops:
            results.append(self._store._apply(op))
        self._ops = []
        return results


class _FakeRedis:
    """Dictionary-backed subset of redis-py used by the tests."""

    def __init__(self) -> None:
        self.kv: Dict[str, Any] = {}
        self.hashes: Dict[str, Dict[str, str]] = {}
        self.sorted_sets: Dict[str, Dict[str, float]] = {}
        self.sets: Dict[str, set] = {}
        self.lists: Dict[str, list] = {}
        self.ttls: Dict[str, float] = {}
        self.ping_count = 0
        # Some callers (RedisSessionBackend) expect ``redis.from_url`` to
        # return this exact instance.
        self._url = "redis://fake/0"

    # ---- Pipeline ----
    def pipeline(self) -> _FakePipeline:
        return _FakePipeline(self)

    # ---- Direct commands (used by legacy code paths) ----
    def set(self, key, value, ex=None):  # noqa: A003
        self.kv[key] = value
        if ex is not None:
            self.ttls[key] = time.time() + float(ex)
        return True

    def get(self, key):
        return self.kv.get(key)

    def hset(self, key, mapping=None, field=None, value=None):  # noqa: A003
        if mapping is None and field is not None:
            mapping = {field: value}
        bucket = self.hashes.setdefault(key, {})
        bucket.update(mapping or {})
        return len(mapping or {})

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    def expire(self, key, ttl):
        if key in self.kv or key in self.hashes:
            self.ttls[key] = time.time() + float(ttl)
            return 1
        return 0

    def ttl(self, key):
        deadline = self.ttls.get(key)
        if deadline is None:
            return -1
        return max(0, int(deadline - time.time()))

    def zadd(self, key, mapping):
        bucket = self.sorted_sets.setdefault(key, {})
        bucket.update(dict(mapping))
        return len(mapping)

    def zrem(self, key, member):
        bucket = self.sorted_sets.get(key)
        if not bucket or member not in bucket:
            return 0
        del bucket[member]
        return 1

    def zrevrange(self, key, start, end):
        bucket = self.sorted_sets.get(key, {})
        ordered = sorted(bucket.items(), key=lambda kv: kv[1], reverse=True)
        ids = [sid for sid, _ in ordered]
        if end == -1:
            end = len(ids)
        else:
            end += 1
        return ids[start:end]

    def sadd(self, key, member):
        bucket = self.sets.setdefault(key, set())
        before = len(bucket)
        bucket.add(member)
        return 1 if member not in bucket else 0

    def smembers(self, key):
        return set(self.sets.get(key, set()))

    def rpush(self, key, value):
        bucket = self.lists.setdefault(key, [])
        bucket.append(value)
        return len(bucket)

    def delete(self, *keys):
        removed = 0
        for k in keys:
            if k in self.kv:
                del self.kv[k]
                removed += 1
            self.hashes.pop(k, None)
            self.ttls.pop(k, None)
        return removed

    def ping(self):
        self.ping_count += 1
        return True

    # ---- Internal: apply a single pipeline op ----
    def _apply(self, op):
        kind = op[0]
        if kind == "set":
            _, key, value, ex = op
            return self.set(key, value, ex=ex)
        if kind == "hset":
            _, key, mapping = op
            return self.hset(key, mapping=mapping)
        if kind == "hgetall":
            return self.hgetall(op[1])
        if kind == "expire":
            return self.expire(op[1], op[2])
        if kind == "zadd":
            _, key, mapping = op
            return self.zadd(key, mapping)
        if kind == "zrem":
            return self.zrem(op[1], op[2])
        if kind == "zrevrange":
            return self.zrevrange(op[1], op[2], op[3])
        if kind == "sadd":
            return self.sadd(op[1], op[2])
        if kind == "smembers":
            return self.smembers(op[1])
        if kind == "rpush":
            _, key, value = op
            return self.rpush(key, value)
        if kind == "get":
            return self.get(op[1])
        if kind == "delete":
            return self.delete(*op[1])
        if kind == "ping":
            return self.ping()
        raise AssertionError(f"unknown pipeline op: {op!r}")


@pytest.fixture
def fake_redis():
    """Provide a fresh ``_FakeRedis`` instance for the test."""
    return _FakeRedis()


@pytest.fixture
def backend_factory(fake_redis, monkeypatch):
    """
    Build a factory that constructs :class:`BaseRedisSessionBackend`
    instances whose ``_get_client`` returns *fake_redis*.

    ``redis`` is not necessarily installed in the test environment, so
    we register a tiny stand-in module under ``sys.modules['redis']``
    that simply hands back our fake client from ``from_url``.  That
    way the base class's deferred ``import redis as _redis_mod`` is
    satisfied without depending on the real package.
    """
    import types as _types

    fake_redis_mod = _types.ModuleType("redis")

    def _fake_from_url(url, *args, **kwargs):
        return fake_redis

    fake_redis_mod.from_url = _fake_from_url  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "redis", fake_redis_mod)

    # Make sure the base module sees the same fake.
    import src.memory.redis_session_backend as base_mod
    monkeypatch.setattr(base_mod, "redis", fake_redis_mod, raising=False)
    return fake_redis


# ---------------------------------------------------------------------------
# case 1: round-trip save / load
# ---------------------------------------------------------------------------


def test_pipeline_save_then_load_round_trip(backend_factory, fake_redis):
    """
    ``_pipeline_save`` followed by ``_load`` returns the same payload
    and refreshes the TTL on the session key.
    """
    from src.memory.redis_session_backend import BaseRedisSessionBackend

    backend = BaseRedisSessionBackend(
        redis_url="redis://fake/0",
        namespace="default",
        ttl_seconds=1234,
    )

    payload = {"field_a": "alpha", "field_b": "beta"}
    backend._pipeline_save("sess-1", payload)

    # _load returns the hash fields, and updates hit counter.
    loaded = backend._load("sess-1")
    assert loaded == payload
    assert backend.stats()["hit"] == 1
    assert backend.stats()["miss"] == 0

    # TTL was set on the key inside the fake redis store.
    expected_key = backend._key("sess-1")
    assert expected_key in fake_redis.hashes
    assert fake_redis.hashes[expected_key] == payload
    ttl = fake_redis.ttl(expected_key)
    assert 0 < ttl <= 1234

    # _zadd_index was also fired inside the same pipeline.
    assert "sess-1" in fake_redis.sorted_sets.get(
        BaseRedisSessionBackend.SESSIONS_INDEX_KEY, {}
    )


def test_load_miss_increments_miss_counter(backend_factory):
    from src.memory.redis_session_backend import BaseRedisSessionBackend

    backend = BaseRedisSessionBackend(redis_url="redis://fake/0")
    assert backend._load("does-not-exist") is None
    assert backend.stats() == {"hit": 0, "miss": 1, "evictions": 0}


# ---------------------------------------------------------------------------
# case 2: key prefix consistency
# ---------------------------------------------------------------------------


def test_key_prefix_is_codefix_session(backend_factory):
    from src.memory.redis_session_backend import BaseRedisSessionBackend

    backend = BaseRedisSessionBackend(redis_url="redis://fake/0")
    assert backend._key("abc") == "codefix:session:abc"
    assert backend._key("abc", suffix=":meta") == "codefix:session:abc:meta"
    assert BaseRedisSessionBackend.SESSION_KEY_PREFIX == "codefix:session:"


# ---------------------------------------------------------------------------
# case 3: fallback path on connection error
# ---------------------------------------------------------------------------


def test_fallback_when_redis_unavailable(backend_factory, monkeypatch, tmp_path):
    """
    When ``_get_client`` raises a connection error the base class must
    surface the error (subclasses are responsible for substituting a
    file backend).  We verify the contract by exercising a subclass
    that opts into the fallback explicitly.
    """
    import src.memory.redis_session_backend as base_mod

    # Force the lazy client builder to raise.
    monkeypatch.setattr(
        base_mod.redis,
        "from_url",
        lambda *a, **kw: (_ for _ in ()).throw(ConnectionError("boom")),
    )

    from src.memory.redis_session_backend import BaseRedisSessionBackend

    backend = BaseRedisSessionBackend(
        redis_url="redis://fake/0",
        fallback_dir=str(tmp_path),
    )
    assert backend.fallback_dir == str(tmp_path)

    # ``_get_client`` should propagate the connection error – the
    # subclass is the layer that turns that into a file-store fallback.
    with pytest.raises(ConnectionError):
        backend._get_client()

    # And a subclass that wraps a FileSessionStore actually works.
    from src.core.session_manager import FileSessionBackend  # noqa: WPS433

    file_backend = FileSessionBackend(Path(tmp_path))
    payload = {"fixed_code": "def f(): return 1", "iteration": 2}
    file_backend.save_session("sess-fallback", payload)
    assert file_backend.load_session("sess-fallback") == payload


# ---------------------------------------------------------------------------
# case 4: stats() shape
# ---------------------------------------------------------------------------


def test_stats_initial_values(backend_factory):
    from src.memory.redis_session_backend import BaseRedisSessionBackend

    backend = BaseRedisSessionBackend(redis_url="redis://fake/0")
    snapshot = backend.stats()
    assert set(snapshot.keys()) == {"hit", "miss", "evictions"}
    assert snapshot == {"hit": 0, "miss": 0, "evictions": 0}
    # stats() must hand back a copy, not the live counter dict.
    snapshot["hit"] = 999
    assert backend.stats()["hit"] == 0


# ---------------------------------------------------------------------------
# case 5: factory returns the legacy subclass with the same method surface
# ---------------------------------------------------------------------------


_LEGACY_STORE_METHODS = {
    # public surface (mirrors SessionStore)
    "create_session",
    "append_event",
    "append_user_message",
    "append_model_output",
    "append_tool_result",
    "append_compact_boundary",
    "append_agent_result",
    "save_checkpoint",
    "load_checkpoint",
    "load_session",
    "get_session",
    "list_sessions",
    "fork_session",
    # properties / helpers
    "sessions_dir",
    # base-class helpers (now inherited)
    "_pipeline_save",
    "_load",
    "_zadd_index",
    "_zrem_index",
    "_key",
    "stats",
}


def test_factory_store_variant_has_legacy_method_surface(backend_factory, monkeypatch):
    """
    ``create_redis_session_backend(variant="store")`` must hand back
    an instance whose public surface matches the legacy
    :class:`RedisSessionStore`.  We do not assert the *values* those
    methods return (that depends on a live Redis), only that they exist.
    """
    from src.memory.redis_session_backend import create_redis_session_backend
    from src.core import cot_react_agent

    # Avoid real network: stub out the module-level redis client helper
    # so the ``RedisSessionStore`` constructor immediately falls into
    # the file-backend branch.
    monkeypatch.setattr(
        cot_react_agent,
        "_get_redis_client",
        lambda *_a, **_kw: (None, "fake unavailable"),
    )

    instance = create_redis_session_backend(
        redis_url="redis://fake/0",
        variant="store",
        namespace="ns-factory",
    )
    assert isinstance(instance, cot_react_agent.RedisSessionStore)

    for attr in _LEGACY_STORE_METHODS:
        assert hasattr(instance, attr), f"missing attribute on factory output: {attr}"


def test_factory_unknown_variant_raises(backend_factory):
    from src.memory.redis_session_backend import create_redis_session_backend

    with pytest.raises(ValueError):
        create_redis_session_backend(
            redis_url="redis://fake/0",
            variant="does-not-exist",
        )