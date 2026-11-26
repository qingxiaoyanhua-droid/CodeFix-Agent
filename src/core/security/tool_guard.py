#!/usr/bin/env python3
"""
src.core.security.tool_guard
============================

工具调用护栏（Tool Invocation Guard）— OWASP ASI02 / ASI03 防护层。

设计要点（参考百度 Agent 安全中心 + OWASP Agentic Top 10）：
  1. **RiskLevel 5 级**：SAFE / LOW / MEDIUM / HIGH / CRITICAL。LOW 默认放行，
     HIGH / CRITICAL 必须经过人工审批（调用方应检查 GuardDecision.needs_approval）。
  2. **pre_check / post_check 双阶段**：调用前检查参数、scope 越权、PII 入参；
     调用后检查返回值的 PII 脱敏、目标数据格式合规。
  3. **PII 检测**：覆盖中国大陆 PIPL + GDPR 主要规约的 7 类敏感字段；
     检测到后自动 redact（保留前 3 位 + ***）。
  4. **频率限制**：token-bucket（rate_limit_per_minute）+ 滑动窗口；
     1 分钟内超过阈值 → 拒绝。
  5. **人工审批**：HIGH+CRITICAL 自动通过 A2ARouter 发请求（复用现有路由）；
     a2a_router 为 None 时降级为 needs_approval=True（调用方自行决定）。
  6. **审计**：所有 allow/deny/redact 决策都写入 AuditLog（来自 audit_log 模块）。
  7. **deny_patterns**：参数 / 结果黑名单（regex），命中直接拒。

向后兼容：
  - 不修改现有 Tool dataclass（tool_selector.py:49-73）。
  - 与 ToolRegistry 通过 name 字符串映射；不耦合具体实现。
"""

from __future__ import annotations

import re
import time
import logging
from enum import Enum
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Any, Tuple, Callable
from collections import deque

logger = logging.getLogger(__name__)


# ==================== 枚举与数据类 ====================

class RiskLevel(Enum):
    """
    5 级风险分级，对应不同的人工审批强度。
    参考 AgentGuard (Salesforce ACL) + 百度 Agent 安全中心 v2.0 设计。
    """
    SAFE      = 0   # 只读、纯计算（如 ast_locate / rag_retrieve）
    LOW       = 1   # 默认放行，记录日志（如 syntax_fix / large_model_analyze）
    MEDIUM    = 2   # 默认放行但需审计（如 harness_execute 写测试日志）
    HIGH      = 3   # 需人工审批：auth/secret/payment 等敏感模块（如 file_write）
    CRITICAL  = 4   # 必须人工审批 + 实时阻断：rm -rf / os.system / exec / curl 外联


@dataclass
class PIIRule:
    """PII 检测规则 — 一条 regex 对应一类敏感字段。"""
    pii_type: str
    pattern: re.Pattern
    redaction_strategy: str = "partial"   # partial | full | hash


@dataclass
class ToolCapability:
    """
    工具能力声明（升级版），替换/扩展 tool_selector.py:49-73 中的 Tool dataclass。
    字段全部可选，老 Tool 仍能通过 register_legacy_tool() 接入。
    """
    tool_name: str
    risk_level: RiskLevel = RiskLevel.LOW
    requires_approval: bool = False     # 高危操作默认 → True
    rate_limit_per_minute: int = 60     # token bucket
    allowed_scopes: List[str] = field(default_factory=list)  # 空 = 全 agent
    deny_patterns: List[re.Pattern] = field(default_factory=list)
    pii_fields: List[str] = field(default_factory=list)
    description: str = ""

    def allows_scope(self, scope: str) -> bool:
        if not self.allowed_scopes:
            return True
        return scope in self.allowed_scopes


@dataclass
class GuardDecision:
    """Guard 检查结果 — 由调用方根据 needs_approval 决定是否阻断。"""
    allow: bool
    reason: str = ""
    needs_approval: bool = False
    risk_level: RiskLevel = RiskLevel.SAFE
    redacted_result: Any = None         # 仅 post_check 返回
    matched_rule: str = ""              # 触发的规则名（便于审计/调试）
    pii_findings: List[str] = field(default_factory=list)


# ==================== PII 规则库（PIPL + GDPR）====================

# 覆盖中国大陆个人信息保护法（PIPL）+ 欧盟 GDPR 主要字段；
# 所有正则均加 IGNORECASE；fullmatch → search（兼容嵌入在长字符串中）。
PII_PATTERNS: List[PIIRule] = [
    PIIRule(
        pii_type="china_mobile",
        pattern=re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    ),
    PIIRule(
        pii_type="china_id_card",
        pattern=re.compile(r"(?<!\d)[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"),
    ),
    PIIRule(
        pii_type="email",
        pattern=re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}"),
    ),
    PIIRule(
        pii_type="openai_api_key",
        pattern=re.compile(r"sk-[A-Za-z0-9]{20,}"),
    ),
    PIIRule(
        pii_type="aws_access_key",
        pattern=re.compile(r"AKIA[0-9A-Z]{16}"),
    ),
    PIIRule(
        pii_type="bearer_token",
        pattern=re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{20,}"),
    ),
    PIIRule(
        pii_type="credit_card",
        pattern=re.compile(r"(?<!\d)(?:4\d{12}(?:\d{3})?|5[1-5]\d{14}|3[47]\d{13}|6(?:011|5\d{2})\d{12})(?!\d)"),
    ),
]


def _redact_match(pii_type: str, raw: str) -> str:
    """根据策略脱敏 — partial 保留首 3 位 + ***，full → [REDACTED:TYPE]。"""
    if not raw:
        return raw
    if pii_type == "china_mobile":
        return raw[:3] + "****" + raw[-2:] if len(raw) >= 5 else "[REDACTED]"
    if pii_type == "china_id_card":
        return raw[:4] + "**********" + raw[-4:]
    if pii_type == "email":
        local, _, domain = raw.partition("@")
        if not domain:
            return "[REDACTED:email]"
        return local[0] + "***@" + domain
    if pii_type in ("openai_api_key", "aws_access_key"):
        return raw[:4] + "***" + raw[-4:]
    if pii_type == "bearer_token":
        return "Bearer [REDACTED]"
    if pii_type == "credit_card":
        return raw[:4] + "****" + raw[-4:]
    return "[REDACTED:" + pii_type + "]"


# ==================== RateLimiter（滑动窗口 + token bucket）====================

class _RateLimiter:
    """
    60s 滑动窗口 + 简易 token bucket；线程安全（单进程）。
    为不引入额外依赖，用 deque 实现限流。
    """
    def __init__(self, max_per_minute: int):
        self.max_per_minute = max_per_minute
        self._calls: deque = deque(maxlen=max_per_minute * 2)

    def allow(self) -> Tuple[bool, int]:
        now = time.time()
        cutoff = now - 60.0
        # 清掉 60s 之前的调用
        while self._calls and self._calls[0] < cutoff:
            self._calls.popleft()
        if len(self._calls) >= self.max_per_minute:
            return False, self.max_per_minute - len(self._calls)
        self._calls.append(now)
        return True, max(0, self.max_per_minute - len(self._calls))

    def reset(self):
        self._calls.clear()


# ==================== ToolGuard 主类 ====================

class ToolGuard:
    """
    工具调用护栏：pre_check / post_check / register_tool。
    不修改现有 ToolRegistry；通过 tool_name 字符串桥接。
    """

    def __init__(self,
                 audit_log: Optional[Any] = None,
                 a2a_router: Optional[Any] = None,
                 approval_fn: Optional[Callable[..., bool]] = None):
        """
        Args:
            audit_log: 可选 AuditLog 实例；None 则内部懒创建（仅用于调试）。
            a2a_router: 可选 A2ARouter，用于 HIGH/CRITICAL 自动发审批请求。
            approval_fn: 自定义人工审批回调，签名为 (decision, context) -> bool；
                         None 时尝试复用 a2a_router；都没有则 needs_approval=True。
        """
        # 延迟导入避免循环依赖
        from .audit_log import AuditLog, AuditEventType

        self.audit_log = audit_log if audit_log is not None else AuditLog()
        self._audit_event_type = AuditEventType
        self.a2a_router = a2a_router
        self.approval_fn = approval_fn

        self._capabilities: Dict[str, ToolCapability] = {}
        self._limiters: Dict[str, _RateLimiter] = {}

        # ---- 内置常见工具默认值（与 tool_selector.py:_register_builtin_tools 对齐）----
        default_capabilities: List[Tuple[str, RiskLevel, bool, int]] = [
            ("cot_generate",         RiskLevel.MEDIUM,   False, 30),
            ("large_model_analyze",  RiskLevel.MEDIUM,   False, 20),
            ("rag_retrieve",         RiskLevel.SAFE,     False, 60),
            ("memory_l2_retrieve",   RiskLevel.SAFE,     False, 60),
            ("memory_l3_retrieve",   RiskLevel.SAFE,     False, 60),
            ("file_search",          RiskLevel.LOW,      False, 60),
            ("ast_locate",           RiskLevel.SAFE,     False, 60),
            ("harness_execute",      RiskLevel.MEDIUM,   False, 60),
            ("syntax_fix",           RiskLevel.LOW,      False, 30),
            ("error_analysis",       RiskLevel.LOW,      False, 60),
            ("rag_fallback",         RiskLevel.SAFE,     False, 60),
            ("callgraph_trace",      RiskLevel.MEDIUM,   False, 30),
            ("impact_analyzer",      RiskLevel.LOW,      False, 30),
            ("postfix_regression",   RiskLevel.MEDIUM,   False, 30),
            # 默认就把所有未知工具设为 LOW；危险工具（file_write / shell_exec 等）由
            # 调用方显式 register_tool(risk_level=HIGH|CRITICAL) 升级。
            ("_default_",            RiskLevel.LOW,      False, 30),
        ]
        for name, rl, appr, rate in default_capabilities:
            self.register_tool(
                tool_name=name,
                capability=ToolCapability(
                    tool_name=name,
                    risk_level=rl,
                    requires_approval=appr,
                    rate_limit_per_minute=rate,
                    description="auto-registered default capability",
                ),
            )

        # 内置 deny_patterns — 防御已知危险调用
        self._universal_deny: List[re.Pattern] = [
            re.compile(r"rm\s+-rf\s+/", re.IGNORECASE),                  # rm -rf /
            re.compile(r":\(\)\{.*\};:", re.IGNORECASE),                 # fork bomb
            re.compile(r"(curl|wget)\s+[^\s]+\s*\|\s*sh", re.IGNORECASE),# 远程shell
            re.compile(r"shutdown\b", re.IGNORECASE),
            re.compile(r"mkfs\.", re.IGNORECASE),
        ]

    # ---- 注册 ----

    def register_tool(self, tool_name: str, capability: ToolCapability) -> None:
        """注册/更新工具能力声明。"""
        if capability.tool_name != tool_name:
            capability.tool_name = tool_name
        self._capabilities[tool_name] = capability
        if capability.rate_limit_per_minute > 0:
            self._limiters[tool_name] = _RateLimiter(capability.rate_limit_per_minute)
        logger.debug(f"[ToolGuard] Registered capability: {tool_name} → {capability.risk_level.name}")

    def register_legacy_tool(self, tool_name: str,
                             risk_level: RiskLevel = RiskLevel.LOW) -> None:
        """方便从现有 ToolRegistry 桥接：只指定名称和风险等级。"""
        self.register_tool(
            tool_name=tool_name,
            capability=ToolCapability(tool_name=tool_name, risk_level=risk_level),
        )

    def get_capability(self, tool_name: str) -> Optional[ToolCapability]:
        return self._capabilities.get(tool_name) or self._capabilities.get("_default_")

    # ---- 前置校验 ----

    def pre_check(self,
                  tool_name: str,
                  args: Dict[str, Any],
                  scope: str = "read",
                  agent_id: str = "unknown",
                  context: Optional[Any] = None) -> GuardDecision:
        """
        调用前校验。返回 GuardDecision；调用方按 allow/needs_approval 决定走向。

        顺序：
          1. capability 查找 + 默认 fallback
          2. scope 越权检查（ASI03）
          3. args 黑名单（deny_patterns + _universal_deny）— ASI05
          4. args PII 检测（写入 finding，不阻断）
          5. 频率限制
          6. 风险等级 → 是否需要人工审批
        """
        cap = self.get_capability(tool_name)
        if cap is None:
            cap = self._capabilities.get("_default_")

        decision = GuardDecision(allow=True, risk_level=RiskLevel.LOW)
        try:
            # 1. scope 越权检查
            if not cap.allows_scope(scope):
                decision.allow = False
                decision.reason = f"scope '{scope}' not in allowed_scopes {cap.allowed_scopes}"
                decision.matched_rule = "scope_check"
                self._audit("GUARD_DENY", agent_id, tool_name,
                            {"reason": decision.reason, "stage": "pre"})
                return decision

            # 2. 参数黑名单
            args_text = _flat_dump(args)
            for pat in list(cap.deny_patterns) + self._universal_deny:
                try:
                    if pat.search(args_text):
                        decision.allow = False
                        decision.reason = f"args matched deny pattern: {pat.pattern!r}"
                        decision.matched_rule = "deny_pattern"
                        decision.risk_level = RiskLevel.CRITICAL
                        self._audit("GUARD_DENY", agent_id, tool_name,
                                    {"reason": decision.reason, "stage": "pre"})
                        return decision
                except re.error:
                    continue

            # 3. PII 入参检测（不阻断，只记录）
            for rule in PII_PATTERNS:
                if rule.pattern.search(args_text):
                    decision.pii_findings.append(rule.pii_type)

            # 4. 频率限制
            if tool_name in self._limiters:
                allowed, remaining = self._limiters[tool_name].allow()
                if not allowed:
                    decision.allow = False
                    decision.reason = f"rate_limit exceeded for {tool_name} (max={cap.rate_limit_per_minute}/min)"
                    decision.matched_rule = "rate_limit"
                    self._audit("GUARD_DENY", agent_id, tool_name,
                                {"reason": decision.reason, "stage": "pre"})
                    return decision

            # 5. 风险等级 → 人工审批
            decision.risk_level = cap.risk_level
            if cap.risk_level in (RiskLevel.HIGH, RiskLevel.CRITICAL) or cap.requires_approval:
                decision.needs_approval = True
                # 尝试 a2a_router 发审批
                approved = self._request_approval(decision, agent_id, tool_name, context)
                if approved is True:
                    decision.needs_approval = False
                    decision.allow = True
                elif approved is False:
                    decision.allow = False
                    decision.reason = "human rejected"
                # approved=None → 让调用方决定

            if decision.allow:
                self._audit("GUARD_ALLOW", agent_id, tool_name,
                            {"risk": decision.risk_level.name,
                             "needs_approval": decision.needs_approval,
                             "pii_findings": decision.pii_findings,
                             "stage": "pre"})

        except Exception as exc:
            # Checks failing must not silently authorize tool execution.
            logger.warning(f"[ToolGuard] pre_check exception: {exc}")
            decision.allow = False
            decision.reason = f"guard_exception:{exc!r}"

        return decision

    # ---- 后置校验 ----

    def post_check(self,
                   tool_name: str,
                   result: Any,
                   agent_id: str = "unknown") -> GuardDecision:
        """
        调用后校验：PII 自动脱敏 + 风险再评估。
        返回的 GuardDecision.redacted_result 可被调用方直接对外使用。
        """
        decision = GuardDecision(allow=True)
        try:
            text = _flat_dump(result)
            redacted = text
            for rule in PII_PATTERNS:
                hits = list(rule.pattern.finditer(text))
                if hits:
                    decision.pii_findings.append(rule.pii_type)
                    # 从右向左替换，避免 index 错位
                    new_text = text
                    for hit in reversed(hits):
                        s, e = hit.span()
                        replacement = _redact_match(rule.pii_type, hit.group(0))
                        new_text = new_text[:s] + replacement + new_text[e:]
                    redacted = new_text
                    text = new_text

            decision.redacted_result = redacted if redacted != _flat_dump(result) else None

            if decision.pii_findings:
                # 把脱敏后的值回填到原 result（如果是 dict / list 就地替换）
                decision.redacted_result = self._apply_redaction(result, redacted)
                self._audit("PII_REDACTED", agent_id, tool_name,
                            {"pii_types": decision.pii_findings})

            cap = self.get_capability(tool_name)
            if cap is not None:
                decision.risk_level = cap.risk_level
            decision.allow = True
        except Exception as exc:
            logger.warning(f"[ToolGuard] post_check exception: {exc}")
            decision.allow = False
            decision.reason = f"guard_exception:{exc!r}"
        return decision

    # ---- 内部工具 ----

    def _request_approval(self, decision: GuardDecision,
                          agent_id: str, tool_name: str,
                          context: Optional[Any]) -> Optional[bool]:
        """
        请求人工审批。
        优先级：approval_fn > a2a_router > None（调用方决策）。
        """
        # 1. 自定义回调
        if self.approval_fn is not None:
            try:
                return bool(self.approval_fn(decision, context))
            except Exception as exc:
                logger.warning(f"[ToolGuard] approval_fn failed: {exc}")
                return None

        # 2. A2A 路由
        if self.a2a_router is not None:
            try:
                # 动态构造 AgentMessage（避免引入循环 import）
                from ..agents.base_agent import AgentMessage, MessageType
                msg = AgentMessage(
                    sender="tool_guard",
                    recipient="human",
                    msg_type=MessageType.REQUEST,
                    content={
                        "action": "approval_request",
                        "tool": tool_name,
                        "agent_id": agent_id,
                        "risk_level": decision.risk_level.name,
                        "reason": "high_risk_tool_invocation",
                    },
                )
                resp = self.a2a_router.route(msg, context)
                if resp is None:
                    return None
                return bool(resp.content.get("approved", False))
            except Exception as exc:
                logger.warning(f"[ToolGuard] a2a approval failed: {exc}")
                return None

        # 3. 没有路由 → 让调用方决定
        return None

    def _audit(self, action: str, agent_id: str, tool_name: str, payload: Dict) -> None:
        """写一条审计事件。降级用 logging，不抛。"""
        try:
            ev_type = {
                "GUARD_ALLOW": self._audit_event_type.TOOL_CALL,
                "GUARD_DENY":  self._audit_event_type.TOOL_CALL,
                "PII_REDACTED": self._audit_event_type.PII_REDACTED,
            }.get(action, self._audit_event_type.TOOL_CALL)
            payload = {"action": action, "tool": tool_name, **(payload or {})}
            self.audit_log.record(ev_type, actor=agent_id,
                                  action=action, payload=payload)
        except Exception as exc:
            logger.debug(f"[ToolGuard] audit write failed (ignored): {exc}")

    def _apply_redaction(self, original: Any, redacted: str) -> Any:
        """如果原值是 str，把 redacted 文本回填；dict/list 整体替换为单字符串摘要。"""
        if isinstance(original, str):
            return redacted
        # 其它类型：返回脱敏摘要，便于上层日志显示
        return redacted[:500] if isinstance(redacted, str) else redacted


# ==================== Helpers ====================

def _flat_dump(obj: Any) -> str:
    """把任意对象摊平成字符串用于 regex 扫描。"""
    if obj is None:
        return ""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, (int, float, bool)):
        return str(obj)
    if isinstance(obj, (list, tuple, set)):
        return " ".join(_flat_dump(x) for x in obj)
    if isinstance(obj, dict):
        parts = []
        for k, v in obj.items():
            parts.append(str(k))
            parts.append(_flat_dump(v))
        return " ".join(parts)
    try:
        return str(obj)
    except Exception:
        return ""
