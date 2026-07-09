#!/usr/bin/env python3
"""
Tests for StreamingEmitter drop-count observability.

Verifies:
  - When the SSE event queue is full, emits drop the oldest event and
    increment an observable counter.
  - The optional ``drop_callback`` hook fires at the 1/10/50/100 marks.
  - ``stats()`` exposes a dict with ``dropped_total``/``queue_size_now``/``queue_max``.
  - Each drop emits a ``logger.warning`` line.
  - Exceptions raised inside ``drop_callback`` are swallowed and do NOT
    break the emit path.

Run with: pytest tests/test_streaming_emitter_drop_count.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_API = PROJECT_ROOT / "src" / "api"
if str(SRC_API) not in sys.path:
    sys.path.insert(0, str(SRC_API))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from streaming_utils import StreamingEmitter  # noqa: E402


def _make_event(i: int) -> dict:
    return {"i": i}


class TestDropCount:
    """Core observability tests for queue-full drops."""

    def test_case1_drops_increment_counter_on_full_queue(self):
        """queue_size=2, emit 5 events -> dropped_total >= 3."""
        emitter = StreamingEmitter(queue_size=2)

        for i in range(5):
            emitter.emit("phase", _make_event(i), iteration=i)

        assert emitter._dropped_total >= 3, (
            f"expected >=3 drops when queue=2 and 5 emits, got {emitter._dropped_total}"
        )

    def test_case2_drop_callback_fires_on_threshold_marks(self):
        """drop_callback must fire at 1/10/50 (not at every drop)."""
        cb = MagicMock()
        # queue_size=1 means the very first emit succeeds, every subsequent one
        # collides with the queue and counts as a drop.
        emitter = StreamingEmitter(queue_size=1, drop_callback=cb)

        # 1 success + 12 attempts to fill: 12 drops total, callback should fire
        # exactly at marks 1, 10 (not 11, 12).
        emitter.emit("phase", _make_event(0))           # 0 drops
        for i in range(12):
            emitter.emit("phase", _make_event(i + 1))   # 12 drops

        assert emitter._dropped_total == 12

        # Callback fired at marks 1 and 10 only -> exactly 2 calls.
        assert cb.call_count == 2, (
            f"expected 2 callback invocations (marks 1 and 10), got {cb.call_count}"
        )
        # Verify it received the right threshold values in order.
        fired_with = [c.args[0] for c in cb.call_args_list]
        assert fired_with == [1, 10], f"unexpected fire marks: {fired_with}"

        # Drive further drops to confirm mark 50 also fires (and 11/12 do NOT).
        # Currently at 12; need 38 more to reach 50.
        for i in range(38):
            emitter.emit("phase", _make_event(100 + i))

        assert emitter._dropped_total == 50
        # Now marks 1, 10, 50 should have fired.
        assert cb.call_count == 3
        fired_with = [c.args[0] for c in cb.call_args_list]
        assert fired_with == [1, 10, 50]

    def test_case3_stats_returns_expected_keys(self):
        emitter = StreamingEmitter(queue_size=4)
        emitter.emit("phase", _make_event(0))
        emitter.emit("phase", _make_event(1))

        s = emitter.stats()
        assert isinstance(s, dict)
        assert set(s.keys()) == {"dropped_total", "queue_size_now", "queue_max"}
        assert s["queue_max"] == 4
        assert s["dropped_total"] == 0
        assert s["queue_size_now"] == 2

    def test_case4_logger_warning_emitted_on_drop(self, caplog):
        """logger.warning should be called for every drop event."""
        emitter = StreamingEmitter(queue_size=1)

        with caplog.at_level("WARNING", logger="streaming_utils"):
            emitter.emit("phase", _make_event(0))         # success
            emitter.emit("phase", _make_event(1))         # 1st drop
            emitter.emit("phase", _make_event(2))         # 2nd drop

        # At least one warning line with the expected prefix should be present.
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert any(
            "[StreamingEmitter] event dropped" in r.getMessage() for r in warnings
        ), f"no drop warning found in records: {[r.getMessage() for r in warnings]}"
        # And the total counter should be reflected in the message.
        assert any("total=1" in r.getMessage() for r in warnings)
        assert any("total=2" in r.getMessage() for r in warnings)

    def test_case5_callback_exception_does_not_break_emit(self):
        """A raising drop_callback must be swallowed; emit must still return."""
        def boom(_n: int) -> None:
            raise RuntimeError("callback exploded on purpose")

        emitter = StreamingEmitter(queue_size=1, drop_callback=boom)

        # First emit succeeds.
        ev0 = emitter.emit("phase", _make_event(0))
        assert ev0.seq == 1

        # Subsequent emits hit the full queue -> drop path -> callback raises.
        # Emit must STILL return a StreamEvent object; no exception leaks.
        for i in range(5):
            ev = emitter.emit("phase", _make_event(i + 1))
            assert ev is not None
            assert ev.type == "phase"

        # Drops were still recorded despite the callback blowing up.
        assert emitter._dropped_total == 5

        # And stats() still works after a raising callback.
        s = emitter.stats()
        assert s["dropped_total"] == 5
        assert s["queue_max"] == 1

    def test_no_drops_under_capacity(self):
        """Sanity check: with queue large enough, no drops should be recorded."""
        cb = MagicMock()
        emitter = StreamingEmitter(queue_size=50, drop_callback=cb)

        for i in range(10):
            emitter.emit("phase", _make_event(i))

        assert emitter._dropped_total == 0
        assert cb.call_count == 0
        s = emitter.stats()
        assert s["dropped_total"] == 0
        assert s["queue_size_now"] == 10
        assert s["queue_max"] == 50