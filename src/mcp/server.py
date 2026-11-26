"""
MCP Server
==========
将 CodeFix-Agent 的文件系统操作和 Git 操作封装为 MCP 工具。
支持直接被 Cursor AI 或其他 MCP Client 调用。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from ..tools.runtime import ToolRuntime, ToolSpec, callable_schema
from typing import Any, Dict, List, Optional

from .tools.filesystem import (
    read_file,
    list_directory,
    glob_files,
    search_code,
    build_progressive_context,
    search_in_file,
    get_code_structure,
    get_file_info,
)
from .tools.git import (
    is_git_repo,
    get_file_history,
    get_blame,
    get_diff,
    get_current_branch,
    get_status,
    get_last_commit_for_lines,
)

logger = logging.getLogger(__name__)


# ==================== 工具注册表 ====================

def _legacy_tool_schemas() -> List[Dict[str, Any]]:
    """返回所有 MCP 工具的 schema，供 MCP Client 发现工具用。"""
    return [
        # --- Filesystem Tools ---
        {
            "name": "read_file",
            "description": "读取文件内容。适用于分析源码、查看配置、读取测试用例。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "文件绝对路径"
                    },
                    "encoding": {
                        "type": "string",
                        "default": "utf-8",
                        "description": "文件编码"
                    },
                    "max_lines": {
                        "type": "integer",
                        "default": 5000,
                        "description": "最大读取行数"
                    }
                },
                "required": ["path"]
            }
        },
        {
            "name": "list_directory",
            "description": "列出目录内容。可用于探索项目结构、查找源码文件。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目录路径"},
                    "include_files": {"type": "boolean", "default": True},
                    "include_dirs": {"type": "boolean", "default": True},
                    "max_items": {"type": "integer", "default": 100},
                    "extensions_filter": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "仅返回特定扩展名，如 ['.py', '.js']"
                    }
                },
                "required": ["path"]
            }
        },
        {
            "name": "glob_files",
            "description": "按glob模式递归查找仓库文件，自动跳过构建产物和依赖目录。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "root_path": {"type": "string"},
                    "pattern": {"type": "string", "default": "**/*"},
                    "max_results": {"type": "integer", "default": 200},
                    "include_hidden": {"type": "boolean", "default": False}
                },
                "required": ["root_path"]
            }
        },
        {
            "name": "search_code",
            "description": "跨仓库搜索代码，优先使用ripgrep并返回结构化文件和行号。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "root_path": {"type": "string"},
                    "pattern": {"type": "string"},
                    "include_globs": {"type": "array", "items": {"type": "string"}},
                    "case_sensitive": {"type": "boolean", "default": False},
                    "regex": {"type": "boolean", "default": True},
                    "context_lines": {"type": "integer", "default": 2},
                    "max_matches": {"type": "integer", "default": 100}
                },
                "required": ["root_path", "pattern"]
            }
        },
        {
            "name": "build_progressive_context",
            "description": "按失败轮次渐进扩大仓库搜索范围，并在token预算内构建最小上下文包。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "root_path": {"type": "string"},
                    "query": {"type": "string"},
                    "level": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
                    "include_globs": {"type": "array", "items": {"type": "string"}},
                    "token_budget": {"type": "integer", "default": 8000}
                },
                "required": ["root_path", "query"]
            }
        },
        {
            "name": "search_in_file",
            "description": "在文件中搜索匹配的代码行。支持正则表达式。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                    "pattern": {"type": "string", "description": "搜索模式"},
                    "case_sensitive": {"type": "boolean", "default": False},
                    "regex": {"type": "boolean", "default": True},
                    "context_lines": {"type": "integer", "default": 2}
                },
                "required": ["path", "pattern"]
            }
        },
        {
            "name": "get_code_structure",
            "description": "提取代码结构：函数列表、类定义列表。用于理解代码组织。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                    "language": {
                        "type": "string",
                        "default": "python",
                        "enum": ["python", "javascript", "typescript"]
                    }
                },
                "required": ["path"]
            }
        },
        {
            "name": "get_file_info",
            "description": "获取文件元信息：大小、修改时间、扩展名。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"}
                },
                "required": ["path"]
            }
        },
        # --- Git Tools ---
        {
            "name": "is_git_repo",
            "description": "检查路径是否在 Git 仓库中。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "任意路径"}
                },
                "required": ["path"]
            }
        },
        {
            "name": "get_file_history",
            "description": "获取文件的提交历史。最近的修改者、修改时间、提交信息。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "文件路径"},
                    "max_count": {"type": "integer", "default": 20},
                    "format": {"type": "string", "default": "oneline"}
                },
                "required": ["file_path"]
            }
        },
        {
            "name": "get_blame",
            "description": "获取文件的 blame 信息。每行代码的作者、最后修改时间、提交信息。用于理解'这段代码是谁写的、为什么这样写'。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "文件路径"},
                    "start_line": {"type": "integer", "description": "起始行号（1-indexed）"},
                    "end_line": {"type": "integer", "description": "结束行号"}
                },
                "required": ["file_path"]
            }
        },
        {
            "name": "get_diff",
            "description": "获取文件或仓库的 diff。查看当前修改或指定版本的变更。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件或目录路径"},
                    "commit": {"type": "string", "description": "指定 commit hash，不指定则显示工作区 diff"},
                    "staged": {"type": "boolean", "default": False, "description": "显示已暂存的 diff"}
                },
                "required": ["path"]
            }
        },
        {
            "name": "get_current_branch",
            "description": "获取当前分支名。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo_path": {"type": "string", "description": "仓库路径"}
                },
                "required": ["repo_path"]
            }
        },
        {
            "name": "get_status",
            "description": "获取仓库当前状态。有哪些文件被修改/新增/删除。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo_path": {"type": "string", "description": "仓库路径"}
                },
                "required": ["repo_path"]
            }
        },
        {
            "name": "get_last_commit_for_lines",
            "description": "获取指定行号的最后一次修改信息。用于辅助 bug 定位：这段代码上一次被谁修改、为什么。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "文件路径"},
                    "line_numbers": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "行号列表（1-indexed）"
                    }
                },
                "required": ["file_path", "line_numbers"]
            }
        },
    ]


# ==================== 工具调用入口 ====================

TOOL_MAP = {
    # Filesystem
    "read_file": read_file,
    "list_directory": list_directory,
    "glob_files": glob_files,
    "search_code": search_code,
    "build_progressive_context": build_progressive_context,
    "search_in_file": search_in_file,
    "get_code_structure": get_code_structure,
    "get_file_info": get_file_info,
    # Git
    "is_git_repo": is_git_repo,
    "get_file_history": get_file_history,
    "get_blame": get_blame,
    "get_diff": get_diff,
    "get_current_branch": get_current_branch,
    "get_status": get_status,
    "get_last_commit_for_lines": get_last_commit_for_lines,
}


from .tools.impact_mcp_tool import (
    mcp_analyze_impact, mcp_estimate_side_effects, mcp_get_call_chain_depth,
)


def build_runtime():
    runtime = ToolRuntime()
    for schema in _legacy_tool_schemas():
        name = schema["name"]
        runtime.register(ToolSpec(name, schema["description"], schema["inputSchema"],
            TOOL_MAP[name], idempotent=True,
            path_arguments=("path", "repo_path", "root_path", "file_path")))
    for func in (mcp_analyze_impact, mcp_estimate_side_effects, mcp_get_call_chain_depth):
        runtime.register(ToolSpec(func.__name__, func.__doc__ or func.__name__,
            callable_schema(func), func, idempotent=True,
            path_arguments=("repo_path", "file_path")))
    return runtime


_runtime = build_runtime()
_workspace_root = str(Path.cwd().resolve())


def configure_workspace(root: str):
    global _workspace_root
    path = Path(root).resolve(strict=True)
    if not path.is_dir():
        raise ValueError("Workspace must be a directory")
    _workspace_root = str(path)


def get_tool_schemas():
    return _runtime.schemas()


def call_tool(name: str, arguments: Dict[str, Any], *, workspace_root=None) -> Dict[str, Any]:
    # Direct local callers may supply a workspace. Protocol calls always do.
    outcome = _runtime.execute(name, arguments, workspace_root=workspace_root,
                               agent_id="mcp-client")
    if outcome.success:
        return outcome.result if isinstance(outcome.result, dict) else {
            "success": True, "result": outcome.result}
    return {"success": False, "error": outcome.error,
            "error_code": outcome.error_code, "call_id": outcome.call_id,
            "should_retry": outcome.should_retry}


try:
    from mcp.server import Server
    from mcp.types import Tool, CallToolResult

    # 全局 MCP Server 实例（供 main.py 使用）
    mcp_server = Server("codefix-agent")

    @mcp_server.list_tools()
    async def list_mcp_tools() -> list[Tool]:
        """MCP SDK 工具发现接口"""
        schemas = get_tool_schemas()
        return [
            Tool(
                name=s["name"],
                description=s["description"],
                inputSchema=s["inputSchema"]
            )
            for s in schemas
        ]

    @mcp_server.call_tool()
    async def mcp_call_tool(name: str, arguments: dict) -> CallToolResult:
        """MCP SDK 工具调用接口"""
        result = call_tool(name, arguments, workspace_root=_workspace_root)
        return CallToolResult(
            content=[{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
            isError=result.get("success") is False
        )

    MCP_SDK_AVAILABLE = True

except ImportError:
    MCP_SDK_AVAILABLE = False
    logger.warning("MCP SDK not installed. Run: pip install mcp to enable MCP Server mode.")
