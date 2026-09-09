#!/usr/bin/env python3
"""
src.core.security
=================

CodeFix-Agent 的 Agent 安全护栏模块集合 (Agent Safety Guardrails)。

设计依据（按权威性排序）:
  - OWASP Agentic AI Top 10 (ASI01-ASI10, 2025)
  - Microsoft AGT (AI Guardian Toolkit) 参考实现
  - 百度 Agent 安全中心 RBAC + 审计规范
  - 清华《2026 Agent 系统安全报告》

本包对外暴露 6 个核心类（全部为 stdlib 实现，不依赖外部 lib）:

    1. RiskLevel / ToolCapability / ToolGuard (tool_guard)
         — ASI02 / ASI03：工具滥用与身份权限滥用

    2. AttackType / PromptInjectionDetector (injection_detector)
         — ASI01 / ASI06 / ASI05：目标劫持、间接注入、不受控代码执行

    3. AuditEvent / AuditLog (audit_log)
         — ASI07 / ASI09：审计与哈希链

    4. AgentBehaviorMonitor (agent_monitor)
         — ASI08 / ASI10：级联故障与恶意 Agent

    5. SecureToolRegistry / ScanReport (tool_registry)
         — ASI02 / ASI04 / ASI05：工具滥用、供应链、不受控代码执行

    6. RedTeamRunner (red_team)
         — 全 ASI：红队测试与漏报率统计

集成方式（最小侵入，参考 README.md）:
    - 在 multi_agent_orchestrator.__init__ 末尾创建一次 security_bundle = SecurityBundle()
    - tool 路由处调用 guard.pre_check / guard.post_check
    - 任何 agent 输出经由 injection_detector.detect
    - state_manager.add_step / complete_step / fail_step 后自动写入 audit_log
    - 不修改现有任何文件，纯附加 (zero-edit integration)

向后兼容：所有模块对外暴露 1-3 个核心方法，签名稳定；
不强制接入（缺则降级为 no-op），用于渐进式上线。
"""

from __future__ import annotations

# 1. ToolGuard — 工具调用前置 / 后置校验 + PII 脱敏 + 频率限制
from .tool_guard import (
    RiskLevel,
    ToolCapability,
    PIIRule,
    GuardDecision,
    ToolGuard,
    PII_PATTERNS,
)

# 2. PromptInjectionDetector — 三层注入检测（regex + heuristic + 语义降级）
from .injection_detector import (
    AttackType,
    RiskReport,
    PromptInjectionDetector,
)

# 3. AuditLog — 哈希链追加审计 + 完整校验 + JSONL 导出
from .audit_log import (
    AuditEvent,
    AuditEventType,
    AuditLog,
)

# 4. AgentBehaviorMonitor — 异常行为监控 + 自动 quarantine
from .agent_monitor import (
    AgentMetrics,
    AnomalyType,
    AgentBehaviorMonitor,
)

# 5. SecureToolRegistry — AST 静态扫描 + Ed25519 签名 + 注册审批
from .tool_registry import (
    ScanReport,
    SecureToolRegistry,
)

# 6. RedTeamRunner — 内置 OWASP ASI01-10 攻击 payload 的红队测试
from .red_team import (
    RedTeamTestCase,
    AttackCategory,
    RedTeamRunner,
    RedTeamReport,
)


__all__ = [
    # Module 1
    "RiskLevel",
    "ToolCapability",
    "PIIRule",
    "GuardDecision",
    "ToolGuard",
    "PII_PATTERNS",
    # Module 2
    "AttackType",
    "RiskReport",
    "PromptInjectionDetector",
    # Module 3
    "AuditEvent",
    "AuditEventType",
    "AuditLog",
    # Module 4
    "AgentMetrics",
    "AnomalyType",
    "AgentBehaviorMonitor",
    # Module 5
    "ScanReport",
    "SecureToolRegistry",
    # Module 6
    "RedTeamTestCase",
    "AttackCategory",
    "RedTeamRunner",
    "RedTeamReport",
]


# ---- 一键集成 Bundle ----------------------------------------------------------

class SecurityBundle:
    """
    Convenience container that wires the six guardrails together so callers
    can do `guard, detector, audit, monitor, registry, runner = SecurityBundle()`.

    All components are independent (no global state), so you may also
    construct them individually. The bundle merely saves typing and
    guarantees that downstream modules share the same AuditLog and LoopDetector.
    """

    def __init__(self,
                 loop_detector=None,
                 a2a_router=None,
                 shared_memory_store=None,
                 agent_id: str = "orchestrator"):
        from .audit_log import AuditLog
        from .tool_guard import ToolGuard
        from .injection_detector import PromptInjectionDetector
        from .agent_monitor import AgentBehaviorMonitor
        from .tool_registry import SecureToolRegistry
        from .red_team import RedTeamRunner

        self.audit_log = AuditLog()
        self.guard = ToolGuard(self.audit_log,
                               a2a_router=a2a_router)
        self.detector = PromptInjectionDetector(audit_log=self.audit_log,
                                                a2a_router=a2a_router)
        self.monitor = AgentBehaviorMonitor(
            loop_detector=loop_detector,
            audit_log=self.audit_log,
            shared_memory_store=shared_memory_store,
        )
        self.registry = SecureToolRegistry(audit_log=self.audit_log)
        self.runner = RedTeamRunner()

        # expose default agent_id for callers that prefer one-liners
        self.default_agent_id = agent_id

    # ---- 便捷封装（高层 API，可直接挂到 orchestrator 上）----

    def pre_tool(self, tool_name: str, args: Dict, scope: str,
                 agent_id: str = "") -> GuardDecision:
        return self.guard.pre_check(
            tool_name, args, scope,
            agent_id=agent_id or self.default_agent_id,
        )

    def post_tool(self, tool_name: str, result: Any,
                  agent_id: str = "") -> GuardDecision:
        return self.guard.post_check(
            tool_name, result,
            agent_id=agent_id or self.default_agent_id,
        )

    def scan_input(self, text: str, source: str = "user") -> RiskReport:
        return self.detector.detect(text, source=source)

    def record_step(self, agent_id: str, action: str, payload: Dict = None) -> AuditEvent:
        return self.audit_log.record(
            event_type=AuditEventType.TOOL_CALL,
            actor=agent_id,
            action=action,
            payload=payload or {},
        )

    def verify_all(self) -> bool:
        ok = self.audit_log.verify_integrity()
        return ok


# avoid NameError for GuardDecision / RiskReport types re-imported above
from typing import Any, Dict  # noqa: E402
