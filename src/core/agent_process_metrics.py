"""Process-level metrics for agent trajectories and tool execution."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class ToolCallMetric:
    tool_name: str
    success: bool
    latency_ms: float = 0.0
    tokens_used: int = 0
    invalid: bool = False
    repeated: bool = False
    error: str = ""
    timestamp: float = field(default_factory=time.time)


@dataclass
class TaskMetric:
    success: bool
    rounds: int = 0
    large_model_calls: int = 0
    context_tokens: int = 0
    cost_usd: float = 0.0
    checkpoint_recovered: bool = False
    badcase_regression_passed: Optional[bool] = None
    timestamp: float = field(default_factory=time.time)


class AgentProcessMetrics:
    """Collect bounded, explainable process metrics without external services."""

    def __init__(self, max_events: int = 5000):
        self.max_events = max(1, max_events)
        self.tool_calls: List[ToolCallMetric] = []
        self.tasks: List[TaskMetric] = []
        self._last_signature: str = ""

    @staticmethod
    def _signature(tool_name: str, arguments: Optional[Dict[str, Any]]) -> str:
        payload = json.dumps(arguments or {}, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(f"{tool_name}:{payload}".encode("utf-8")).hexdigest()

    def record_tool_call(
        self,
        tool_name: str,
        success: bool,
        latency_ms: float = 0.0,
        tokens_used: int = 0,
        arguments: Optional[Dict[str, Any]] = None,
        invalid: bool = False,
        error: str = "",
    ) -> ToolCallMetric:
        signature = self._signature(tool_name, arguments)
        metric = ToolCallMetric(
            tool_name=tool_name,
            success=success,
            latency_ms=max(0.0, latency_ms),
            tokens_used=max(0, tokens_used),
            invalid=invalid,
            repeated=bool(self._last_signature and signature == self._last_signature),
            error=error[:500],
        )
        self._last_signature = signature
        self.tool_calls.append(metric)
        if len(self.tool_calls) > self.max_events:
            del self.tool_calls[:len(self.tool_calls) - self.max_events]
        return metric

    def record_task(
        self,
        success: bool,
        rounds: int = 0,
        large_model_calls: int = 0,
        context_tokens: int = 0,
        cost_usd: float = 0.0,
        checkpoint_recovered: bool = False,
        badcase_regression_passed: Optional[bool] = None,
    ) -> TaskMetric:
        metric = TaskMetric(
            success=success,
            rounds=max(0, rounds),
            large_model_calls=max(0, large_model_calls),
            context_tokens=max(0, context_tokens),
            cost_usd=max(0.0, cost_usd),
            checkpoint_recovered=checkpoint_recovered,
            badcase_regression_passed=badcase_regression_passed,
        )
        self.tasks.append(metric)
        if len(self.tasks) > self.max_events:
            del self.tasks[:len(self.tasks) - self.max_events]
        return metric

    def summary(self) -> Dict[str, Any]:
        tool_total = len(self.tool_calls)
        task_total = len(self.tasks)
        successful_tools = sum(item.success for item in self.tool_calls)
        successful_tasks = sum(item.success for item in self.tasks)
        regressions = [
            item.badcase_regression_passed
            for item in self.tasks
            if item.badcase_regression_passed is not None
        ]
        return {
            "tool_calls": {
                "total": tool_total,
                "success_rate": successful_tools / tool_total if tool_total else 0.0,
                "invalid_rate": sum(item.invalid for item in self.tool_calls) / tool_total if tool_total else 0.0,
                "repeat_rate": sum(item.repeated for item in self.tool_calls) / tool_total if tool_total else 0.0,
                "avg_latency_ms": sum(item.latency_ms for item in self.tool_calls) / tool_total if tool_total else 0.0,
                "total_tokens": sum(item.tokens_used for item in self.tool_calls),
            },
            "tasks": {
                "total": task_total,
                "success_rate": successful_tasks / task_total if task_total else 0.0,
                "avg_rounds": sum(item.rounds for item in self.tasks) / task_total if task_total else 0.0,
                "large_model_escalation_rate": (
                    sum(item.large_model_calls > 0 for item in self.tasks) / task_total if task_total else 0.0
                ),
                "avg_context_tokens": (
                    sum(item.context_tokens for item in self.tasks) / task_total if task_total else 0.0
                ),
                "total_cost_usd": sum(item.cost_usd for item in self.tasks),
                "checkpoint_recovery_rate": (
                    sum(item.checkpoint_recovered for item in self.tasks) / task_total if task_total else 0.0
                ),
                "badcase_regression_pass_rate": (
                    sum(regressions) / len(regressions) if regressions else None
                ),
            },
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "summary": self.summary(),
            "tool_calls": [asdict(item) for item in self.tool_calls],
            "tasks": [asdict(item) for item in self.tasks],
        }


__all__ = ["AgentProcessMetrics", "ToolCallMetric", "TaskMetric"]
