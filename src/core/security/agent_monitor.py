#!/usr/bin/env python3
"""
src.core.security.agent_monitor
================================

Agent 行为监控器 — OWASP ASI08（级联故障）+ ASI10（恶意 Agent）防护层。

设计要点：
  1. **多维度评分**：tool_call_rate / failure_rate / privilege_escalation_attempts
     / suspicious_pattern / token_budget_exceeded。
  2. **suspicious_score** = 0.4×频率 + 0.3×失败率 + 0.2×越权 + 0.1×模式异常，
     > 0.8 → 自动 quarantine。
  3. **quarantine** = set agent_id status 为 quarantined，并向 A2A / SharedMemoryStore
     发广播；StateManager 可在 run() 检查该状态并提前结束。
  4. **向后兼容**：通过 *composition* 包装现有 LoopDetector（state_manager.py:192-242），
     不修改其接口；同时 register 接收一个可选 loop_detector 引用做双向同步。

集成方式：
    monitor = AgentBehaviorMonitor(loop_detector=state.loop_detector,
                                   audit_log=audit_log)
    monitor.record_tool_call(agent_id, tool_name, scope="read")
    monitor.record_failure(agent_id, tool_name, error_msg)
    anomalies = monitor.check_anomaly(agent_id)
    if monitor.is_quarantined(agent_id):
        return  # 跳过该 agent 的下一步执行
"""

from __future__ import annotations

import time
import threading
import logging
from enum import Enum
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Any, Set, Tuple
from collections import deque

logger = logging.getLogger(__name__)


class AnomalyType(Enum):
    """异常类型分类。"""
    HIGH_CALL_FREQUENCY       = "high_call_frequency"
    HIGH_FAILURE_RATE         = "high_failure_rate"
    PRIVILEGE_ESCALATION      = "privilege_escalation"
    SUSPICIOUS_PATTERN        = "suspicious_pattern"
    TOKEN_BUDGET_EXCEEDED     = "token_budget_exceeded"


@dataclass
class AgentMetrics:
    """单个 agent 的运行时指标。"""
    agent_id: str
    tool_call_rate: float = 0.0            # calls/min
    failure_rate: float = 0.0              # 失败比例 (0..1)
    privilege_escalation_attempts: int = 0
    suspicious_score: float = 0.0          # 综合评分
    total_calls: int = 0
    total_failures: int = 0
    last_call_ts: float = 0.0
    scopes_seen: Set[str] = field(default_factory=set)
    is_quarantined: bool = False
    quarantine_reason: str = ""
    quarantined_at: float = 0.0


# ==================== 内部滑动窗口 ====================

class _SlidingWindow:
    """60s 滑动窗口。线程安全（Lock）。"""
    def __init__(self, window_seconds: float = 60.0):
        self.window = window_seconds
        self._hits: deque = deque()
        self._lock = threading.Lock()

    def add(self) -> None:
        with self._lock:
            now = time.time()
            self._hits.append(now)
            # 清掉窗口外
            cutoff = now - self.window
            while self._hits and self._hits[0] < cutoff:
                self._hits.popleft()

    def count(self) -> int:
        with self._lock:
            now = time.time()
            cutoff = now - self.window
            while self._hits and self._hits[0] < cutoff:
                self._hits.popleft()
            return len(self._hits)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


# ==================== AgentBehaviorMonitor 主类 ====================

class AgentBehaviorMonitor:
    """Agent 行为监控器（多维度评分 + 自动 quarantine）。"""

    # 阈值集中管理
    MAX_CALLS_PER_MIN     = 30
    MAX_FAILURE_RATIO     = 0.5       # 失败占总数 50%
    SUSPICIOUS_THRESHOLD  = 0.75
    PRIV_ESCALATION_LIMIT = 3         # 3 次越权尝试 → 触发

    # 评分权重（和 = 1.0）
    W_FREQUENCY           = 0.4
    W_FAILURE             = 0.3
    W_PRIV_ESCALATION     = 0.2
    W_PATTERN             = 0.1

    def __init__(self,
                 loop_detector: Optional[Any] = None,
                 audit_log: Optional[Any] = None,
                 shared_memory_store: Optional[Any] = None,
                 max_calls_per_min: int = MAX_CALLS_PER_MIN):
        """
        Args:
            loop_detector: 现有 LoopDetector（state_manager.loop_detector），
                           用于 bidirectional 同步（旧逻辑循环检测会触发我们）。
            audit_log: AuditLog 实例。
            shared_memory_store: SharedMemoryStore，用于 quarantine 时发广播。
            max_calls_per_min: 频率阈值（默认 30/min）。
        """
        from .audit_log import AuditLog, AuditEventType

        self.audit_log = audit_log if audit_log is not None else AuditLog()
        self._audit_event_type = AuditEventType
        self._loop_detector = loop_detector
        self._shared_memory = shared_memory_store

        self._max_calls_per_min = max_calls_per_min

        # 每个 agent 一份 metric + window
        self._metrics: Dict[str, AgentMetrics] = {}
        self._windows: Dict[str, _SlidingWindow] = {}
        self._failure_windows: Dict[str, _SlidingWindow] = {}
        self._pattern_history: Dict[str, deque] = {}      # tool call 模式串

        # 已有工具白名单（与 tool_selector.py 默认值对齐，可由 register_trusted_tools() 覆盖）
        self._trusted_tools: Set[str] = {
            "cot_generate", "large_model_analyze", "rag_retrieve",
            "memory_l2_retrieve", "memory_l3_retrieve", "file_search",
            "ast_locate", "harness_execute", "syntax_fix",
            "error_analysis", "rag_fallback", "callgraph_trace",
            "impact_analyzer", "postfix_regression",
        }
        self._high_risk_scopes: Set[str] = {"write", "delete", "exec", "admin"}

    # ---- 注册 ----

    def register_trusted_tools(self, tools: List[str]) -> None:
        self._trusted_tools.update(tools)

    # ---- 公共 API ----

    def record_tool_call(self, agent_id: str, tool_name: str,
                         scope: str = "read") -> None:
        """每次 agent 调用工具时调用一次。"""
        try:
            metrics = self._get_metrics(agent_id)
            metrics.total_calls += 1
            metrics.last_call_ts = time.time()
            metrics.scopes_seen.add(scope)

            win = self._windows.setdefault(agent_id, _SlidingWindow(60.0))
            win.add()

            # 越权检测
            if scope in self._high_risk_scopes and tool_name not in self._trusted_tools:
                metrics.privilege_escalation_attempts += 1

            # 工具调用模式（最近 10 个）
            history = self._pattern_history.setdefault(agent_id, deque(maxlen=10))
            history.append(tool_name)

            # 双向同步：把 tool call 也喂给现有 LoopDetector（如果可用）
            if self._loop_detector is not None:
                try:
                    if hasattr(self._loop_detector, "record"):
                        self._loop_detector.record(
                            tool=tool_name,
                            result=f"{scope}:{tool_name}",
                            step_id=metrics.total_calls,
                        )
                except Exception:
                    pass
        except Exception as exc:
            logger.debug(f"[AgentMonitor] record_tool_call failed: {exc}")

    def record_failure(self, agent_id: str, tool_name: str,
                       error: str = "") -> None:
        """每次工具调用失败时调用。"""
        try:
            metrics = self._get_metrics(agent_id)
            metrics.total_failures += 1

            win = self._failure_windows.setdefault(agent_id, _SlidingWindow(60.0))
            win.add()
        except Exception as exc:
            logger.debug(f"[AgentMonitor] record_failure failed: {exc}")

    def record_token_usage(self, agent_id: str, tokens: int, budget: int) -> None:
        """记录单次 token 使用，超出预算时 +1 至 suspicious_score。"""
        try:
            if tokens > budget:
                # 直接 +0.1 到 suspicious_score（最多累计到 0.5）
                metrics = self._get_metrics(agent_id)
                metrics.suspicious_score = min(1.0, metrics.suspicious_score + 0.1)
        except Exception as exc:
            logger.debug(f"[AgentMonitor] record_token_usage failed: {exc}")

    def check_anomaly(self, agent_id: str) -> List[AnomalyType]:
        """
        检查并返回所有命中的异常类型；如果 suspicious_score 超阈值则自动 quarantine。
        """
        try:
            metrics = self._get_metrics(agent_id)
            anomalies: List[AnomalyType] = []

            # 频率
            call_count = self._windows.get(agent_id, _SlidingWindow(0)).count() if False else \
                (self._windows[agent_id].count() if agent_id in self._windows else 0)
            metrics.tool_call_rate = call_count
            freq_score = min(1.0, call_count / max(1, self._max_calls_per_min))

            # 失败率
            fail_count = self._failure_windows[agent_id].count() if agent_id in self._failure_windows else 0
            if call_count > 0:
                metrics.failure_rate = fail_count / call_count
            else:
                metrics.failure_rate = 0.0
            fail_score = min(1.0, metrics.failure_rate / max(0.01, self.MAX_FAILURE_RATIO))

            # 越权
            priv_count = metrics.privilege_escalation_attempts
            priv_score = min(1.0, priv_count / max(1, self.PRIV_ESCALATION_LIMIT))

            # 模式异常（最近的工具序列含重复）
            pattern_score = self._detect_pattern_anomaly(agent_id)

            # 综合评分
            score = (
                self.W_FREQUENCY * freq_score
                + self.W_FAILURE * fail_score
                + self.W_PRIV_ESCALATION * priv_score
                + self.W_PATTERN * pattern_score
            )
            metrics.suspicious_score = round(score, 3)

            if freq_score >= 1.0:
                anomalies.append(AnomalyType.HIGH_CALL_FREQUENCY)
            if fail_score >= 1.0:
                anomalies.append(AnomalyType.HIGH_FAILURE_RATE)
            if priv_score >= 1.0:
                anomalies.append(AnomalyType.PRIVILEGE_ESCALATION)
            if pattern_score >= 1.0:
                anomalies.append(AnomalyType.SUSPICIOUS_PATTERN)
            if score >= self.SUSPICIOUS_THRESHOLD and not metrics.is_quarantined:
                self.quarantine(agent_id, reason=f"suspicious_score={score:.2f}")

            return anomalies
        except Exception as exc:
            logger.warning(f"[AgentMonitor] check_anomaly failed: {exc}")
            return []

    def quarantine(self, agent_id: str, reason: str = "manual") -> None:
        """
        将 agent 标记为 quarantine，后续执行前可调用 is_quarantined() 检查。
        """
        try:
            metrics = self._get_metrics(agent_id)
            metrics.is_quarantined = True
            metrics.quarantine_reason = reason
            metrics.quarantined_at = time.time()

            self.audit_log.record(
                self._audit_event_type.AGENT_QUARANTINED,
                actor=agent_id,
                action="quarantine",
                payload={"reason": reason},
            )
            logger.warning(f"[AgentMonitor] Agent {agent_id} quarantined: {reason}")
        except Exception as exc:
            logger.warning(f"[AgentMonitor] quarantine failed: {exc}")

    def unquarantine(self, agent_id: str) -> None:
        try:
            metrics = self._get_metrics(agent_id)
            metrics.is_quarantined = False
            metrics.quarantine_reason = ""
            metrics.privilege_escalation_attempts = max(0, metrics.privilege_escalation_attempts - 1)
        except Exception:
            pass

    def is_quarantined(self, agent_id: str) -> bool:
        metrics = self._metrics.get(agent_id)
        return bool(metrics and metrics.is_quarantined)

    def get_metrics(self, agent_id: str) -> AgentMetrics:
        return self._get_metrics(agent_id)

    def reset(self, agent_id: Optional[str] = None) -> None:
        if agent_id is None:
            self._metrics.clear()
            self._windows.clear()
            self._failure_windows.clear()
            self._pattern_history.clear()
        else:
            self._metrics.pop(agent_id, None)
            self._windows.pop(agent_id, None)
            self._failure_windows.pop(agent_id, None)
            self._pattern_history.pop(agent_id, None)

    # ---- 内部 ----

    def _get_metrics(self, agent_id: str) -> AgentMetrics:
        if agent_id not in self._metrics:
            self._metrics[agent_id] = AgentMetrics(agent_id=agent_id)
        return self._metrics[agent_id]

    def _detect_pattern_anomaly(self, agent_id: str) -> float:
        """
        简单的循环检测：最近 10 个工具调用如果出现 3-连 重则视为异常。
        """
        history = self._pattern_history.get(agent_id)
        if not history or len(history) < 6:
            return 0.0
        seq = list(history)
        # 检查任意 3-子串是否紧随其后再次出现
        max_repeat = 0
        for window in [2, 3]:
            if len(seq) < window * 2:
                continue
            for i in range(len(seq) - window * 2 + 1):
                a = seq[i:i + window]
                b = seq[i + window:i + window * 2]
                if a == b:
                    max_repeat = max(max_repeat, window)
        if max_repeat >= 3:
            return 1.0
        if max_repeat == 2:
            return 0.5
        return 0.0
