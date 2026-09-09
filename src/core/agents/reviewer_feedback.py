#!/usr/bin/env python3
"""
结构化审查反馈类型
=====================

定义 ReviewerFeedback 数据结构，替代裸字典 `reviewer_output`。

设计动机：
  - 裸字典没有类型保护，字段拼写错误、类型混淆难以及时发现
  - 状态枚举化（ReviewStatus/ActionType）让 Orchestrator 决策更清晰
  - 提供 to_dict() 兼容旧接口（保持向后兼容）

使用方式：
    from reviewer_feedback import (
        ReviewerFeedback, ReviewStatus, ActionType, BugReport
    )
    feedback = ReviewerFeedback(
        status=ReviewStatus.BUG_DETECTED,
        action_required=ActionType.RETRY,
        bug_reports=[BugReport(dimension="D2", severity="high", ...)],
    )
    # 写回 context.reviewer_output（兼容老代码）
    context.reviewer_output = feedback.to_dict()
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Dict, Any
from enum import Enum


class ReviewStatus(Enum):
    """审查状态枚举"""
    CORRECT = "correct"              # 完全正确
    OPTIMIZATION_ONLY = "optimization_only"  # 可优化但无功能 bug
    BUG_DETECTED = "bug_detected"    # 检测到 bug
    UNKNOWN = "unknown"              # 未知/未评估


class ActionType(Enum):
    """后续动作枚举（Orchestrator 据此路由）"""
    DONE = "done"           # 审查通过，无需重试
    RETRY = "retry"         # 需要重试
    ESCALATE = "escalate"   # 需要人工介入
    CONTINUE = "continue"   # 继续下一轮（中性默认）


@dataclass
class BugReport:
    """单个 Bug 报告"""
    dimension: str           # 维度编号，如 "D1" ~ "D7"
    severity: str            # critical | high | medium | low
    description: str
    suggestion: str


@dataclass
class ReviewerFeedback:
    """
    结构化审查反馈。

    与裸字典相比：
      - status / action_required 强类型枚举
      - to_dict() 提供兼容字段映射（包括旧 outcome 字符串）
    """
    status: ReviewStatus = ReviewStatus.UNKNOWN
    action_required: ActionType = ActionType.CONTINUE
    hint: str = ""
    bug_reports: List[BugReport] = field(default_factory=list)
    quality_score: float = 0.0

    # 原始数据保留（向后兼容）
    compile_success: bool = False
    compile_error: Optional[str] = None
    test_passed: bool = False
    test_error: Optional[str] = None
    ruff_passed: bool = True
    ruff_issues: List[Dict] = field(default_factory=list)
    nudge_triggered: bool = False
    nudge_message: str = ""
    review_time_ms: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        """
        转换为字典（兼容现有 reviewer_output 字段）。

        Returns:
            与历史 reviewer_output 字段兼容的字典。
        """
        return {
            "status": self.status.value,
            "action_required": self.action_required.value,
            "hint": self.hint,
            "bug_reports": [
                {
                    "dimension": r.dimension,
                    "severity": r.severity,
                    "description": r.description,
                    "suggestion": r.suggestion,
                }
                for r in self.bug_reports
            ],
            "quality_score": self.quality_score,
            # 兼容字段
            "outcome": self._derive_outcome(),
            "compile_success": self.compile_success,
            "compile_error": self.compile_error,
            "test_passed": self.test_passed,
            "test_error": self.test_error,
            "ruff_passed": self.ruff_passed,
            "ruff_issues": self.ruff_issues,
            "nudge_triggered": self.nudge_triggered,
            "nudge_message": self.nudge_message,
            "review_time_ms": self.review_time_ms,
        }

    def _derive_outcome(self) -> str:
        """从 status 推导 outcome 字符串（兼容历史 outcome 字段）"""
        mapping = {
            ReviewStatus.CORRECT: "success",
            ReviewStatus.OPTIMIZATION_ONLY: "partial",
            ReviewStatus.BUG_DETECTED: "failed",
            ReviewStatus.UNKNOWN: "unknown",
        }
        return mapping.get(self.status, "unknown")
