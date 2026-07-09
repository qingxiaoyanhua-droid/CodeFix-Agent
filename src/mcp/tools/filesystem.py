"""
MCP Filesystem Tools
===================
安全文件系统操作：读取、搜索、分析源码文件。
不通过 shell，直接读写文件内容。
"""

from __future__ import annotations

import os
import re
import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# ==================== 文件操作工具 ====================

def read_file(
    path: str,
    encoding: str = "utf-8",
    max_lines: int = 5000
) -> dict:
    """
    读取文件内容。

    Args:
        path: 文件绝对路径
        encoding: 编码，默认 utf-8
        max_lines: 最大行数，防止超长文件

    Returns:
        包含 content、line_count、truncated 字段的字典
    """
    try:
        p = Path(path)
        if not p.exists():
            return {
                "success": False,
                "error": f"File not found: {path}",
                "content": "",
                "line_count": 0
            }

        with open(p, "r", encoding=encoding) as f:
            lines = f.readlines()

        truncated = len(lines) > max_lines
        content = "".join(lines[:max_lines])

        return {
            "success": True,
            "content": content,
            "line_count": len(lines),
            "truncated": truncated,
            "path": str(p.resolve())
        }

    except UnicodeDecodeError:
        return {
            "success": False,
            "error": f"Encoding error: cannot read {path} as {encoding}",
            "content": "",
            "line_count": 0
        }
    except Exception as e:
        return {
            "success": False,
            "error": f"Read error: {str(e)}",
            "content": "",
            "line_count": 0
        }


def list_directory(
    path: str,
    include_files: bool = True,
    include_dirs: bool = True,
    max_items: int = 100,
    extensions_filter: Optional[list] = None
) -> dict:
    """
    列出目录内容。

    Args:
        path: 目录路径
        include_files: 是否包含文件
        include_dirs: 是否包含子目录
        max_items: 最大返回数量
        extensions_filter: 仅返回特定扩展名的文件，如 [".py", ".js"]

    Returns:
        包含 items 列表和 total_count 的字典
    """
    try:
        p = Path(path)
        if not p.exists():
            return {"success": False, "error": f"Directory not found: {path}", "items": []}
        if not p.is_dir():
            return {"success": False, "error": f"Not a directory: {path}", "items": []}

        items = []
        for entry in sorted(p.iterdir()):
            if not include_files and entry.is_file():
                continue
            if not include_dirs and entry.is_dir():
                continue
            if extensions_filter and entry.suffix not in extensions_filter:
                continue

            items.append({
                "name": entry.name,
                "type": "directory" if entry.is_dir() else "file",
                "path": str(entry.resolve()),
                "extension": entry.suffix,
                "size": entry.stat().st_size if entry.is_file() else 0
            })

            if len(items) >= max_items:
                break

        return {
            "success": True,
            "items": items,
            "total_count": len(items),
            "path": str(p.resolve())
        }

    except PermissionError:
        return {"success": False, "error": "Permission denied", "items": []}
    except Exception as e:
        return {"success": False, "error": str(e), "items": []}


def search_in_file(
    path: str,
    pattern: str,
    case_sensitive: bool = False,
    regex: bool = True,
    context_lines: int = 2
) -> dict:
    """
    在文件中搜索匹配的代码行。

    Args:
        path: 文件路径
        pattern: 搜索模式
        case_sensitive: 是否大小写敏感
        regex: 是否使用正则表达式
        context_lines: 周围显示的行数

    Returns:
        包含 matches 列表的字典
    """
    try:
        p = Path(path)
        if not p.exists() or not p.is_file():
            return {"success": False, "error": f"Not a file: {path}", "matches": []}

        with open(p, "r", encoding="utf-8") as f:
            lines = f.readlines()

        if regex:
            flags = 0 if case_sensitive else re.IGNORECASE
            compiled = re.compile(pattern, flags)
        else:
            compiled = None

        matches = []
        for i, line in enumerate(lines, 1):
            text = line
            if not case_sensitive:
                text = text.lower()
                search_pattern = pattern.lower()
            else:
                search_pattern = pattern

            found = compiled.search(text) if regex else search_pattern in text
            if found:
                start = max(0, i - context_lines - 1)
                end = min(len(lines), i + context_lines)
                context = lines[start:end]

                matches.append({
                    "line_number": i,
                    "line_content": line.rstrip(),
                    "context": "".join(context).rstrip(),
                    "match_start": found.start() if regex else text.find(search_pattern),
                    "match_end": found.end() if regex else text.find(search_pattern) + len(search_pattern)
                })

        return {
            "success": True,
            "matches": matches,
            "total_matches": len(matches),
            "path": str(p.resolve())
        }

    except Exception as e:
        return {"success": False, "error": str(e), "matches": []}


def get_code_structure(
    path: str,
    language: str = "python"
) -> dict:
    """
    提取代码结构信息：函数、类定义。

    Args:
        path: 文件路径
        language: 语言类型，支持 python, javascript, typescript

    Returns:
        包含 functions、classes 列表的字典
    """
    try:
        p = Path(path)
        if not p.exists():
            return {"success": False, "error": f"File not found: {path}", "functions": [], "classes": []}

        with open(p, "r", encoding="utf-8") as f:
            content = f.read()

        functions = []
        classes = []

        if language == "python":
            # 提取函数定义
            func_pattern = re.compile(r"^(\s*)def\s+(\w+)\s*\([^)]*\)\s*(?:->\s*[^:]+)?\s*:", re.MULTILINE)
            for match in func_pattern.finditer(content):
                indent = match.start(1)
                name = match.group(2)
                line_num = content[:match.start()].count("\n") + 1
                functions.append({"name": name, "line": line_num, "indent": len(indent)})

            # 提取类定义
            class_pattern = re.compile(r"^(\s*)class\s+(\w+)(?:\([^)]*\))?\s*:", re.MULTILINE)
            for match in class_pattern.finditer(content):
                indent = match.start(1)
                name = match.group(2)
                line_num = content[:match.start()].count("\n") + 1
                classes.append({"name": name, "line": line_num, "indent": len(indent)})

        elif language in ("javascript", "typescript"):
            # 提取函数定义
            func_pattern = re.compile(r"(?:function\s+(\w+)|const\s+(\w+)\s*=\s*(?:async\s*)?\(|(\w+)\s*\([^)]*\)\s*\{)")
            for match in func_pattern.finditer(content):
                name = match.group(1) or match.group(2) or match.group(3)
                if name:
                    line_num = content[:match.start()].count("\n") + 1
                    functions.append({"name": name, "line": line_num})

            # 提取类定义
            class_pattern = re.compile(r"class\s+(\w+)")
            for match in class_pattern.finditer(content):
                line_num = content[:match.start()].count("\n") + 1
                classes.append({"name": match.group(1), "line": line_num})

        return {
            "success": True,
            "functions": functions,
            "classes": classes,
            "total_functions": len(functions),
            "total_classes": len(classes),
            "path": str(p.resolve())
        }

    except Exception as e:
        return {"success": False, "error": str(e), "functions": [], "classes": []}


def get_file_info(path: str) -> dict:
    """
    获取文件元信息。

    Returns:
        包含 size、modified、extension 等信息的字典
    """
    try:
        p = Path(path)
        if not p.exists():
            return {"success": False, "error": f"Not found: {path}"}

        stat = p.stat()
        return {
            "success": True,
            "path": str(p.resolve()),
            "name": p.name,
            "extension": p.suffix,
            "size_bytes": stat.st_size,
            "size_kb": round(stat.st_size / 1024, 2),
            "modified_timestamp": stat.st_mtime,
            "modified_time": str(stat.st_mtime),
            "is_file": p.is_file(),
            "is_directory": p.is_dir()
        }

    except Exception as e:
        return {"success": False, "error": str(e)}
