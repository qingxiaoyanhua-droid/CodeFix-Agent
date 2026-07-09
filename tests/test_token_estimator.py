# -*- coding: utf-8 -*-
"""Unit tests for TokenEstimator and LLMRouter estimator integration.

Covers:
  1. count_text (English / Chinese / empty)
  2. estimate(prompt_tokens) over OpenAI-style messages incl. name + tool_calls
  3. estimate(tool_tokens) for an OpenAI tool schema
  4. check_budget three-tier decision (proceed / compress / reject)
  5. LLMRouter wiring via set_estimator: stub estimator path & budget reject path,
     plus get_token_usage reporting last_budget_* fields.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any, List

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.api.token_estimator import (  # noqa: E402  (path-adjusted above)
    Decision,
    TokenEstimate,
    TokenEstimator,
)
from src.api.llm_router import LLMRouter, TokenBudgetExceededError  # noqa: E402


# ======================================================================
# 1) count_text
# ======================================================================

class TestCountText:
    def test_english_text_returns_positive(self):
        est = TokenEstimator()
        text = "hello world"
        n = est.count_text(text, "gpt-4o")
        assert n > 0
        # 兜底粗估 = len//4 = 2（>=1）。tiktoken o200k_base 下 "hello world" 也是 ~2 token。
        # 留出宽裕的合理倍数区间，避免误报。
        coarse = len(text) // 4
        assert coarse <= n <= max(8, coarse * 5)

    def test_chinese_mixed_text_returns_positive(self):
        est = TokenEstimator()
        text = "你好世界，hello"
        n = est.count_text(text, "gpt-4o")
        # tiktoken o200k_base 会把每个汉字算 ~1-2 token；至少应 >= 1
        assert n > 0

    def test_empty_text_returns_zero(self):
        est = TokenEstimator()
        assert est.count_text("", "gpt-4o") == 0


# ======================================================================
# 2) estimate over OpenAI-style messages
# ======================================================================

class TestEstimateMessages:
    def _tiny_model(self, est: TokenEstimator) -> None:
        """注册一个 max_context 巨大、专门为本地测试用的模型 + encoding。"""
        est.register_model("test-tiny", "cl100k_base", max_context=1_000_000)

    def test_openai_style_messages_returns_positive_prompt_tokens(self):
        est = TokenEstimator()
        self._tiny_model(est)
        est.register_model("chat-mix", "cl100k_base", max_context=1_000_000)
        messages = [
            {"role": "system", "content": "x"},
            {"role": "user", "content": "y"},
        ]
        out = est.estimate("chat-mix", messages=messages)
        assert out.prompt_tokens > 0

    def test_message_with_name_field(self):
        est = TokenEstimator()
        est.register_model("chat-name", "cl100k_base", max_context=1_000_000)
        messages = [{"role": "user", "content": "hi", "name": "alice"}]
        out = est.estimate("chat-name", messages=messages)
        assert out.prompt_tokens > 0

    def test_message_with_tool_calls(self):
        est = TokenEstimator()
        est.register_model("chat-tool", "cl100k_base", max_context=1_000_000)
        messages = [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"function": {"name": "fn", "arguments": "{}"}}
                ],
            }
        ]
        out = est.estimate("chat-tool", messages=messages)
        assert out.prompt_tokens > 0


# ======================================================================
# 3) tools token counting
# ======================================================================

class TestEstimateTools:
    def test_tool_schema_has_overhead_baseline(self):
        est = TokenEstimator()
        est.register_model("tool-model", "cl100k_base", max_context=1_000_000)
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "search",
                    "description": "desc",
                    "parameters": {
                        "type": "object",
                        "properties": {"q": {"type": "string"}},
                    },
                },
            }
        ]
        out = est.estimate("tool-model", tools=tools)
        # _TOOLS_OVERHEAD 基线 = 8；此外每个 tool 还有 4 token 调度 + 字段文本计数
        assert out.tool_tokens > 8


# ======================================================================
# 4) check_budget 三档决策
# ======================================================================

class TestCheckBudgetThreeTier:
    def _make_estimate(self, total: int, max_context: int) -> TokenEstimate:
        usage = total / max_context if max_context > 0 else 1.0
        return TokenEstimate(
            prompt_tokens=total,
            tool_tokens=0,
            total_tokens=total,
            max_context=max_context,
            usage_percent=usage,
            will_overflow=total > max_context,
        )

    def test_proceed_when_below_threshold(self):
        est = TokenEstimator()
        est.register_model("gpt-tiny-100", "cl100k_base", max_context=100)
        budget = self._make_estimate(total=10, max_context=100)
        decision = est.check_budget(budget)
        assert decision.action == "proceed"
        assert decision.allow is True

    def test_compress_between_threshold_and_full(self):
        est = TokenEstimator()
        est.register_model("gpt-tiny-100", "cl100k_base", max_context=100)
        # 85/100 = 0.85 ，>= 0.8 但 < 1.0 → compress
        budget = self._make_estimate(total=85, max_context=100)
        decision = est.check_budget(budget)
        assert decision.action == "compress"
        assert decision.allow is True

    def test_reject_when_overflow(self):
        est = TokenEstimator()
        est.register_model("gpt-tiny-100", "cl100k_base", max_context=100)
        budget = self._make_estimate(total=120, max_context=100)
        decision = est.check_budget(budget)
        assert decision.action == "reject"
        assert decision.allow is False


# ======================================================================
# 5) estimator 接入 LLMRouter
# ======================================================================


class _StubEstimator:
    """最小可用的 estimator stub，仅实现本测试需要的几个方法。"""

    def __init__(self, decision: Decision | None = None, return_str: str = ""):
        self._decision = decision
        self._return_str = return_str
        self.calls: List[tuple] = []  # 记录调用，便于断言

    def estimate(self, model: str, messages=None, tools=None,
                 system_prompt: str = "") -> TokenEstimate:
        self.calls.append(("estimate", model))
        # 给一个随意的、但 prompt_tokens > 0 的 estimates
        return TokenEstimate(
            prompt_tokens=7,
            tool_tokens=0,
            total_tokens=7,
            max_context=1_000_000,
            usage_percent=0.0,
            will_overflow=False,
        )

    def check_budget(self, estimate: TokenEstimate) -> Decision:
        self.calls.append(("check_budget",))
        # 让 _handle_budget_decision 的 decision.estimate 属性可访问，
        # 因为 llm_router._handle_budget_decision 在 reject 时会读取它。
        d = self._decision
        if d is not None and not hasattr(d, "estimate"):
            try:
                d.estimate = estimate  # type: ignore[attr-defined]
            except Exception:
                pass
        return d if d is not None else Decision(
            allow=True, action="proceed", reason="stub proceed"
        )

    def count_text(self, text: str, model: str) -> int:
        return max(1, len(text) // 4)


def _make_mock_router_model(monkeypatch: pytest.MonkeyPatch,
                            return_str: str = "MOCK_OK") -> LLMRouter:
    """注册一个 mock model，并用 monkeypatch 替换 _call_sync。"""
    router = LLMRouter()
    router.register_model("mock-fc", lambda *a, **k: "REAL_CALLED")
    monkeypatch.setattr(
        router, "_call_sync",
        lambda *a, **k: return_str,
        raising=True,
    )
    return router


class TestLLMRouterEstimatorIntegration:
    def test_estimate_mocks_call_sync_returns_mock_string(self, monkeypatch):
        """注入 estimator 后调 _call_single_with_retry，应通过 mock _call_sync 拿到字符串。"""
        router = _make_mock_router_model(monkeypatch, return_str="MOCK_FROM_CALL_SYNC")
        est_stub = _StubEstimator(
            decision=Decision(allow=True, action="proceed", reason="ok")
        )
        router.set_estimator(est_stub)

        out = router._call_single_with_retry(
            model="mock-fc",
            prompt="hi",
            system_prompt="",
            max_tokens=128,
            temperature=0.0,
        )
        assert out == "MOCK_FROM_CALL_SYNC"

    def test_estimator_returns_reject_raises_token_budget_exceeded(
        self, monkeypatch
    ):
        """stub estimator 总是返回 reject，应抛 TokenBudgetExceededError。"""
        router = _make_mock_router_model(monkeypatch, return_str="SHOULD_NOT_REACH")
        est_stub = _StubEstimator(
            decision=Decision(allow=False, action="reject", reason="force reject")
        )
        router.set_estimator(est_stub)

        with pytest.raises(TokenBudgetExceededError):
            router._call_single_with_retry(
                model="mock-fc",
                prompt="hi",
                system_prompt="",
                max_tokens=128,
                temperature=0.0,
            )

    def test_get_token_usage_exposes_budget_fields(self, monkeypatch):
        """get_token_usage(model) 必须包含 last_budget_action / reason / usage_percent。"""
        router = _make_mock_router_model(monkeypatch, return_str="OK")
        est_stub = _StubEstimator(
            decision=Decision(
                allow=True, action="compress", reason="warning compress"
            )
        )
        router.set_estimator(est_stub)

        router._call_single_with_retry(
            model="mock-fc",
            prompt="hi",
            system_prompt="",
            max_tokens=128,
            temperature=0.0,
        )

        usage = router.get_token_usage("mock-fc")
        assert "last_budget_action" in usage
        assert "last_budget_reason" in usage
        assert "last_budget_usage_percent" in usage
        assert usage["last_budget_action"] == "compress"
        assert usage["last_budget_reason"] == "warning compress"
        assert usage["last_budget_usage_percent"] >= 0.0
