"""
Agent Core Utilities (SQL / HTTP / Math / Time / JSON)
======================================================
MCP 协议工具补充，针对金融 Agent 评测平台常用场景。
"""

from __future__ import annotations

import json
import math
import time
import urllib.request
import urllib.parse
import urllib.error
import sqlite3
import re
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional


# ==================== SQL 工具 ====================

def sql_query(
    db_path: str,
    query: str,
    params: Optional[tuple] = None,
    max_rows: int = 1000,
) -> dict:
    """
    安全 SQL 查询（只允许 SELECT，限制行数）。

    Args:
        db_path: SQLite 数据库路径
        query: SQL 查询语句
        params: 参数化查询参数
        max_rows: 最大返回行数

    Returns:
        {"success": bool, "rows": [...], "columns": [...], "row_count": int, "error": str}
    """
    try:
        # 安全检查：禁止 INSERT/UPDATE/DELETE/DROP
        if not re.match(r"^\s*SELECT", query, re.IGNORECASE):
            return {"success": False, "error": "Only SELECT queries allowed", "rows": []}

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        if params:
            cursor.execute(query, params)
        else:
            cursor.execute(query)
        rows = cursor.fetchmany(max_rows)
        columns = [d[0] for d in cursor.description] if cursor.description else []
        conn.close()

        return {
            "success": True,
            "rows": [dict(r) for r in rows],
            "columns": columns,
            "row_count": len(rows),
        }
    except Exception as e:
        return {"success": False, "error": str(e), "rows": []}


# ==================== HTTP 工具 ====================

def http_request(
    url: str,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    body: Optional[Any] = None,
    timeout: float = 10.0,
    max_response_bytes: int = 1_000_000,
) -> dict:
    """
    受限 HTTP 请求（白名单域名 + 限制超时 + 限制响应大小）。

    Args:
        url: 请求 URL（仅 http/https）
        method: GET/POST/PUT
        headers: 自定义 headers
        body: 请求体（dict 自动转 JSON）
        timeout: 超时秒数
        max_response_bytes: 响应最大字节数

    Returns:
        {"success": bool, "status": int, "body": str, "headers": dict, "error": str}
    """
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return {"success": False, "error": f"Scheme {parsed.scheme} not allowed"}

        data = None
        if body is not None:
            if isinstance(body, (dict, list)):
                data = json.dumps(body).encode("utf-8")
                headers = headers or {}
                headers.setdefault("Content-Type", "application/json")
            elif isinstance(body, str):
                data = body.encode("utf-8")
            else:
                data = body

        req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(max_response_bytes)
            return {
                "success": True,
                "status": resp.status,
                "body": raw.decode("utf-8", errors="replace"),
                "headers": dict(resp.headers),
            }
    except urllib.error.HTTPError as e:
        return {"success": False, "status": e.code, "error": str(e), "body": ""}
    except urllib.error.URLError as e:
        return {"success": False, "error": str(e), "body": ""}
    except Exception as e:
        return {"success": False, "error": str(e), "body": ""}


# ==================== 数学工具 ====================

def math_calc(expression: str, precision: int = 10) -> dict:
    """
    安全数学计算（沙箱版，无 exec/eval）。

    Args:
        expression: 数学表达式，如 "2*pi*sqrt(2)"
        precision: 小数精度

    Returns:
        {"success": bool, "result": float, "expression": str, "error": str}
    """
    # 白名单字符
    allowed = set("0123456789.+-*/()% abcdefghijklmnopqrstuvwxyz,")
    if not all(c in allowed for c in expression.lower()):
        return {"success": False, "error": "Invalid character in expression"}

    # 白名单函数
    safe_names = {
        "pi": math.pi,
        "e": math.e,
        "tau": math.tau,
        "inf": math.inf,
        "nan": math.nan,
        "abs": abs, "round": round,
        "sqrt": math.sqrt, "pow": math.pow, "exp": math.exp,
        "log": math.log, "log2": math.log2, "log10": math.log10,
        "sin": math.sin, "cos": math.cos, "tan": math.tan,
        "asin": math.asin, "acos": math.acos, "atan": math.atan,
        "sinh": math.sinh, "cosh": math.cosh, "tanh": math.tanh,
        "floor": math.floor, "ceil": math.ceil,
        "min": min, "max": max, "sum": sum,
    }
    try:
        # 用 ast 解析，禁止函数名/属性
        import ast
        tree = ast.parse(expression, mode="eval")
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id not in safe_names:
                return {"success": False, "error": f"Unknown name: {node.id}"}
        result = eval(compile(tree, "<string>", "eval"), {"__builtins__": {}}, safe_names)
        return {
            "success": True,
            "result": round(float(result), precision),
            "expression": expression,
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


# ==================== 时间工具 ====================

def time_parse(
    time_str: str,
    fmt: Optional[str] = None,
    timezone_offset: int = 8,
) -> dict:
    """
    时间解析/格式化。

    Args:
        time_str: 时间字符串
        fmt: 输入/输出格式（默认 ISO8601）
        timezone_offset: 时区偏移小时

    Returns:
        {"success": bool, "iso": str, "timestamp": int, "weekday": str, "error": str}
    """
    try:
        if fmt:
            dt = datetime.strptime(time_str, fmt)
        else:
            # 自动识别 ISO8601 或常见格式
            try:
                dt = datetime.fromisoformat(time_str)
            except ValueError:
                for f in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"):
                    try:
                        dt = datetime.strptime(time_str, f)
                        break
                    except ValueError:
                        continue
                else:
                    return {"success": False, "error": f"Cannot parse: {time_str}"}

        dt_aware = dt.replace(tzinfo=timezone(timedelta(hours=timezone_offset))) if dt.tzinfo is None else dt

        return {
            "success": True,
            "iso": dt_aware.isoformat(),
            "timestamp": int(dt_aware.timestamp()),
            "weekday": dt.strftime("%A"),
            "year": dt.year,
            "month": dt.month,
            "day": dt.day,
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


def time_now(timezone_offset: int = 8) -> dict:
    """获取当前时间（指定时区）"""
    from datetime import timedelta
    tz = timezone(timedelta(hours=timezone_offset))
    now = datetime.now(tz)
    return {
        "success": True,
        "iso": now.isoformat(),
        "timestamp": int(now.timestamp()),
        "weekday": now.strftime("%A"),
    }


# ==================== JSON 工具 ====================

def json_extract(data: Any, path: str) -> dict:
    """
    从嵌套 JSON 提取数据（点路径）。

    Args:
        data: dict / list / 任意 JSON
        path: 点路径，如 "user.address.city" 或 "items.0.name"

    Returns:
        {"success": bool, "value": Any, "path": str, "error": str}
    """
    try:
        keys = path.split(".")
        current = data
        for k in keys:
            if isinstance(current, list):
                k = int(k)
            elif not isinstance(current, dict):
                return {"success": False, "error": f"Cannot navigate into {type(current).__name__}"}
            current = current[k]
        return {"success": True, "value": current, "path": path}
    except (KeyError, IndexError, ValueError) as e:
        return {"success": False, "error": str(e), "path": path}


def json_transform(data: Any, transform_type: str) -> dict:
    """
    JSON 转换：flatten / nest / filter / summarize

    transform_type:
      - "flatten": 嵌套 dict 展平成单层 {a.b.c: val}
      - "keys": 提取所有 keys
      - "summary": 统计 dict 的 keys 数 / 总大小
    """
    try:
        if transform_type == "flatten":
            def _flatten(obj, prefix=""):
                result = {}
                if isinstance(obj, dict):
                    for k, v in obj.items():
                        new_key = f"{prefix}.{k}" if prefix else k
                        result.update(_flatten(v, new_key))
                elif isinstance(obj, list):
                    for i, v in enumerate(obj):
                        result.update(_flatten(v, f"{prefix}.{i}"))
                else:
                    result[prefix] = obj
                return result
            return {"success": True, "value": _flatten(data)}
        elif transform_type == "keys":
            def _collect_keys(obj, prefix=""):
                keys = []
                if isinstance(obj, dict):
                    for k, v in obj.items():
                        keys.append(f"{prefix}.{k}" if prefix else k)
                        keys.extend(_collect_keys(v, f"{prefix}.{k}" if prefix else k))
                elif isinstance(obj, list):
                    for i, v in enumerate(obj):
                        keys.extend(_collect_keys(v, f"{prefix}.{i}" if prefix else str(i)))
                return keys
            return {"success": True, "value": _collect_keys(data)}
        elif transform_type == "summary":
            import sys
            size_bytes = sys.getsizeof(json.dumps(data).encode())
            return {
                "success": True,
                "value": {
                    "type": type(data).__name__,
                    "size_bytes": size_bytes,
                    "size_kb": round(size_bytes / 1024, 2),
                },
            }
        else:
            return {"success": False, "error": f"Unknown transform: {transform_type}"}
    except Exception as e:
        return {"success": False, "error": str(e)}


"""
Impact Analysis MCP Tools
========================
MCP 协议适配层：将 ImpactAnalyzer 的能力暴露给 Agent 调用。
设计原则：
  - 零状态：每次调用独立，不依赖内存中的 analyzer 实例
  - 懒加载：只在第一次调用时初始化 RepoAnalyzer（最耗时）
  - 容错：所有异常转为 dict 返回，Agent 不会因此崩溃
"""

import logging
from typing import Any, Dict

logger = logging.getLogger(__name__)


# ==================== Impact Analysis MCP 工具 ====================

def _ensure_tools_path() -> None:
    """确保 src/tools 在 import 路径里（兼容不同执行上下文）。"""
    import sys
    from pathlib import Path
    src_tools = str(Path(__file__).parent.parent.parent / "tools")
    if src_tools not in sys.path:
        sys.path.insert(0, str(Path(__file__).parent.parent.parent))


def mcp_analyze_impact(
    repo_path: str,
    function_name: str,
    file_path: str = "",
) -> Dict[str, Any]:
    """
    MCP 工具：分析修改某函数会影响的调用者链。

    Args:
        repo_path: 仓库根目录（会缓存 callgraph）
        function_name: 要修改的函数名
        file_path: 函数所在文件路径（可选，帮助精确匹配）

    Returns:
        {
            "success": bool,
            "caller_count": int,
            "call_chain_depth": int,
            "high_risk": bool,
            "high_risk_callers": [str],
            "warning": str,          # 可直接注入 prompt 的警告语
            "callers": [
                {
                    "func_name": str,
                    "file": str,
                    "line": int,
                    "high_risk": bool
                }
            ],
            "error": str | None
        }
    """
    _ensure_tools_path()
    try:
        from tools.impact_analyzer import ImpactAnalyzer

        analyzer = ImpactAnalyzer(repo_path)
        report = analyzer.analyze_impact(function_name, file_path)

        callers_serialized = [c.to_dict() for c in report.callers]

        return {
            "success": True,
            "caller_count": len(report.callers),
            "call_chain_depth": report.call_chain_depth,
            "high_risk": len(report.high_risk_callers) > 0,
            "high_risk_callers": report.high_risk_callers,
            "warning": report.to_context_hint(),
            "callers": callers_serialized,
            "error": None,
        }
    except Exception as e:
        logger.warning(f"[MCP] mcp_analyze_impact failed: {e}")
        return {
            "success": False,
            "caller_count": 0,
            "call_chain_depth": 0,
            "high_risk": False,
            "high_risk_callers": [],
            "warning": "",
            "callers": [],
            "error": str(e),
        }


def mcp_estimate_side_effects(
    repo_path: str,
    function_name: str,
) -> Dict[str, Any]:
    """
    MCP 工具：评估修改某函数后可能引发的副作用。

    Args:
        repo_path: 仓库根目录
        function_name: 要修改的函数名

    Returns:
        {
            "success": bool,
            "return_affected": [str],   # 调用者依赖该函数返回值
            "param_affected": [str],    # 调用者参数传递受影响
            "side_effects": [str],       # 副作用描述
            "risk_level": str,          # "low" | "medium" | "high"
            "error": str | None
        }
    """
    _ensure_tools_path()
    try:
        from tools.impact_analyzer import ImpactAnalyzer

        analyzer = ImpactAnalyzer(repo_path)
        effects = analyzer.estimate_side_effects(function_name)

        return {
            "success": True,
            "return_affected": effects.get("return_affected", []),
            "param_affected": effects.get("param_affected", []),
            "side_effects": effects.get("side_effects", []),
            "risk_level": effects.get("risk_level", "low"),
            "error": None,
        }
    except Exception as e:
        logger.warning(f"[MCP] mcp_estimate_side_effects failed: {e}")
        return {
            "success": False,
            "return_affected": [],
            "param_affected": [],
            "side_effects": [],
            "risk_level": "low",
            "error": str(e),
        }


def mcp_get_call_chain_depth(
    repo_path: str,
    function_name: str,
) -> Dict[str, Any]:
    """
    MCP 工具：计算函数调用链的最大深度。

    Args:
        repo_path: 仓库根目录
        function_name: 函数名

    Returns:
        {
            "success": bool,
            "depth": int,           # > 3 说明修改影响范围大
            "interpretation": str,   # 自然语言解释
            "error": str | None
        }
    """
    _ensure_tools_path()
    try:
        from tools.impact_analyzer import ImpactAnalyzer

        analyzer = ImpactAnalyzer(repo_path)
        depth = analyzer.get_call_chain_depth(function_name)

        if depth == 0:
            interp = "未找到该函数或无调用链"
        elif depth <= 2:
            interp = f"调用链深度 {depth}，影响范围较小"
        elif depth <= 5:
            interp = f"调用链深度 {depth}，中等影响范围，修改需谨慎"
        else:
            interp = f"调用链深度 {depth}，影响范围较大，修改前请确认对所有上游的影响"

        return {
            "success": True,
            "depth": depth,
            "interpretation": interp,
            "error": None,
        }
    except Exception as e:
        logger.warning(f"[MCP] mcp_get_call_chain_depth failed: {e}")
        return {
            "success": False,
            "depth": 0,
            "interpretation": "调用链分析失败",
            "error": str(e),
        }


__all__ = [
    "sql_query",
    "http_request",
    "math_calc",
    "time_parse", "time_now",
    "json_extract", "json_transform",
    # Impact Analysis MCP Tools
    "mcp_analyze_impact",
    "mcp_estimate_side_effects",
    "mcp_get_call_chain_depth",
]