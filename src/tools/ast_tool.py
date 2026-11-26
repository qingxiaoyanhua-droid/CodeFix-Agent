#!/usr/bin/env python3
"""
AST Tool：统一工具接口
=======================

将 `ASTCodeProcessor` 与 `CallGraphTracer` 封装为统一的 Tool 接口，
并通过 `ToolRegistry` 集中管理，供 Orchestrator 按需调用。

设计动机：
  - Agent 通过统一 schema 调用工具，避免直接依赖具体实现
  - 工具可独立替换/扩展（只读 vs 高风险）
  - 高风险工具（ast_replace）标记 is_read_only=False，由 Orchestrator/Human Gate 控制

使用方式：
    from ast_tool import ToolRegistry
    registry = ToolRegistry()
    tool = registry.get("ast_locate")
    result = tool.execute(code="...", target="add")
"""

from __future__ import annotations

import os
from typing import Optional, Dict, Any, List
from dataclasses import dataclass
from .runtime import ToolRuntime, ToolSpec


# ==================== Tool Schema ====================

@dataclass
class ToolSchema:
    """工具元数据描述（类似 OpenAI function calling schema）"""
    name: str
    description: str
    input_schema: Dict[str, Any]
    output_schema: Dict[str, Any]
    is_read_only: bool = True  # True=只读，False=需要权限


# ==================== Base Tool ====================

class BaseTool:
    """统一工具接口"""

    def __init__(self):
        self.schema = self.get_schema()

    def get_schema(self) -> ToolSchema:
        raise NotImplementedError

    def execute(self, **kwargs) -> Dict[str, Any]:
        raise NotImplementedError


# ==================== AST Locate Tool ====================

class ASTLocateTool(BaseTool):
    """AST 函数定位工具"""

    def get_schema(self) -> ToolSchema:
        return ToolSchema(
            name="ast_locate",
            description="使用 AST 精确定位函数/类在代码中的字节偏移位置，解决行号偏移问题",
            input_schema={
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "源代码"},
                    "target": {"type": "string", "description": "目标函数/类名"},
                    "language": {
                        "type": "string",
                        "description": "语言 python/java/javascript",
                        "default": "python",
                    },
                },
                "required": ["code", "target"],
            },
            output_schema={
                "type": "object",
                "properties": {
                    "found": {"type": "boolean"},
                    "name": {"type": "string"},
                    "start_byte": {"type": "integer"},
                    "end_byte": {"type": "integer"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                },
            },
            is_read_only=True,
        )

    def execute(
        self,
        code: str,
        target: str,
        language: str = "python",
    ) -> Dict[str, Any]:
        """调用 ASTCodeProcessor.find_function_by_name"""
        from .ast_code_processor import ASTCodeProcessor
        proc = ASTCodeProcessor(language)
        result = proc.find_function_by_name(code, target)
        if result:
            return {
                "found": True,
                "name": result.name,
                "start_byte": result.start_byte,
                "end_byte": result.end_byte,
                "start_line": result.start_point[0] + 1,
                "end_line": result.end_point[0] + 1,
            }
        return {"found": False}


# ==================== AST Replace Tool ====================

class ASTReplaceTool(BaseTool):
    """AST 函数替换工具（高风险）"""

    def get_schema(self) -> ToolSchema:
        return ToolSchema(
            name="ast_replace",
            description=(
                "使用 AST 字节偏移精确替换函数，完全解决行号偏移问题"
                "（高风险操作）"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "original_code": {"type": "string"},
                    "function_name": {"type": "string"},
                    "new_code": {"type": "string"},
                    "language": {"type": "string", "default": "python"},
                },
                "required": ["original_code", "function_name", "new_code"],
            },
            output_schema={
                "type": "object",
                "properties": {
                    "success": {"type": "boolean"},
                    "result_code": {"type": "string"},
                    "error": {"type": "string"},
                },
            },
            is_read_only=False,
        )

    def execute(
        self,
        original_code: str,
        function_name: str,
        new_code: str,
        language: str = "python",
    ) -> Dict[str, Any]:
        """调用 ASTCodeProcessor.replace_function_safe"""
        from .ast_code_processor import ASTCodeProcessor
        proc = ASTCodeProcessor(language)
        result = proc.replace_function_safe(original_code, function_name, new_code)
        if result:
            return {"success": True, "result_code": result}
        return {
            "success": False,
            "error": f"Function {function_name} not found",
        }


# ==================== Call Graph Trace Tool ====================

class CallGraphTraceTool(BaseTool):
    """跨文件调用链溯源工具"""

    def get_schema(self) -> ToolSchema:
        return ToolSchema(
            name="callgraph_trace",
            description=(
                "从报错函数出发反向追踪调用链，找出可能的传染源"
                "（pytest 报错溯源专用）"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "func_name": {
                        "type": "string",
                        "description": "报错的函数名",
                    },
                    "max_depth": {
                        "type": "integer",
                        "description": "最大追溯深度",
                        "default": 3,
                    },
                    "repo_path": {
                        "type": "string",
                        "description": "仓库路径（用于构建索引）",
                        "default": ".",
                    },
                },
                "required": ["func_name"],
            },
            output_schema={
                "type": "object",
                "properties": {
                    "trace": {"type": "array"},
                    "suggestion": {"type": "string"},
                },
            },
            is_read_only=True,
        )

    def execute(
        self,
        func_name: str,
        max_depth: int = 3,
        repo_path: str = ".",
    ) -> Dict[str, Any]:
        """调用 CallGraphTracer.trace_back / suggest_fix_target"""
        from .ast_code_processor import CallGraphTracer
        tracer = CallGraphTracer(repo_path)

        # 只在 repo_path 下有 .py 文件时才构建索引（避免空目录开销）
        if os.path.exists(repo_path):
            try:
                py_files = [
                    f for f in os.listdir(repo_path) if f.endswith(".py")
                ]
                if len(py_files) > 1:
                    tracer.build_index()
            except Exception:
                # 索引构建失败不阻塞（fallback 到空索引）
                pass

        trace = tracer.trace_back(func_name, max_depth=max_depth)
        suggestion = tracer.suggest_fix_target(func_name)
        return {"trace": trace, "suggestion": suggestion}


# ==================== Tool Registry ====================

class ToolRegistry:
    """
    工具注册中心。

    设计原则：
      - 单例式注册（构造时自动注册默认工具）
      - 支持运行时新增/替换工具
      - 提供 risk-aware 查询（get_high_risk_tools）供 HITL 使用
    """

    def __init__(self, guard=None):
        self.runtime = ToolRuntime(guard)
        self._tools: Dict[str, BaseTool] = {}
        self._register_default_tools()

    def _register_default_tools(self):
        """注册默认工具集"""
        self.register(ASTLocateTool())
        self.register(ASTReplaceTool())
        self.register(CallGraphTraceTool())

    def register(self, tool: BaseTool, *, replace=False):
        """注册一个工具（同名覆盖）"""
        schema = tool.schema
        self.runtime.register(ToolSpec(schema.name, schema.description,
            schema.input_schema, tool.execute, read_only=schema.is_read_only,
            requires_approval=not schema.is_read_only,
            path_arguments=("repo_path",)), replace=replace)
        self._tools[schema.name] = tool

    def execute(self, name: str, arguments: dict, **context):
        return self.runtime.execute(name, arguments, **context)

    def get(self, name: str) -> Optional[BaseTool]:
        """按名称获取工具"""
        return self._tools.get(name)

    def list_tools(self) -> List[ToolSchema]:
        """返回所有工具的 schema 列表"""
        return [t.schema for t in self._tools.values()]

    def get_high_risk_tools(self) -> List[str]:
        """返回需要权限确认的工具名列表（非只读）"""
        return [
            name
            for name, tool in self._tools.items()
            if not tool.schema.is_read_only
        ]
