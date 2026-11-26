# MCP Impact Analyzer Tool
# 让 Agent 通过 MCP 协议调用调用链影响分析

from __future__ import annotations
from typing import Dict, Any, Optional

# 注意：这里用延迟导入避免循环依赖
# 使用方式：from mcp.tools.impact_mcp_tool import mcp_analyze_impact


def mcp_analyze_impact(
    repo_path: str,
    function_name: str,
    file_path: str = "",
) -> Dict[str, Any]:
    """
    MCP 工具：分析修改某函数会影响的调用者（AST 级）。

    在代码修复前，Agent 可主动调用此工具，了解修改的影响范围，
    避免修一个地方坏掉三个地方。

    Args:
        repo_path: 仓库根目录
        function_name: 要修改的函数名
        file_path: 函数所在文件路径（可选）

    Returns:
        dict，格式：
        {
            "success": bool,
            "has_impact": bool,
            "callers": [{"func_name": ..., "file": ..., "line": ..., "qual_name": ..., "high_risk": bool}],
            "call_chain_depth": int,
            "high_risk_callers": [str],
            "warning": str,
            "suggestion": str,  # 可直接注入小模型 prompt 的提示语
        }

    使用示例：
        result = mcp_analyze_impact(
            repo_path="src/core/",
            function_name="validate_input",
            file_path="src/core/security/validator.py"
        )
        if result["success"] and result["has_impact"]:
            print(result["suggestion"])
            # 输出：⚠️ 下游影响警告：\n- 该函数被 3 个调用者依赖\n- 高风险调用者：...
    """
    try:
        from ...tools.impact_analyzer import ImpactAnalyzer

        analyzer = ImpactAnalyzer(repo_path)
        report = analyzer.analyze_impact(function_name, file_path)

        return {
            "success": True,
            "has_impact": report.has_impact(),
            "callers": [c.to_dict() for c in report.callers],
            "call_chain_depth": report.call_chain_depth,
            "high_risk_callers": report.high_risk_callers,
            "warning": report.warning_message,
            "signature_dependencies": report.signature_dependencies,
            "is_deep_chain": report.is_deep_chain(),
            "suggestion": report.to_context_hint(),
            # 元数据
            "target_function": report.target_function,
            "target_file": report.target_file,
        }

    except ImportError as e:
        return {
            "success": False,
            "error": f"ImpactAnalyzer not available: {e}",
            "has_impact": False,
            "callers": [],
            "call_chain_depth": 0,
            "high_risk_callers": [],
            "warning": "",
            "suggestion": "",
        }
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "has_impact": False,
            "callers": [],
            "call_chain_depth": 0,
            "high_risk_callers": [],
            "warning": "",
            "suggestion": "",
        }


def mcp_estimate_side_effects(
    repo_path: str,
    function_name: str,
) -> Dict[str, Any]:
    """
    MCP 工具：分析修改某函数后可能影响的返回值和副作用。

    Args:
        repo_path: 仓库根目录
        function_name: 函数名

    Returns:
        dict，格式：
        {
            "success": bool,
            "return_affected": [调用者 qual_name 列表],
            "param_affected": [调用者 qual_name 列表],
            "side_effects": [副作用描述列表],
            "risk_level": "low" | "medium" | "high",
        }
    """
    try:
        from ...tools.impact_analyzer import ImpactAnalyzer

        analyzer = ImpactAnalyzer(repo_path)
        result = analyzer.estimate_side_effects(function_name)
        result["success"] = True
        return result

    except ImportError as e:
        return {
            "success": False,
            "error": f"ImpactAnalyzer not available: {e}",
            "risk_level": "unknown",
        }
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "risk_level": "unknown",
        }


def mcp_get_call_chain_depth(
    repo_path: str,
    function_name: str,
) -> Dict[str, Any]:
    """
    MCP 工具：计算某个函数的调用链深度。

    Args:
        repo_path: 仓库根目录
        function_name: 函数名

    Returns:
        dict，格式：
        {
            "success": bool,
            "function_name": str,
            "depth": int,
            "warning": str,  # depth > 3 时的警告
        }
    """
    try:
        from ...tools.impact_analyzer import ImpactAnalyzer

        analyzer = ImpactAnalyzer(repo_path)
        depth = analyzer.get_call_chain_depth(function_name)

        warning = ""
        if depth > 3:
            warning = (
                f"⚠️ 调用链深度 {depth} > 3，修改前请确认对所有上游的影响。"
                "建议走大模型而非小模型进行修复。"
            )

        return {
            "success": True,
            "function_name": function_name,
            "depth": depth,
            "warning": warning,
        }

    except ImportError as e:
        return {
            "success": False,
            "error": f"ImpactAnalyzer not available: {e}",
            "depth": 0,
            "warning": "",
        }
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
            "depth": 0,
            "warning": "",
        }


__all__ = [
    "mcp_analyze_impact",
    "mcp_estimate_side_effects",
    "mcp_get_call_chain_depth",
]
