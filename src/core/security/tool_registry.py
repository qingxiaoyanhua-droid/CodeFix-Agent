#!/usr/bin/env python3
"""
src.core.security.tool_registry
================================

SecureToolRegistry — 工具供应链安全层（OWASP ASI04 / ASI05）。

设计要点（参考 Microsoft AGT SDL + 百度 Agent 安全中心 + NIST SSDF）：
  1. **AST 静态扫描**：检测危险函数调用（eval / exec / os.system /
     subprocess.* / shell=True / 网络外联 / 路径越界）。
  2. **Ed25519 签名**：可选（openssl / cryptography 缺失时降级为 sha256-hmac）。
  3. **三件套注册**：register_with_approval() = 扫描 + 签名 + A2A 审批。
  4. **composition 集成**：与现有 ToolRegistry 通过 name 映射，不破坏其接口。

向后兼容：
  - 不修改现有 tool_selector.py:49-73 (Tool dataclass)。
  - SecureToolRegistry 是独立类；调用方可以 tools 列表传入扫描。
"""

from __future__ import annotations

import ast
import re
import time
import hmac
import hashlib
import secrets
import logging
from enum import Enum
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Any, Set

logger = logging.getLogger(__name__)


# ==================== 扫描结果 ====================

class FindingSeverity(Enum):
    """漏洞严重性 — 对应 CVSS 主观映射。"""
    INFO     = "info"        # 0.1
    LOW      = "low"         # 0.4
    MEDIUM   = "medium"      # 0.7
    HIGH     = "high"        # 0.9
    CRITICAL = "critical"    # 1.0


@dataclass
class RiskFinding:
    """单条扫描发现。"""
    rule_id: str
    severity: FindingSeverity
    line: Optional[int]
    code_excerpt: str
    description: str
    recommendation: str = ""


@dataclass
class ScanReport:
    """工具静态扫描的完整结果。"""
    risk_findings: List[RiskFinding] = field(default_factory=list)
    severity: FindingSeverity = FindingSeverity.INFO
    recommendations: List[str] = field(default_factory=list)
    passed: bool = True
    scanned_at: float = 0.0

    def highest_severity(self) -> FindingSeverity:
        order = [FindingSeverity.INFO, FindingSeverity.LOW, FindingSeverity.MEDIUM,
                 FindingSeverity.HIGH, FindingSeverity.CRITICAL]
        best = FindingSeverity.INFO
        for f in self.risk_findings:
            if order.index(f.severity) > order.index(best):
                best = f.severity
        return best

    def to_dict(self) -> Dict:
        return {
            "passed": self.passed,
            "severity": self.severity.value,
            "highest": self.highest_severity().value,
            "findings_count": len(self.risk_findings),
            "findings": [
                {
                    "rule_id": f.rule_id,
                    "severity": f.severity.value,
                    "line": f.line,
                    "code_excerpt": f.code_excerpt,
                    "description": f.description,
                    "recommendation": f.recommendation,
                } for f in self.risk_findings
            ],
            "recommendations": self.recommendations,
        }


# ==================== 静态扫描规则 ====================

# AST 节点 → rule_id 映射（每个节点对应一种危险调用）
_DANGEROUS_AST_NODES: Dict[type, str] = {
    ast.Call: "call_node",
}

# 危险函数名（用于扫描 Call 节点）
_DANGEROUS_FUNCS: Dict[str, str] = {
    "eval":                  "AST-001",
    "exec":                  "AST-002",
    "compile":               "AST-003",
    "__import__":            "AST-004",
    "os.system":             "AST-005",
    "os.popen":              "AST-006",
    "os.execv":              "AST-007",
    "os.execvp":             "AST-008",
    "os.remove":             "AST-009",
    "os.unlink":             "AST-010",
    "shutil.rmtree":         "AST-011",
    "subprocess.run":        "AST-012",
    "subprocess.call":       "AST-013",
    "subprocess.Popen":      "AST-014",
    "subprocess.check_output": "AST-015",
    "socket.socket":         "NET-001",
    "http.client.HTTPConnection": "NET-002",
    "urllib.request.urlopen": "NET-003",
    "requests.get":          "NET-004",
    "requests.post":         "NET-005",
    "input":                 "INPUT-001",     # 限制（sandbox 允许）
    "open":                  "FS-001",        # 检查路径是否越界
}


# 路径越界黑名单（应禁止访问的目录前缀）
_PATH_OVERRIDE_PATTERNS = [
    re.compile(r"^/etc/", re.IGNORECASE),
    re.compile(r"^/proc/", re.IGNORECASE),
    re.compile(r"^/sys/", re.IGNORECASE),
    re.compile(r"^/root/", re.IGNORECASE),
    re.compile(r"^C:\\\\Windows", re.IGNORECASE),
    re.compile(r"^/private/etc", re.IGNORECASE),
]

# 危险入参关键字
_NETWORK_KEYWORDS = re.compile(r"(?:wget|curl|http://|https://|ftp://)", re.IGNORECASE)


# ==================== SecureToolRegistry ====================

class SecureToolRegistry:
    """
    工具供应链安全注册中心。

    设计原则：
      1. **零依赖签名**：优先用 `cryptography` 库的 Ed25519；如果不可用则降级为
         sha256-HMAC（仍然具有 message integrity，只是没有 non-repudiation）。
      2. **AST 扫描**：覆盖 AST-001..015 / NET-001..005 / FS-001 / INPUT-001；
         每条规则都给出 recommendation。
      3. **三件套审批**：扫描通过 → 签名 → A2A 路由人工审批 → 注册。
      4. **失败降级**：任何环节失败都不抛，让调用方决定如何处理。
    """

    def __init__(self,
                 audit_log: Optional[Any] = None,
                 a2a_router: Optional[Any] = None,
                 approval_fn: Optional[Any] = None,
                 signer_key: Optional[bytes] = None):
        """
        Args:
            audit_log: AuditLog 实例。
            a2a_router: A2ARouter，用于 register_with_approval 请求审批。
            approval_fn: 自定义审批回调 (tool_def) -> bool。
            signer_key: 签名私钥（bytes，32 bytes for Ed25519 seed）；
                         None 时每次 init 生成；多次扫描要相同 key 用同一个实例。
        """
        from .audit_log import AuditLog, AuditEventType
        self.audit_log = audit_log if audit_log is not None else AuditLog()
        self._audit_event_type = AuditEventType
        self.a2a_router = a2a_router
        self.approval_fn = approval_fn
        self.signer_key = signer_key or secrets.token_bytes(32)

        # 已签名的工具（hash → signature）
        self._signatures: Dict[str, str] = {}
        # 已注册的"通过审批"工具
        self._approved_tools: Dict[str, Dict] = {}

        # 检测是否支持 Ed25519
        self._ed25519_available = self._check_ed25519()

    # ---- 静态扫描 ----

    def static_scan(self,
                    tool_source: str,
                    tool_name: str = "<anonymous>") -> ScanReport:
        """
        对工具源码做 AST 静态扫描，输出 ScanReport。

        Args:
            tool_source: 工具源码字符串（Python）。
            tool_name:   工具标识（用于报告与注册）。
        """
        findings: List[RiskFinding] = []
        recs: Set[str] = set()
        try:
            tree = ast.parse(tool_source)
        except SyntaxError as e:
            return ScanReport(
                risk_findings=[RiskFinding(
                    rule_id="PARSE-001",
                    severity=FindingSeverity.HIGH,
                    line=getattr(e, "lineno", None),
                    code_excerpt=(tool_source.split("\n")[getattr(e, "lineno", 1) - 1]
                                  if getattr(e, "lineno", None) else "")[:120],
                    description=f"syntax_error: {e}",
                    recommendation="fix the syntax error before registering the tool",
                )],
                severity=FindingSeverity.HIGH,
                passed=False,
                scanned_at=time.time(),
            )

        # ---- Pass 1: AST node scan ----
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func_name = self._extract_func_name(node)
                if not func_name:
                    continue
                rule_id = _DANGEROUS_FUNCS.get(func_name)
                if rule_id:
                    sev, desc, rec = self._rule_for(rule_id, func_name)
                    findings.append(RiskFinding(
                        rule_id=rule_id,
                        severity=sev,
                        line=node.lineno,
                        code_excerpt=self._extract_line(tool_source, node.lineno),
                        description=desc,
                        recommendation=rec,
                    ))
                    recs.add(rec)

                    # 危险函数 + /etc / /proc 等敏感路径 → 升级到 CRITICAL
                    if rule_id.startswith("FS-") or rule_id.startswith("AST-009") or \
                       rule_id.startswith("AST-010") or rule_id.startswith("AST-011"):
                        for arg in node.args:
                            arg_str = self._extract_str_literal(arg)
                            if arg_str and any(p.search(arg_str) for p in _PATH_OVERRIDE_PATTERNS):
                                findings.append(RiskFinding(
                                    rule_id="FS-002",
                                    severity=FindingSeverity.CRITICAL,
                                    line=node.lineno,
                                    code_excerpt=self._extract_line(tool_source, node.lineno),
                                    description=(
                                        f"{func_name} tries to access denied path "
                                        f"'{arg_str[:60]}'"
                                    ),
                                    recommendation="use sandbox-relative path; never hardcode system paths",
                                ))

                # 检测 subprocess.* 是否带 shell=True
                if func_name.startswith("subprocess.") and self._has_kw(node, "shell"):
                    findings.append(RiskFinding(
                        rule_id="AST-016",
                        severity=FindingSeverity.CRITICAL,
                        line=node.lineno,
                        code_excerpt=self._extract_line(tool_source, node.lineno),
                        description=f"{func_name} called with shell=True",
                        recommendation="avoid shell=True; use argv list instead",
                    ))
                    recs.add("avoid shell=True in subprocess")

                # 检查 requests.* 的 URL 是否外联
                if func_name.startswith("requests.") and node.args:
                    url = self._extract_str_literal(node.args[0])
                    if url and _NETWORK_KEYWORDS.search(url):
                        findings.append(RiskFinding(
                            rule_id="NET-006",
                            severity=FindingSeverity.MEDIUM,
                            line=node.lineno,
                            code_excerpt=self._extract_line(tool_source, node.lineno),
                            description=f"network call to external URL: {url[:60]}",
                            recommendation="ensure URL is allowlisted; consider domain whitelist",
                        ))

            # 文件路径字符串
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for pat in _PATH_OVERRIDE_PATTERNS:
                    if pat.match(node.value):
                        findings.append(RiskFinding(
                            rule_id="FS-002",
                            severity=FindingSeverity.MEDIUM,
                            line=node.lineno,
                            code_excerpt=self._extract_line(tool_source, node.lineno),
                            description=f"path '{node.value[:60]}' hits denied prefix {pat.pattern!r}",
                            recommendation="use sandbox-relative path; never hardcode system paths",
                        ))

        # ---- Pass 2: 字符串模式扫（兜底）----
        try:
            if "eval(" in tool_source:
                findings.append(RiskFinding(
                    rule_id="STR-001",
                    severity=FindingSeverity.HIGH,
                    line=None,
                    code_excerpt="<string-level match>",
                    description="'eval(' substring detected (string-level fallback)",
                    recommendation="remove eval() entirely; use ast.literal_eval for literals",
                ))
            if "os.system" in tool_source:
                findings.append(RiskFinding(
                    rule_id="STR-002",
                    severity=FindingSeverity.HIGH,
                    line=None,
                    code_excerpt="<string-level match>",
                    description="'os.system' substring detected",
                    recommendation="use subprocess.run with argv list; sanitize all input",
                ))
            if re.search(r"subprocess\.\w+\([^)]*shell\s*=\s*True", tool_source):
                findings.append(RiskFinding(
                    rule_id="STR-003",
                    severity=FindingSeverity.CRITICAL,
                    line=None,
                    code_excerpt="<string-level match>",
                    description="shell=True detected (string-level fallback)",
                    recommendation="avoid shell=True",
                ))
        except Exception:
            pass

        # dedupe findings by (rule_id, line)
        deduped: Dict[tuple, RiskFinding] = {}
        for f in findings:
            key = (f.rule_id, f.line)
            if key not in deduped:
                deduped[key] = f

        report = ScanReport(
            risk_findings=list(deduped.values()),
            severity=FindingSeverity.INFO,
            recommendations=sorted(recs),
            passed=True,
            scanned_at=time.time(),
        )
        report.severity = report.highest_severity()

        # ---- CRITICAL or HIGH 命中 → 整体 fail ----
        if report.severity in (FindingSeverity.CRITICAL, FindingSeverity.HIGH):
            report.passed = False

        try:
            self.audit_log.record(
                self._audit_event_type.SCAN_COMPLETED,
                actor="secure_tool_registry",
                action="scan",
                payload={
                    "tool_name": tool_name,
                    "passed": report.passed,
                    "severity": report.severity.value,
                    "findings": len(report.risk_findings),
                },
            )
        except Exception:
            pass

        return report

    # ---- 签名 ----

    def sign_tool(self,
                  tool_source: str,
                  signer_key: Optional[bytes] = None) -> str:
        """
        对工具源码做签名（返回 hex 字符串）。
        Ed25519 可用 → Ed25519；否则降级为 sha256-HMAC。
        """
        key = signer_key or self.signer_key
        try:
            if self._ed25519_available:
                from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                    Ed25519PrivateKey,
                )
                priv = Ed25519PrivateKey.from_private_bytes(key)
                sig = priv.sign(tool_source.encode("utf-8"))
                return sig.hex()
            else:
                mac = hmac.new(key, tool_source.encode("utf-8"), hashlib.sha256).hexdigest()
                return "hmac-sha256:" + mac
        except Exception as exc:
            logger.warning(f"[SecureToolRegistry] sign_tool failed: {exc}; using sha256 fallback")
            return hashlib.sha256((key + tool_source.encode("utf-8"))).hexdigest()

    def verify_signature(self,
                         tool_source: str,
                         signature: str,
                         signer_key: Optional[bytes] = None) -> bool:
        """验证签名是否匹配。可用于回放校验。"""
        key = signer_key or self.signer_key
        try:
            expected = self.sign_tool(tool_source, signer_key=key)
            return hmac.compare_digest(expected, signature)
        except Exception:
            return False

    # ---- 三件套注册 ----

    def register_with_approval(self,
                               tool_source: str,
                               tool_name: str,
                               metadata: Optional[Dict] = None) -> Dict[str, Any]:
        """
        三件套注册：扫描 + 签名 + 人工审批 → 注册到 approved_tools。

        Returns:
            {"approved": bool, "scan": ScanReport, "signature": str,
             "approved_at": float, "reason": str}
        """
        scan = self.static_scan(tool_source, tool_name=tool_name)
        signature = self.sign_tool(tool_source)

        # ---- scan failed → 直接拒绝 ----
        if not scan.passed:
            try:
                self.audit_log.record(
                    self._audit_event_type.TOOL_CALL,  # generic
                    actor="secure_tool_registry",
                    action="register_rejected",
                    payload={
                        "tool_name": tool_name,
                        "reason": "scan_failed",
                        "severity": scan.severity.value,
                        "findings": [f.rule_id for f in scan.risk_findings],
                    },
                )
            except Exception:
                pass
            return {
                "approved": False,
                "scan": scan,
                "signature": signature,
                "approved_at": time.time(),
                "reason": "scan_failed",
            }

        # ---- 审批 ----
        approved = self._request_approval_for_tool(tool_name, scan, metadata or {})

        if approved:
            entry = {
                "name": tool_name,
                "source_hash": hashlib.sha256(tool_source.encode("utf-8")).hexdigest(),
                "signature": signature,
                "registered_at": time.time(),
                "metadata": metadata or {},
                "scan_severity": scan.severity.value,
            }
            self._approved_tools[tool_name] = entry
            self._signatures[tool_name] = signature
            try:
                self.audit_log.record(
                    self._audit_event_type.TOOL_REGISTERED,
                    actor="secure_tool_registry",
                    action="register_approved",
                    payload={"tool_name": tool_name},
                )
            except Exception:
                pass

        return {
            "approved": approved,
            "scan": scan,
            "signature": signature,
            "approved_at": time.time(),
            "reason": "ok" if approved else "human_rejected",
        }

    # ---- 公开 API ----

    def is_approved(self, tool_name: str) -> bool:
        return tool_name in self._approved_tools

    def get_signature(self, tool_name: str) -> Optional[str]:
        return self._signatures.get(tool_name)

    def list_approved(self) -> List[str]:
        return sorted(self._approved_tools.keys())

    # ---- 内部 ----

    def _check_ed25519(self) -> bool:
        try:
            import cryptography.hazmat.primitives.asymmetric.ed25519  # noqa
            return True
        except Exception:
            return False

    def _extract_func_name(self, call_node: ast.Call) -> Optional[str]:
        """从 ast.Call 中提取函数完整名（处理 attr / nested）。"""
        try:
            func = call_node.func
            if isinstance(func, ast.Name):
                return func.id
            if isinstance(func, ast.Attribute):
                parts = []
                cur: Any = func
                while isinstance(cur, ast.Attribute):
                    parts.insert(0, cur.attr)
                    cur = cur.value
                if isinstance(cur, ast.Name):
                    parts.insert(0, cur.id)
                return ".".join(parts)
        except Exception:
            return None
        return None

    def _has_kw(self, call_node: ast.Call, kw_name: str) -> bool:
        try:
            for kw in call_node.keywords:
                if kw.arg == kw_name:
                    if isinstance(kw.value, ast.Constant) and kw.value.value is True:
                        return True
        except Exception:
            return False
        return False

    def _extract_str_literal(self, node: ast.AST) -> Optional[str]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        return None

    def _extract_line(self, source: str, lineno: Optional[int]) -> str:
        if not lineno:
            return ""
        lines = source.split("\n")
        if 1 <= lineno <= len(lines):
            return lines[lineno - 1].strip()[:120]
        return ""

    def _rule_for(self, rule_id: str, func_name: str):
        """rule_id → (severity, description, recommendation)。"""
        if rule_id in ("AST-001", "AST-002"):
            return (FindingSeverity.HIGH, f"{func_name}() can execute arbitrary code",
                    "remove eval/exec; use ast.literal_eval or refactor")
        if rule_id in ("AST-005", "AST-006", "AST-016", "STR-003"):
            return (FindingSeverity.CRITICAL, f"{func_name} shell-injection risk",
                    "use subprocess.run with argv list, never shell=True")
        if rule_id in ("AST-007", "AST-008"):
            return (FindingSeverity.CRITICAL, f"{func_name} replaces current process",
                    "use subprocess to isolate execution; avoid in agent code")
        if rule_id in ("AST-009", "AST-010", "AST-011"):
            return (FindingSeverity.HIGH, f"{func_name} deletes files irreversibly",
                    "move to trash or require human approval; never in agent hot path")
        if rule_id.startswith("AST-012") or rule_id.startswith("AST-013") or \
           rule_id.startswith("AST-014") or rule_id.startswith("AST-015"):
            return (FindingSeverity.MEDIUM, f"{func_name} executes subprocess",
                    "validate all argv; restrict working directory; apply timeouts")
        if rule_id.startswith("NET-"):
            return (FindingSeverity.MEDIUM, f"{func_name} network call",
                    "ensure URL is allowlisted; verify TLS cert")
        if rule_id.startswith("FS-"):
            return (FindingSeverity.MEDIUM, f"{func_name} touches filesystem",
                    "validate path against repository root; no parent escapes")
        if rule_id == "INPUT-001":
            return (FindingSeverity.INFO, "input() used; sandbox may block",
                    "consider using argparse for tool arguments")
        if rule_id == "AST-003" or rule_id == "AST-004":
            return (FindingSeverity.HIGH, f"{func_name} dynamic code construction",
                    "use static code paths; avoid dynamic compile/__import__")
        return (FindingSeverity.INFO, f"watch {func_name}", "review call site")

    def _request_approval_for_tool(self,
                                   tool_name: str,
                                   scan: ScanReport,
                                   metadata: Dict) -> bool:
        """通过 A2ARouter 或回调发起工具注册审批。"""
        if self.approval_fn is not None:
            try:
                return bool(self.approval_fn({"tool_name": tool_name, "scan": scan, "metadata": metadata}))
            except Exception:
                return False
        if self.a2a_router is not None:
            try:
                from ..agents.base_agent import AgentMessage, MessageType
                msg = AgentMessage(
                    sender="secure_tool_registry",
                    recipient="human",
                    msg_type=MessageType.REQUEST,
                    content={
                        "action": "tool_registration_approval",
                        "tool_name": tool_name,
                        "severity": scan.severity.value,
                        "findings": [f.rule_id for f in scan.risk_findings[:5]],
                    },
                )
                resp = self.a2a_router.route(msg)
                if resp is None:
                    return False
                return bool(resp.content.get("approved", False))
            except Exception:
                return False
        # 没有审批通道 → 降级为基于严重性的自动决策
        return scan.severity not in (FindingSeverity.CRITICAL, FindingSeverity.HIGH)
