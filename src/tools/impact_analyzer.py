#!/usr/bin/env python3
"""
调用链影响分析器（ImpactAnalyzer）
===================================

核心问题：
  仓库级 bug 修一个地方可能影响三个地方。Orchestrator 定位到 bug 后，
  如果不分析这次修改会影响到哪些调用者，小模型在修复时就会盲目改，
  容易引入"改了 A 函数但 B/C 调用者也挂了"的隐式 bug。

设计原则：
  1. 复用 RepoAnalyzer 的 callgraph 数据，不重新解析 AST
  2. 在 Orchestrator 定位到 bug 之后、交给小模型之前调用
  3. 把影响分析结果注入 context，供小模型 prompt 使用

使用方式：
    analyzer = ImpactAnalyzer(repo_path)
    impact = analyzer.analyze_impact("process_data", "src/api/user.py")

    # 在 orchestrator._phase_solve 开始处：
    impact_report = analyzer.analyze_impact(target_func, target_file)
    context.impact_analysis = impact_report
    # 小模型 prompt 里加上："这些地方会受影响，请注意不要破坏它们"
"""

from __future__ import annotations

import ast
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Any

logger = logging.getLogger(__name__)


# ==================== 数据结构 ====================

@dataclass
class CallerInfo:
    """调用者信息"""
    func_name: str          # 调用者函数名（qual_name）
    file_path: str          # 文件路径
    start_line: int         # 行号
    qual_name: str          # 完全限定名
    call_depth: int = 1     # 从被调用函数算起的深度
    is_high_risk: bool = False  # 是否高风险（多调用者/跨文件）

    def to_dict(self) -> Dict[str, Any]:
        return {
            "func_name": self.func_name,
            "file": self.file_path,
            "line": self.start_line,
            "qual_name": self.qual_name,
            "depth": self.call_depth,
            "high_risk": self.is_high_risk,
        }


@dataclass
class ImpactReport:
    """
    影响分析报告。

    在 Orchestrator._phase_solve 开始前调用，
    分析结果注入 context.impact_analysis。
    小模型 prompt 末尾追加：
      "该函数被以下调用者依赖，修改时需保证接口兼容：\n{callers_summary}"
    """
    target_function: str           # 被修改的函数名
    target_file: str               # 函数所在文件
    callers: List[CallerInfo] = field(default_factory=list)   # 所有调用者
    call_chain_depth: int = 0      # 调用链最大深度（>3 要特别标注）
    high_risk_callers: List[str] = field(default_factory=list)  # 高风险调用者 qual_name
    signature_dependencies: Dict[str, Any] = field(default_factory=dict)  # 参数/返回值依赖

    # 给小模型的提示语
    warning_message: str = ""

    def has_impact(self) -> bool:
        """是否有下游影响"""
        return len(self.callers) > 0

    def is_deep_chain(self) -> bool:
        """调用链是否过深（需要特别小心）"""
        return self.call_chain_depth > 3

    def to_context_hint(self) -> str:
        """
        生成注入到小模型 prompt 的影响提示。

        格式：
          "⚠️ 下游影响警告：
           - 该函数被 N 个调用者依赖
           - 高风险：...（如有）
           - 调用链深度：N（>3 需要特别小心）
           - 修改时请勿改变以下接口：..."
        """
        if not self.has_impact():
            return ""

        parts = ["⚠️ 下游影响警告："]
        parts.append(f"- 该函数 `{self.target_function}` 被 {len(self.callers)} 个调用者依赖")

        if self.high_risk_callers:
            parts.append(f"- 高风险调用者：{', '.join(self.high_risk_callers)}")

        if self.is_deep_chain():
            parts.append(f"- ⚠️ 调用链深度 {self.call_chain_depth} > 3，修改前请确认对所有上游的影响")

        if self.signature_dependencies:
            params = self.signature_dependencies.get("params", [])
            ret_type = self.signature_dependencies.get("return_type", "unknown")
            if params:
                parts.append(f"- 接口依赖：参数 {params}，返回值 {ret_type}")
                parts.append(f"  修改时勿改变参数类型/数量/返回值语义")

        parts.append("")
        return "\n".join(parts)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "target_function": self.target_function,
            "target_file": self.target_file,
            "callers": [c.to_dict() for c in self.callers],
            "call_chain_depth": self.call_chain_depth,
            "high_risk_callers": self.high_risk_callers,
            "signature_dependencies": self.signature_dependencies,
            "warning": self.warning_message,
            "has_impact": self.has_impact(),
            "is_deep_chain": self.is_deep_chain(),
        }


# ==================== 影响分析器 ====================

class ImpactAnalyzer:
    """
    调用链影响分析器。

    复用 RepoAnalyzer 的 callgraph 数据，在 Orchestrator 定位到 bug 后、
    交给小模型之前，分析这次修改会影响到哪些调用者。

    使用方式：
        analyzer = ImpactAnalyzer("/path/to/repo")
        report = analyzer.analyze_impact("process_data", "src/api/user.py")
    """

    def __init__(self, repo_path: str, repo_analyzer: Optional[Any] = None):
        """
        Args:
            repo_path: 仓库根目录
            repo_analyzer: 已有的 RepoAnalyzer 实例（可选，传入则复用其 callgraph）
        """
        self.repo_path = Path(repo_path).resolve()
        self.repo_analyzer = repo_analyzer
        self._report_cache: Dict[str, ImpactReport] = {}

    # ==================== 公开 API ====================

    def analyze_impact(
        self,
        function_name: str,
        file_path: str = "",
    ) -> ImpactReport:
        """
        分析修改某个函数会影响到哪些调用者。

        Args:
            function_name: 函数名
            file_path: 函数所在文件（可选，帮助精确定位）

        Returns:
            ImpactReport：包含所有调用者、调用链深度、高风险警告
        """
        cache_key = f"{file_path}::{function_name}"
        if cache_key in self._report_cache:
            return self._report_cache[cache_key]

        # 用 RepoAnalyzer 的 callgraph
        if self.repo_analyzer is None:
            self._ensure_repo_analyzed()

        r = self.repo_analyzer.report
        if r is None:
            logger.warning("[ImpactAnalyzer] No RepoReport available, skipping impact analysis")
            return ImpactReport(
                target_function=function_name,
                target_file=file_path,
            )

        # 找到目标函数
        target_func = r.find_function(function_name) if function_name else None

        if target_func is None and file_path:
            # 在指定文件里找同名函数
            funcs = r.find_functions_in_file(file_path)
            for f in funcs:
                if f.name == function_name:
                    target_func = f
                    break

        if target_func is None:
            logger.warning(
                f"[ImpactAnalyzer] Function '{function_name}' not found in callgraph"
            )
            return ImpactReport(
                target_function=function_name,
                target_file=file_path,
            )

        # 收集所有调用者
        callers = self._collect_callers(target_func, r)

        # 计算调用链深度
        depth = self._compute_call_chain_depth(target_func, r)

        # 识别高风险调用者（跨文件 or 多调用链汇聚）
        high_risk = self._identify_high_risk_callers(callers, target_func, r)

        # 分析参数/返回值依赖
        sig_deps = self._analyze_signature_dependencies(target_func, r)

        # 生成警告语
        warning = self._generate_warning(target_func, callers, depth, high_risk)

        report = ImpactReport(
            target_function=function_name,
            target_file=target_func.file_path,
            callers=callers,
            call_chain_depth=depth,
            high_risk_callers=high_risk,
            signature_dependencies=sig_deps,
            warning_message=warning,
        )

        self._report_cache[cache_key] = report
        return report

    def get_call_chain_depth(self, function_name: str) -> int:
        """
        计算某个函数的调用链深度（从该函数往上追溯有多少层调用者）。

        深度 > 3 要特别标注，提醒小模型不要盲目修改。
        """
        if self.repo_analyzer is None:
            self._ensure_repo_analyzed()

        r = self.repo_analyzer.report
        if r is None:
            return 0

        func = r.find_function(function_name)
        if func is None:
            return 0

        return self._compute_call_chain_depth(func, r)

    def estimate_side_effects(self, function_name: str) -> Dict[str, Any]:
        """
        分析修改某函数后可能影响的返回值和副作用。

        Returns:
            {
                "return_affected": [调用者返回值依赖],
                "param_affected": [调用者传参类型],
                "side_effects": [修改可能触发的副作用],
                "risk_level": "low" | "medium" | "high"
            }
        """
        if self.repo_analyzer is None:
            self._ensure_repo_analyzed()

        r = self.repo_analyzer.report
        if r is None:
            return {"risk_level": "low"}

        func = r.find_function(function_name)
        if func is None:
            return {"risk_level": "low"}

        callers = self._collect_callers(func, r)

        # 评估风险级别
        risk_level = "low"
        if len(callers) > 5:
            risk_level = "high"
        elif len(callers) > 2:
            risk_level = "medium"

        # 检查是否有跨文件调用
        for caller in callers:
            if caller.file_path != func.file_path:
                if risk_level == "low":
                    risk_level = "medium"

        # 分析返回值和参数依赖
        return_affected = []
        param_affected = []
        side_effects = []

        for caller in callers:
            caller_func = r.functions.get(caller.qual_name)
            if caller_func:
                # 检查调用者是否依赖被调用函数的返回值
                if caller_func.calls:
                    # 有函数调用，说明可能用了被调函数的返回值
                    return_affected.append(caller.qual_name)
                # 检查参数传递是否直接透传
                if caller_func.params and func.params:
                    if len(caller_func.params) == len(func.params):
                        param_affected.append(caller.qual_name)

        if len(callers) > 3:
            side_effects.append(f"被 {len(callers)} 个调用者依赖，修改需保证向后兼容")

        return {
            "return_affected": return_affected,
            "param_affected": param_affected,
            "side_effects": side_effects,
            "risk_level": risk_level,
        }

    # ==================== 内部实现 ====================

    def _ensure_repo_analyzed(self) -> None:
        """懒加载 RepoAnalyzer"""
        if self.repo_analyzer is not None:
            return

        try:
            from tools.repo_analyzer import RepoAnalyzer

            self.repo_analyzer = RepoAnalyzer(str(self.repo_path))
            self.repo_analyzer.analyze()
            logger.debug(
                f"[ImpactAnalyzer] Repo analyzed: "
                f"{self.repo_analyzer.report.total_functions} functions"
            )
        except Exception as e:
            logger.warning(f"[ImpactAnalyzer] Failed to load RepoAnalyzer: {e}")
            self.repo_analyzer = None

    def _collect_callers(
        self,
        target_func: Any,
        report: Any,
    ) -> List[CallerInfo]:
        """
        收集所有直接调用目标函数的调用者。

        使用 RepoReport.functions[].called_by 字段（反向调用索引）。
        """
        callers = []

        for caller_id in target_func.called_by:
            caller_func = report.functions.get(caller_id)
            if caller_func is None:
                continue

            # 判断是否高风险：跨文件调用
            is_high_risk = caller_func.file_path != target_func.file_path

            callers.append(CallerInfo(
                func_name=caller_func.name,
                file_path=caller_func.file_path,
                start_line=caller_func.start_line,
                qual_name=caller_id,
                call_depth=1,
                is_high_risk=is_high_risk,
            ))

        return callers

    def _compute_call_chain_depth(
        self,
        target_func: Any,
        report: Any,
    ) -> int:
        """
        计算从目标函数往上的最大调用链深度。

        深度 > 3 说明修改影响范围大，需要特别小心。
        BFS 遍历调用链，记录最大深度。
        """
        visited: Set[str] = set()
        queue: List[tuple[str, int]] = [
            (fid, 1) for fid in target_func.called_by
        ]
        max_depth = 0

        while queue:
            func_id, depth = queue.pop(0)
            if func_id in visited:
                continue
            visited.add(func_id)
            max_depth = max(max_depth, depth)

            if depth > 10:  # 防止异常深链
                continue

            func = report.functions.get(func_id)
            if func:
                for caller_id in func.called_by:
                    if caller_id not in visited:
                        queue.append((caller_id, depth + 1))

        return max_depth

    def _identify_high_risk_callers(
        self,
        callers: List[CallerInfo],
        target_func: Any,
        report: Any,
    ) -> List[str]:
        """
        识别高风险调用者。

        风险判定：
        1. 跨文件调用（file_path 不同）
        2. 多层调用链汇聚（同一个调用者被多处调用）
        3. 被多个函数调用（说明是公共依赖）
        """
        high_risk = []
        seen_files: Set[str] = set()

        for caller in callers:
            if caller.is_high_risk:
                high_risk.append(caller.qual_name)
                continue

            # 跨文件
            if caller.file_path != target_func.file_path:
                high_risk.append(caller.qual_name)
                continue

            # 检测多个调用链汇聚
            caller_func = report.functions.get(caller.qual_name)
            if caller_func and len(caller_func.called_by) > 2:
                high_risk.append(caller.qual_name)

        return high_risk

    def _analyze_signature_dependencies(
        self,
        target_func: Any,
        report: Any,
    ) -> Dict[str, Any]:
        """
        分析函数签名依赖。

        记录参数类型和返回值类型，供小模型参考：
        - 参数类型变了 → 所有调用者都要改
        - 返回值类型变了 → 所有使用返回值的地方都要检查
        """
        return {
            "params": target_func.params,
            "return_type": "unknown",  # Python 动态类型，无法静态确定
            "caller_count": len(target_func.called_by),
        }

    def _generate_warning(
        self,
        target_func: Any,
        callers: List[CallerInfo],
        depth: int,
        high_risk: List[str],
    ) -> str:
        """生成警告语"""
        parts = []

        if not callers:
            return ""

        parts.append(
            f"⚠️ 修改 `{target_func.name}` 会影响 {len(callers)} 个调用者"
        )

        if high_risk:
            parts.append(f"  高风险调用者：{', '.join(high_risk)}")

        if depth > 3:
            parts.append(
                f"  ⚠️ 调用链深度 {depth} > 3，修改前请确认对所有上游的影响"
            )

        # 跨文件调用者列表
        cross_file = [c for c in callers if c.is_high_risk]
        if cross_file:
            files = set(c.file_path for c in cross_file)
            parts.append(f"  跨文件调用：{', '.join(sorted(files))}")

        return "\n".join(parts)


# ==================== 便捷函数 ====================

def analyze_impact_for_fix(
    repo_path: str,
    function_name: str,
    file_path: str = "",
) -> str:
    """
    便捷函数：返回可直接注入小模型 prompt 的影响提示文本。

    Args:
        repo_path: 仓库路径
        function_name: 要修改的函数名
        file_path: 函数所在文件

    Returns:
        注入 prompt 的影响提示字符串
    """
    analyzer = ImpactAnalyzer(repo_path)
    report = analyzer.analyze_impact(function_name, file_path)
    return report.to_context_hint()


# ==================== 测试 ====================

if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage: python impact_analyzer.py /path/to/repo [--func function_name]")
        sys.exit(1)

    repo_path = sys.argv[1]
    func_name = "process_data"

    for i, arg in enumerate(sys.argv[2:], 2):
        if arg == "--func" and i + 1 < len(sys.argv):
            func_name = sys.argv[i + 1]

    analyzer = ImpactAnalyzer(repo_path)
    report = analyzer.analyze_impact(func_name)

    print(f"=== Impact Analysis for '{func_name}' ===")
    print(f"Has impact: {report.has_impact()}")
    print(f"Callers: {len(report.callers)}")
    print(f"Max depth: {report.call_chain_depth}")
    print(f"High risk callers: {report.high_risk_callers}")
    print()
    print("Prompt hint:")
    print(report.to_context_hint())
