# -*- coding: utf-8 -*-
"""Unit tests for ``ReflectionMemory`` incremental embedding strategy.

These tests cover the lazy-load + incremental cache contract:

  * ``add()`` only encodes the freshly-appended reflection (no bulk rebuild).
  * ``retrieve()`` does a one-time bulk build *only* when ``_embedding_built``
    is False; subsequent calls reuse the incrementally-extended cache.
  * ``force_rebuild_embeddings()`` is the explicit "drop everything and
    re-encode from scratch" path.
  * Fault tolerance: when ``encode`` returns ``None`` / raises, the reflection
    itself is still appended and saved.
  * ``retrieve()`` still returns top-k reflections ordered by fused score.

We monkeypatch ``ReflectionMemory._get_embedding_model`` with a fake
``SentenceTransformer``-shaped object so we don't depend on
``sentence-transformers`` being installed.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any, List
from unittest.mock import MagicMock

import numpy as np
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.core.cot_react_agent import Reflection, ReflectionMemory  # noqa: E402


# ---------------------------------------------------------------------------
# Fake embedding model + helpers
# ---------------------------------------------------------------------------

class FakeEmbeddingModel:
    """Minimal stand-in for ``sentence_transformers.SentenceTransformer``.

    Counts every ``encode`` call and distinguishes bulk (reflection-side)
    encodes from query encodes by inspecting the input:

      * bulk encodes:    input is a list of length > 1 (the "_build_embeddings"
        path encodes every stored reflection at once)
      * single encodes:  input is a list of length == 1 — could be either a
        single incremental ``add()`` encode or a single query encode from
        ``retrieve()``. We use a separate ``side_effect`` flag set inside the
        wrapper to disambiguate.

    Returns a zero vector of fixed dimensionality for every input, regardless
    of contents.
    """

    def __init__(self, dim: int = 4):
        self.dim = dim
        self.call_count = 0
        # encode_call_log entries are (kind, n_items) where kind is one of:
        #   "bulk_reflection", "incremental", "query"
        self.encode_call_log: List[tuple] = []

    def encode(self, inputs, show_progress_bar: bool = False,
               convert_to_numpy: bool = True):
        """Real implementation — invoked by the classifier wrapper."""
        self.call_count += 1
        n = len(inputs) if hasattr(inputs, "__len__") else 1

        # The wrapper installed by the test fixture classifies each call before
        # delegating here. We trust that classification and just record it.
        kind = getattr(self, "_current_call_kind", "unknown")
        self.encode_call_log.append((kind, n))

        if isinstance(inputs, str):
            inputs = [inputs]
        return np.zeros((len(inputs), self.dim), dtype=np.float32)


class EncodeCallClassifier:
    """Wraps ``FakeEmbeddingModel.encode`` and tags every call as
    bulk_reflection / incremental / query based on context.

    The wrapper inspects two signals:
      1. The size of the input list (bulk = len > 1).
      2. Whether we're inside an explicit "query mode" toggled by
         ``ReflectionMemory.retrieve``.
    """

    def __init__(self, fake: FakeEmbeddingModel):
        self.fake = fake
        self.in_query = False
        # Save the REAL encode (defined on FakeEmbeddingModel) and patch a
        # wrapper in its place. This avoids infinite recursion: the wrapper
        # delegates to the saved method, not back to itself.
        self._real_encode = fake.encode
        fake.encode = self._wrapped_encode

    def begin_query(self):
        self.in_query = True

    def end_query(self):
        self.in_query = False

    def _wrapped_encode(self, inputs, show_progress_bar: bool = False,
                        convert_to_numpy: bool = True):
        if isinstance(inputs, str):
            inputs_list = [inputs]
        else:
            inputs_list = list(inputs)
        n = len(inputs_list)

        if self.in_query:
            self.fake._current_call_kind = "query"
        elif n > 1:
            self.fake._current_call_kind = "bulk_reflection"
        else:
            self.fake._current_call_kind = "incremental"

        # Delegate to the REAL encode — NOT to fake.encode (which is now us).
        return self._real_encode(inputs, show_progress_bar=show_progress_bar,
                                 convert_to_numpy=convert_to_numpy)


def _patch_fake_embedding(monkeypatch, dim: int = 4):
    """Install a fake embedding model into ``ReflectionMemory``.

    Returns the fake so the test can introspect ``encode_call_log`` /
    ``call_count``.
    """
    fake = FakeEmbeddingModel(dim=dim)
    classifier = EncodeCallClassifier(fake)

    # Reset the class-level singleton so each test gets a fresh fake.
    ReflectionMemory._embedding_model = None

    def _factory(model_name: str = "all-MiniLM-L6-v2"):
        return fake

    monkeypatch.setattr(ReflectionMemory, "_get_embedding_model",
                        classmethod(lambda cls, name="all-MiniLM-L6-v2": _factory(name)))

    # Wrap retrieve() so we can flag the query encode window without
    # monkey-patching the production code.
    original_retrieve = ReflectionMemory.retrieve

    def wrapped_retrieve(self, bug_description: str, buggy_code: str,
                         top_k: int = 2):
        classifier.begin_query()
        try:
            return original_retrieve(self, bug_description, buggy_code,
                                     top_k=top_k)
        finally:
            classifier.end_query()

    monkeypatch.setattr(ReflectionMemory, "retrieve", wrapped_retrieve)

    return fake


def _make_reflection(idx: int) -> Reflection:
    """Build a unique, high-quality reflection (passes the quality gate)."""
    return Reflection(
        bug_description=f"bug {idx} description",
        buggy_code_hash=f"hash-{idx:04d}",
        bug_pattern=f"PatternNumber{idx}",
        root_cause=f"Root cause for bug {idx} is interesting",
        failed_strategies=[f"strategy-A-{idx}", f"strategy-B-{idx}"],
        lesson_learned=(
            f"Detailed lesson learned for bug {idx}: avoid mutating the "
            f"shared list inside a comprehension because the loop variable "
            f"leaks into the surrounding scope."
        ),
        suggested_approach=f"Suggested approach for bug {idx}",
        timestamp=1000.0 + idx,
        bug_keywords=[f"kw-{idx}", f"kw-shared-{idx}", "reflection-test"],
        source_bug_hash=f"hash-{idx:04d}",
    )


@pytest.fixture
def tmp_memory_path(tmp_path: Path) -> str:
    return str(tmp_path / "reflection_memory.json")


# ---------------------------------------------------------------------------
# Case 1: 3 incremental adds => encode called once per add, cache len == 3
# ---------------------------------------------------------------------------

class TestIncrementalAdd:
    def test_three_adds_invoke_encode_once_each(self, monkeypatch,
                                                tmp_memory_path):
        fake = _patch_fake_embedding(monkeypatch)
        mem = ReflectionMemory(memory_path=tmp_memory_path)

        for i in range(3):
            mem.add(_make_reflection(i))

        assert len(mem.reflections) == 3
        assert len(mem._cache_embeddings) == 3

        incremental_calls = [c for c in fake.encode_call_log
                             if c[0] == "incremental"]
        bulk_calls = [c for c in fake.encode_call_log
                      if c[0] == "bulk_reflection"]

        # Each add() must produce exactly one incremental encode, NOT three
        # bulk rebuilds.
        assert len(incremental_calls) == 3, (
            f"expected 3 incremental encodes, got {fake.encode_call_log}"
        )
        assert len(bulk_calls) == 0, (
            f"add() must not trigger bulk rebuild, got {bulk_calls}"
        )

        # Most-recent encode should be a single-item call (n == 1).
        assert fake.encode_call_log[-1] == ("incremental", 1)

        # Sanity: cache indices are 0..2.
        assert set(mem._cache_embeddings.keys()) == {0, 1, 2}


# ---------------------------------------------------------------------------
# Case 2: add() x2 then retrieve() => reflection-side encode count == 2
# ---------------------------------------------------------------------------

class TestRetrieveUsesIncrementalCache:
    def test_retrieve_does_not_rebuild_when_cache_is_built(self, monkeypatch,
                                                          tmp_memory_path):
        fake = _patch_fake_embedding(monkeypatch)
        mem = ReflectionMemory(memory_path=tmp_memory_path)

        for i in range(2):
            mem.add(_make_reflection(i))

        before_retrieve_log = list(fake.encode_call_log)
        reflection_side_before = sum(
            1 for c in before_retrieve_log if c[0] != "query"
        )

        # The first retrieve() should not bulk-rebuild: the cache was
        # already populated incrementally by add().
        result = mem.retrieve("some bug", "some code", top_k=2)
        assert isinstance(result, list)

        after_log = list(fake.encode_call_log)
        reflection_side_after = sum(1 for c in after_log if c[0] != "query")

        # Reflection-side encodes (bulk_reflection + incremental) must be
        # exactly 2 after retrieve(). We allow at most one bulk_reflection
        # ONLY if the cache somehow ended up un-built — but with our
        # incremental add() implementation, it should stay at 2.
        assert reflection_side_after == 2, (
            f"expected 2 reflection-side encodes (one per add), "
            f"got {reflection_side_after}. log={after_log}"
        )

        # The only NEW encode after retrieve() should be the query encode.
        new_calls = after_log[len(before_retrieve_log):]
        assert all(c[0] == "query" for c in new_calls), (
            f"retrieve() should only add query encodes, got {new_calls}"
        )


# ---------------------------------------------------------------------------
# Case 3: explicit force_rebuild_embeddings() bumps encode count as expected
# ---------------------------------------------------------------------------

class TestForceRebuild:
    def test_force_rebuild_re_encodes_everything(self, monkeypatch,
                                                  tmp_memory_path):
        fake = _patch_fake_embedding(monkeypatch)
        mem = ReflectionMemory(memory_path=tmp_memory_path)

        for i in range(3):
            mem.add(_make_reflection(i))

        before = len(fake.encode_call_log)
        # 3 incremental encodes so far.
        assert before == 3

        mem.force_rebuild_embeddings()

        after = len(fake.encode_call_log)
        # force_rebuild must trigger exactly one bulk encode of size 3.
        new_calls = fake.encode_call_log[before:]
        assert len(new_calls) == 1, (
            f"force_rebuild should issue one bulk encode, got {new_calls}"
        )
        kind, n = new_calls[0]
        assert kind == "bulk_reflection"
        assert n == 3

        # Cache is fully rebuilt and marked built.
        assert mem._embedding_built is True
        assert len(mem._cache_embeddings) == 3


# ---------------------------------------------------------------------------
# Case 4: embedding model returns None / raises => add() survives
# ---------------------------------------------------------------------------

class TestFaultTolerance:
    def test_add_survives_when_encode_returns_none(self, monkeypatch,
                                                    tmp_memory_path):
        # Build a fake whose encode returns None.
        fake = FakeEmbeddingModel()
        fake.encode = MagicMock(return_value=None)
        classifier = EncodeCallClassifier(fake)

        ReflectionMemory._embedding_model = None

        def _factory(model_name: str = "all-MiniLM-L6-v2"):
            return fake

        monkeypatch.setattr(ReflectionMemory, "_get_embedding_model",
                            classmethod(lambda cls, name="all-MiniLM-L6-v2":
                                        _factory(name)))

        mem = ReflectionMemory(memory_path=tmp_memory_path)
        mem.add(_make_reflection(0))

        # Reflection itself must still be stored.
        assert len(mem.reflections) == 1
        assert mem.reflections[0].buggy_code_hash == "hash-0000"

        # Cache may not contain that index — that's acceptable: the next
        # _build_embeddings() lazy fallback will fill it on first retrieve().
        # We do NOT assert anything about cache size here, only that the
        # add() call didn't crash.

    def test_add_survives_when_encode_raises(self, monkeypatch,
                                             tmp_memory_path):
        fake = FakeEmbeddingModel()
        fake.encode = MagicMock(side_effect=RuntimeError("boom"))

        ReflectionMemory._embedding_model = None

        def _factory(model_name: str = "all-MiniLM-L6-v2"):
            return fake

        monkeypatch.setattr(ReflectionMemory, "_get_embedding_model",
                            classmethod(lambda cls, name="all-MiniLM-L6-v2":
                                        _factory(name)))

        mem = ReflectionMemory(memory_path=tmp_memory_path)

        # Must not raise.
        mem.add(_make_reflection(0))
        assert len(mem.reflections) == 1


# ---------------------------------------------------------------------------
# Case 5: retrieve() returns top-k ordered by fused score
# ---------------------------------------------------------------------------

class TestRetrieveRankingAndTopK:
    def test_retrieve_respects_top_k(self, monkeypatch, tmp_memory_path):
        fake = _patch_fake_embedding(monkeypatch)
        mem = ReflectionMemory(memory_path=tmp_memory_path)

        for i in range(5):
            mem.add(_make_reflection(i))

        result = mem.retrieve("anything", "anywhere", top_k=3)
        assert isinstance(result, list)
        assert len(result) <= 3

    def test_retrieve_returns_reflections_in_score_order(self, monkeypatch,
                                                         tmp_memory_path):
        """Construct a fake where specific reflections have higher
        usefulness_score so they outrank the rest. Because our fake returns
        zero vectors, semantic_score and keyword_score are both 0; only
        usefulness_score differentiates them. Verifies the ranking is
        descending and that top_k filters correctly.
        """
        fake = _patch_fake_embedding(monkeypatch)
        mem = ReflectionMemory(memory_path=tmp_memory_path)

        # Set verification_count > 0 and helpful_count to control usefulness:
        #   ref.usefulness_score = helpful_count / verification_count
        high_quality = _make_reflection(0)
        high_quality.verification_count = 10
        high_quality.helpful_count = 9  # usefulness = 0.9

        mid = _make_reflection(1)
        mid.verification_count = 10
        mid.helpful_count = 5  # usefulness = 0.5

        low = _make_reflection(2)
        low.verification_count = 10
        low.helpful_count = 1  # usefulness = 0.1

        for r in (high_quality, mid, low):
            mem.add(r)

        result = mem.retrieve("anything", "anywhere", top_k=2)

        # With zero vectors + non-overlapping keywords, semantic_score == 0
        # and keyword_score == 0 for every candidate, so the only signal
        # is usefulness_score. The two highest usefulness reflections should
        # come back, in descending usefulness order.
        assert len(result) == 2
        assert result[0] is high_quality
        assert result[1] is mid