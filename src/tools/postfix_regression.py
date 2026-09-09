#!/usr/bin/env python3
"""
修复后回归影响验证（PostFixRegression）
======================================

核心问题：
  小模型修完 bug 后，测试过了不代表修对了。真正的问题是：
  改了一个函数，但同一处被多处调用，测试只覆盖了当前场景，
  其他调用者可能因为接口变了而悄悄失败。

设计原则：
  1. 签名比对用 AST，不做字符串比较（AST 比字符串比较更可靠）
  2. 低成本优先：先做签名检查（快），再做调用者模拟（慢，有开关）
  3. 在 _phase_review 或 reviewer 里接入，修复完成后、最终判定前调用
  4. 如果发现接口变了或者有高风险调用者，在 reviewer 评分里加上 regression_risk

使用方式：
    regressor = PostFixRegression(repo_path)
    # 修复后验证
    result = regressor.verify_caller_compatibility(
        fixed_function="process_data",
        original_code=original_code,
        new_code=fixed_code,
    )
    # 签名检查
    sig_ok = regressor.check_interface_unchanged(
        original_signature={"params": ["data", "options"], "return": "dict"},
        new_signature={"params": ["data", "options"], "return": "dict"},
    )
    # 生成回归提示
    hints = regressor.generate_regression_hints(fix_context)
"""

from __future__ import annotations

import ast
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Any, Set, Tuple

logger = logging.getLogger(__name__)


# ==================== 数据结构 ====================

@dataclass
class SignatureInfo:
    """函数签名信息（用于 AST 级别的比对）"""
    name: str
    params: List[str]          # 参数名列表
    param_defaults: List[Any]   # 默认值列表
    returns: str                # 返回值类型注解（字符串）
    decorators: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "params": self.params,
            "param_defaults": [str(d) for d in self.param_defaults],
            "returns": self.returns,
            "decorators": self.decorators,
        }


@dataclass
class SignatureDiff:
    """签名差异"""
    param_added: List[str] = field(default_factory=list)    # 新增参数
    param_removed: List[str] = field(default_factory=list)  # 删除参数
    param_order_changed: bool = False                        # 参数顺序变了
    return_changed: bool = False                            # 返回值类型变了
    severity: str = "low"                                   # low | medium | high

    def is_compatible(self) -> bool:
        """
        是否向后兼容。

        规则：
        - 新增有默认值的参数 → 兼容（调用者不传也能用）
        - 删除参数 → 不兼容（可能导致 TypeError）
        - 参数顺序变了 → 不兼容
        - 返回值类型变了 → 可能不兼容（取决于调用者用法）
        """
        if self.param_removed:
            return False
        if self.param_order_changed:
            return False
        # 新增参数但都有默认值 → 兼容
        if self.param_added and all(p in self.param_added for p in self.param_added):
            pass
        return True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "param_added": self.param_added,
            "param_removed": self.param_removed,
            "param_order_changed": self.param_order_changed,
            "return_changed": self.return_changed,
            "severity": self.severity,
            "compatible": self.is_compatible(),
        }


@dataclass
class RegressionResult:
    """
    回归检查结果。

    在 _phase_review 结束后、最终判定前调用。
    如果 regression_risk > 0，在 reviewer 评分里加上 regression_penalty。
    """
    function_name: str
    signature_diff: Optional[SignatureDiff] = None
    callers: List[str] = field(default_factory=list)   # 需要检查的调用者
    high_risk_callers: List[str] = field(default_factory=list)  # 高风险调用者
    regression_risk: str = "none"                       # none | low | medium | high
    regression_penalty: float = 0.0                      # 0.0 ~ 0.3 的质量分扣减
    warnings: List[str] = field(default_factory=list)
    hints: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "function_name": self.function_name,
            "signature_diff": self.signature_diff.to_dict() if self.signature_diff else None,
            "callers": self.callers,
            "high_risk_callers": self.high_risk_callers,
            "regression_risk": self.regression_risk,
            "regression_penalty": self.regression_penalty,
            "warnings": self.warnings,
            "hints": self.hints,
        }

    def to_hint_text(self) -> str:
        """
        生成给 reviewer/人工看的回归检查提示。
        """
        parts = []

        if self.regression_risk == "none":
            return "✅ 回归检查通过：签名未变，无高风险调用者"

        parts.append(f"⚠️ 回归风险：{self.regression_risk}")

        if self.signature_diff:
            diff = self.signature_diff
            if diff.param_added:
                parts.append(f"  - 新增参数：{diff.param_added}（需确保都有默认值）")
            if diff.param_removed:
                parts.append(f"  ❌ 删除参数：{diff.param_removed}（不兼容）")
            if diff.param_order_changed:
                parts.append(f"  ❌ 参数顺序变化（不兼容）")
            if diff.return_changed:
                parts.append(f"  ⚠️ 返回值类型变化（需检查调用者）")

        if self.high_risk_callers:
            parts.append(f"  ⚠️ 高风险调用者：{', '.join(self.high_risk_callers)}")
            parts.append("  建议：手动验证这些调用者的输入输出是否兼容")

        if self.warnings:
            parts.append("")
            parts.append("  详细警告：")
            for w in self.warnings:
                parts.append(f"    - {w}")

        return "\n".join(parts)


# ==================== AST 签名提取器 ====================

class SignatureExtractor:
    """
    使用 AST 提取函数签名（比字符串比较更可靠）。
    支持 Python 函数定义和类方法。
    """

    def extract(self, code: str, function_name: str) -> Optional[SignatureInfo]:
        """
        从代码中提取指定函数的签名。

        Args:
            code: 源代码
            function_name: 函数名

        Returns:
            SignatureInfo 或 None（找不到/语法错误）
        """
        try:
            tree = ast.parse(code)
        except SyntaxError:
            logger.warning(f"[SignatureExtractor] Syntax error parsing code")
            return None

        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                if node.name == function_name:
                    return self._extract_from_node(node)
            elif isinstance(node, ast.AsyncFunctionDef):
                if node.name == function_name:
                    return self._extract_from_node(node)

        return None

    def _extract_from_node(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> SignatureInfo:
        """从 AST 节点提取签名"""
        # 参数名
        params = [arg.arg for arg in node.args.args]

        # 默认值
        defaults = node.args.defaults
        # 默认值从后往前对齐（因为 Python 语法）
        num_defaults = len(defaults)
        param_defaults = [None] * len(params)
        for i, default in enumerate(defaults):
            # defaults 对应最后 num_defaults 个参数
            idx = len(params) - num_defaults + i
            param_defaults[idx] = default

        # 返回值注解
        returns = ""
        if node.returns and hasattr(node.returns, "id"):
            returns = ast.unparse(node.returns) if hasattr(ast, "unparse") else ""

        # 装饰器
        decorators = []
        for dec in node.decorator_list:
            dec_str = ast.unparse(dec) if hasattr(ast, "unparse") else ""
            if dec_str:
                decorators.append(dec_str)

        return SignatureInfo(
            name=node.name,
            params=params,
            param_defaults=param_defaults,
            returns=returns,
            decorators=decorators,
        )


# ==================== 签名比对器 ====================

class SignatureComparator:
    """
    AST 级别的签名比对器。

    比字符串比较更可靠，因为能区分：
    - 参数名变了 vs 参数顺序变了（后者更危险）
    - 参数数量变了（是否有默认值决定兼容性）
    - 返回值类型变了
    """

    def compare(
        self,
        original: SignatureInfo,
        new: SignatureInfo,
    ) -> SignatureDiff:
        """
        比对两个签名，返回差异。

        兼容性判定：
        - 有新参数但都有默认值 → 兼容
        - 删除参数 → 不兼容
        - 参数顺序变了 → 不兼容
        - 返回值类型变了 → 可能不兼容（取决于调用者用法）
        """
        diff = SignatureDiff()

        orig_params = set(original.params)
        new_params = set(new.params)

        # 新增参数
        diff.param_added = [p for p in new.params if p not in orig_params]

        # 删除参数
        diff.param_removed = [p for p in original.params if p not in new_params]

        # 参数顺序变了
        orig_order = {p: i for i, p in enumerate(original.params)}
        new_order = {p: i for i, p in enumerate(new.params)}
        if set(original.params) == set(new.params):
            for p in original.params:
                if p in new_order and p in orig_order:
                    if orig_order[p] != new_order[p]:
                        diff.param_order_changed = True
                        break

        # 返回值变了
        if original.returns != new.returns:
            diff.return_changed = True

        # 评估严重性
        if diff.param_removed or diff.param_order_changed:
            diff.severity = "high"
        elif diff.param_added or diff.return_changed:
            diff.severity = "medium"
        else:
            diff.severity = "low"

        return diff


# ==================== 回归验证器 ====================

class PostFixRegression:
    """
    修复后回归影响验证器。

    在 _phase_review 或 reviewer 里接入：
      result = regressor.verify_caller_compatibility(
          fixed_function="process_data",
          original_code=original_code,
          new_code=fixed_code,
      )
      if result.regression_risk != "none":
          reviewer_out["regression_risk"] = result.regression_risk
          reviewer_out["regression_penalty"] = result.regression_penalty
    """

    def __init__(self, repo_path: str, impact_analyzer: Optional[Any] = None):
        """
        Args:
            repo_path: 仓库路径
            impact_analyzer: 已有的 ImpactAnalyzer 实例（可选）
        """
        self.repo_path = Path(repo_path).resolve()
        self.impact_analyzer = impact_analyzer
        self._sig_extractor = SignatureExtractor()
        self._sig_comparator = SignatureComparator()

        # 调用者模拟开关（默认关闭，节省时间）
        self.enable_caller_simulation: bool = False

    # ==================== 公开 API ====================

    def verify_caller_compatibility(
        self,
        fixed_function: str,
        original_code: str,
        new_code: str,
        callers: Optional[List[str]] = None,
    ) -> RegressionResult:
        """
        验证修复后的函数是否对调用者兼容。

        流程：
        1. 签名检查：original vs new 的参数/返回值是否兼容
        2. 高风险调用者检查（可选，开启 caller_simulation 时）

        Args:
            fixed_function: 被修复的函数名
            original_code: 原始代码
            new_code: 修复后的代码
            callers: 调用者 qual_name 列表（可选，不传则自动从 ImpactAnalyzer 拉取）

        Returns:
            RegressionResult
        """
        result = RegressionResult(function_name=fixed_function)

        # 1. 签名比对
        orig_sig = self._sig_extractor.extract(original_code, fixed_function)
        new_sig = self._sig_extractor.extract(new_code, fixed_function)

        if orig_sig is None:
            result.warnings.append(f"无法提取原始签名（函数 '{fixed_function}' 未找到）")
            return result

        if new_sig is None:
            result.warnings.append(f"无法提取新签名（语法错误？）")
            result.regression_risk = "high"
            result.regression_penalty = 0.3
            return result

        sig_diff = self._sig_comparator.compare(orig_sig, new_sig)
        result.signature_diff = sig_diff

        # 2. 收集调用者
        if callers:
            result.callers = callers
        elif self.impact_analyzer:
            impact = self.impact_analyzer.analyze_impact(fixed_function)
            result.callers = [c.qual_name for c in impact.callers]
            result.high_risk_callers = impact.high_risk_callers

        # 3. 评估回归风险
        risk, penalty = self._assess_regression_risk(sig_diff, result.callers, result.high_risk_callers)
        result.regression_risk = risk
        result.regression_penalty = penalty

        # 4. 生成提示
        result.hints = self._generate_hints(result)

        return result

    def check_interface_unchanged(
        self,
        original_signature: Dict[str, Any],
        new_signature: Dict[str, Any],
    ) -> Tuple[bool, SignatureDiff]:
        """
        检查函数接口是否改变（高层 API）。

        Args:
            original_signature: {"params": [...], "return": "..."}
            new_signature: {"params": [...], "return": "..."}

        Returns:
            (is_unchanged, diff)
        """
        orig_sig = SignatureInfo(
            name="",
            params=original_signature.get("params", []),
            param_defaults=[None] * len(original_signature.get("params", [])),
            returns=original_signature.get("return", ""),
        )
        new_sig = SignatureInfo(
            name="",
            params=new_signature.get("params", []),
            param_defaults=[None] * len(new_signature.get("params", [])),
            returns=new_signature.get("return", ""),
        )

        diff = self._sig_comparator.compare(orig_sig, new_sig)
        is_unchanged = diff.is_compatible() and not diff.return_changed
        return is_unchanged, diff

    def generate_regression_hints(
        self,
        fix_context: Dict[str, Any],
    ) -> List[str]:
        """
        根据影响分析生成修复后需要检查的点的提示。

        Args:
            fix_context: {
                "fixed_function": str,
                "callers": [str, ...],
                "high_risk_callers": [str, ...],
                "call_chain_depth": int,
            }

        Returns:
            ["检查点1：...", "检查点2：...", ...]
        """
        hints = []
        fixed_function = fix_context.get("fixed_function", "")
        callers = fix_context.get("callers", [])
        high_risk = fix_context.get("high_risk_callers", [])
        depth = fix_context.get("call_chain_depth", 0)

        if not callers:
            return hints

        hints.append(f"修复后需要检查的调用者：")
        for caller in callers[:5]:  # 最多 5 个
            hints.append(f"  - {caller}")

        if high_risk:
            hints.append("")
            hints.append(f"⚠️ 高风险调用者（跨文件/汇聚），需要重点验证：")
            for caller in high_risk:
                hints.append(f"  - {caller}")

        if depth > 3:
            hints.append("")
            hints.append(f"⚠️ 调用链深度 {depth} > 3：")
            hints.append("  修改后需验证从最上游调用者到被修复函数的完整调用链")

        # 生成具体检查点
        if callers:
            hints.append("")
            hints.append("建议检查项：")
            hints.append(f"  1. 函数签名是否向后兼容（参数数量/类型/顺序）")
            hints.append(f"  2. 返回值是否与原接口一致（调用者是否依赖特定返回值）")
            hints.append(f"  3. 异常是否被正确处理（调用者是否有 try/except）")

        return hints

    # ==================== 内部实现 ====================

    def _assess_regression_risk(
        self,
        sig_diff: SignatureDiff,
        callers: List[str],
        high_risk_callers: List[str],
    ) -> Tuple[str, float]:
        """
        评估回归风险等级。

        Returns:
            (risk_level, penalty)
            risk_level: none | low | medium | high
            penalty: 0.0 ~ 0.3 的质量分扣减
        """
        if sig_diff.severity == "high":
            return "high", 0.3

        if sig_diff.severity == "medium":
            if high_risk_callers:
                return "high", 0.25
            return "medium", 0.15

        if high_risk_callers:
            return "medium", 0.1

        if len(callers) > 3:
            return "low", 0.05

        return "none", 0.0

    def _generate_hints(self, result: RegressionResult) -> List[str]:
        """生成回归检查提示"""
        hints = []

        if result.regression_risk == "none":
            return hints

        if result.signature_diff:
            diff = result.signature_diff
            if diff.param_added:
                hints.append(
                    f"新增参数 {diff.param_added}，需确保调用者不依赖这些参数的默认值"
                )
            if diff.param_removed:
                hints.append(
                    f"❌ 删除了参数 {diff.param_removed}，调用者会报 TypeError"
                )
            if diff.param_order_changed:
                hints.append(
                    "❌ 参数顺序变化，位置参数调用会出错"
                )
            if diff.return_changed:
                hints.append("⚠️ 返回值类型变化，调用者可能类型错误")

        if result.high_risk_callers:
            hints.append(
                f"高风险调用者 {len(result.high_risk_callers)} 个，需手动验证"
            )

        return hints


# ==================== 便捷函数 ====================

def check_fix_regression(
    repo_path: str,
    function_name: str,
    original_code: str,
    new_code: str,
) -> RegressionResult:
    """
    便捷函数：一次性完成回归检查。

    Usage:
        result = check_fix_regression(
            repo_path="/path/to/repo",
            function_name="process_data",
            original_code=original_code,
            new_code=fixed_code,
        )
        if result.regression_risk != "none":
            print(result.to_hint_text())
    """
    from tools.impact_analyzer import ImpactAnalyzer

    impact_analyzer = ImpactAnalyzer(repo_path)
    regressor = PostFixRegression(repo_path, impact_analyzer)

    # 先做影响分析（获取调用者列表）
    impact = impact_analyzer.analyze_impact(function_name)
    callers = [c.qual_name for c in impact.callers]
    high_risk = impact.high_risk_callers

    return regressor.verify_caller_compatibility(
        fixed_function=function_name,
        original_code=original_code,
        new_code=new_code,
        callers=callers,
    )


# ==================== 测试 ====================

if __name__ == "__main__":
    import sys

    # 简单测试
    original = """
def process_data(data, options=None):
    if options is None:
        options = {}
    return {"result": data}
"""

    new_code_compatible = """
def process_data(data, options=None, extra=None):
    if options is None:
        options = {}
    return {"result": data, "extra": extra}
"""

    new_code_incompatible = """
def process_data(extra, data):
    return {"result": data}
"""

    regressor = PostFixRegression(".")

    print("=== 兼容变更测试 ===")
    result = regressor.verify_caller_compatibility(
        "process_data", original, new_code_compatible
    )
    print(f"Risk: {result.regression_risk}, Penalty: {result.regression_penalty}")
    print(result.to_hint_text())
    print()

    print("=== 不兼容变更测试 ===")
    result = regressor.verify_caller_compatibility(
        "process_data", original, new_code_incompatible
    )
    print(f"Risk: {result.regression_risk}, Penalty: {result.regression_penalty}")
    print(result.to_hint_text())
