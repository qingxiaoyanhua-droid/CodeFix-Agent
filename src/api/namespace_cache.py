# -*- coding: utf-8 -*-
"""
Namespace-memory cache: LRU + TTL eviction.

Exposes a dict-like cache used by `AppState._namespace_memories` so that
per-namespace memory components are bounded by both:

  * an LRU cap (`max_size`), and
  * a per-entry time-to-live (`ttl_seconds`).

When the optional `cachetools` package is importable we wrap its `TTLCache`,
adding only an eviction counter hook. Otherwise we use a hand-rolled
`OrderedDict`-based implementation with the same dict-like surface.

The cache implements the minimum surface required by `AppState`:
    __getitem__, __setitem__, __delitem__, __contains__, __len__,
    __iter__, get, keys, values, items
"""

from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any, Callable, Optional


# ---------------------------------------------------------------------------
# Hand-rolled fallback
# ---------------------------------------------------------------------------

class _LRUNTLDict:
    """
    Minimal in-memory dict with LRU eviction (max size) and per-entry TTL.

    Used when the optional `cachetools` library is not installed.

    Storage: OrderedDict[ key -> (deadline, value) ]
      - `OrderedDict.move_to_end(key)` on `__getitem__`/`__contains__` refreshes
        recency (LRU ordering).
      - On `__setitem__`, expired keys are swept first; if still over maxsize,
        `popitem(last=False)` evicts the least-recently-used entry.
      - Time source is injectable (`time_fn`) to make TTL deterministic in
        tests via a fake clock.

    Implements the minimum dict-like surface required by the rest of
    `AppState`: __getitem__, __setitem__, __delitem__, __contains__, __len__,
    __iter__, get, keys, values, items.
    """

    def __init__(self, max_size: int = 20, ttl_seconds: float = 3600.0,
                 time_fn: Optional[Callable[[], float]] = None,
                 on_evict: Optional[Callable[[int], None]] = None):
        if max_size <= 0:
            raise ValueError("max_size must be > 0")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        self._max_size = int(max_size)
        self._ttl = float(ttl_seconds)
        self._time_fn = time_fn or time.monotonic
        self._on_evict = on_evict
        self._data: "OrderedDict[Any, tuple]" = OrderedDict()

    # ---- internal helpers ----
    def _deadline(self) -> float:
        return self._time_fn() + self._ttl

    def _expire_keys(self) -> None:
        now = self._time_fn()
        while self._data:
            k, (deadline, _) = next(iter(self._data.items()))
            if deadline <= now:
                self._data.popitem(last=False)
                self._note_evicted(1)
            else:
                break

    def _note_evicted(self, n: int) -> None:
        if n and self._on_evict is not None:
            try:
                self._on_evict(n)
            except Exception:
                pass

    # ---- dict-like surface ----
    def __len__(self) -> int:
        return len(self._data)

    def __contains__(self, key) -> bool:
        self._expire_keys()
        if key not in self._data:
            return False
        deadline, _ = self._data[key]
        if deadline <= self._time_fn():
            del self._data[key]
            self._note_evicted(1)
            return False
        self._data.move_to_end(key)
        return True

    def __getitem__(self, key):
        self._expire_keys()
        if key not in self._data:
            raise KeyError(key)
        deadline, value = self._data[key]
        if deadline <= self._time_fn():
            del self._data[key]
            self._note_evicted(1)
            raise KeyError(key)
        self._data.move_to_end(key)
        return value

    def __setitem__(self, key, value) -> None:
        self._expire_keys()
        if key in self._data:
            self._data[key] = (self._deadline(), value)
            self._data.move_to_end(key)
            return
        self._data[key] = (self._deadline(), value)
        while len(self._data) > self._max_size:
            self._data.popitem(last=False)
            self._note_evicted(1)

    def __delitem__(self, key) -> None:
        del self._data[key]

    def __iter__(self):
        return iter(self._data)

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def keys(self):
        self._expire_keys()
        return list(self._data.keys())

    def values(self):
        self._expire_keys()
        return [v for _, (_, v) in self._data.items()]

    def items(self):
        self._expire_keys()
        return [(k, v) for k, (_, v) in self._data.items()]


# ---------------------------------------------------------------------------
# Thin wrapper around cachetools.TTLCache (used when available)
# ---------------------------------------------------------------------------

class _EvictionTrackingTTLCache:
    """
    Thin wrapper around `cachetools.TTLCache` that exposes a dict-like API and
    tracks evictions (size cap or TTL expiry) through an `on_evict` callable.

    All dict-like operations used by `AppState` are forwarded to the wrapped
    cache; the only behaviour we add is evict-count accounting on writes.
    """

    def __init__(self, inner, on_evict=None):
        self._inner = inner
        self._on_evict = on_evict

    def _note(self, prev_len: int) -> None:
        if self._on_evict is None:
            return
        delta = prev_len - len(self._inner)
        if delta > 0:
            try:
                self._on_evict(delta)
            except Exception:
                pass

    def __len__(self):
        return len(self._inner)

    def __contains__(self, key):
        return key in self._inner

    def __getitem__(self, key):
        return self._inner[key]

    def __setitem__(self, key, value):
        prev = len(self._inner)
        self._inner[key] = value
        self._note(prev)

    def __delitem__(self, key):
        del self._inner[key]

    def __iter__(self):
        return iter(self._inner)

    def get(self, key, default=None):
        try:
            return self._inner[key]
        except KeyError:
            return default

    def keys(self):
        return list(self._inner.keys())

    def values(self):
        return list(self._inner.values())

    def items(self):
        return list(self._inner.items())


# ---------------------------------------------------------------------------
# Public factory
# ---------------------------------------------------------------------------

def _cachetools_available() -> bool:
    """
    Cheap probe for the optional `cachetools` package.
    Centralised so tests can monkeypatch this hook to force the fallback path.
    """
    try:
        import cachetools  # noqa: F401
        return True
    except Exception:
        return False


def build_namespace_cache(max_size: int, ttl_seconds: float,
                          on_evict=None):
    """
    Build a namespace-memory cache.

    Prefers `cachetools.TTLCache` when available; otherwise falls back to the
    hand-rolled `_LRUNTLDict`. In both cases the returned object exposes the
    dict-like surface used by `AppState` and tracks evictions via `on_evict`.
    """
    if _cachetools_available():
        from cachetools import TTLCache  # type: ignore
        cache = TTLCache(maxsize=int(max_size), ttl=float(ttl_seconds))
        return _EvictionTrackingTTLCache(cache, on_evict=on_evict)

    return _LRUNTLDict(
        max_size=int(max_size),
        ttl_seconds=float(ttl_seconds),
        on_evict=on_evict,
    )