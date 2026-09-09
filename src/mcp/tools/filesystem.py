"""
MCP Filesystem Tools
===================
安全文件系统操作：读取、搜索、分析源码文件。
不通过 shell，直接读写文件内容。
"""

from __future__ import annotations

import os
import re
import json
import shutil
import subprocess
import logging
from fnmatch import fnmatch
from pathlib import Path
from typing import Optional, List

logger = logging.getLogger(__name__)

_SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", "dist", "build", "__pycache__", ".venv", "venv"}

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


def glob_files(
    root_path: str,
    pattern: str = "**/*",
    max_results: int = 200,
    include_hidden: bool = False,
) -> dict:
    """Find repository files by glob pattern without invoking a shell."""
    try:
        root = Path(root_path).resolve()
        if not root.is_dir():
            return {"success": False, "error": f"Not a directory: {root_path}", "files": []}

        files = []
        for path in root.glob(pattern):
            if not path.is_file():
                continue
            relative = path.relative_to(root)
            if any(part in _SKIP_DIRS for part in relative.parts):
                continue
            if not include_hidden and any(part.startswith(".") for part in relative.parts):
                continue
            files.append({
                "path": str(path.resolve()),
                "relative_path": relative.as_posix(),
                "size_bytes": path.stat().st_size,
            })
            if len(files) >= max(1, max_results):
                break

        return {
            "success": True,
            "root_path": str(root),
            "pattern": pattern,
            "files": files,
            "total_files": len(files),
            "truncated": len(files) >= max(1, max_results),
        }
    except (OSError, ValueError) as e:
        return {"success": False, "error": str(e), "files": []}


def _matches_globs(relative_path: str, include_globs: List[str]) -> bool:
    return not include_globs or any(fnmatch(relative_path, item) for item in include_globs)


def search_code(
    root_path: str,
    pattern: str,
    include_globs: Optional[List[str]] = None,
    case_sensitive: bool = False,
    regex: bool = True,
    context_lines: int = 2,
    max_matches: int = 100,
) -> dict:
    """Search text across a repository, preferring ripgrep with a Python fallback."""
    root = Path(root_path).resolve()
    if not root.is_dir():
        return {"success": False, "error": f"Not a directory: {root_path}", "matches": []}
    if not pattern:
        return {"success": False, "error": "pattern must not be empty", "matches": []}

    globs = include_globs or []
    rg_path = shutil.which("rg")
    if rg_path:
        args = [rg_path, "--json", "--line-number", "--color", "never"]
        if not case_sensitive:
            args.append("--ignore-case")
        if not regex:
            args.append("--fixed-strings")
        for item in globs:
            args.extend(["--glob", item])
        for skipped in sorted(_SKIP_DIRS):
            args.extend(["--glob", f"!{skipped}/**"])
        args.extend([pattern, str(root)])
        try:
            completed = subprocess.run(
                args,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                check=False,
            )
            matches = []
            for raw_line in completed.stdout.splitlines():
                try:
                    event = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if event.get("type") != "match":
                    continue
                data = event["data"]
                absolute = Path(data["path"]["text"]).resolve()
                submatches = data.get("submatches") or []
                matches.append({
                    "path": str(absolute),
                    "relative_path": absolute.relative_to(root).as_posix(),
                    "line_number": data.get("line_number"),
                    "line_content": data.get("lines", {}).get("text", "").rstrip("\r\n"),
                    "match_start": submatches[0].get("start") if submatches else None,
                    "match_end": submatches[0].get("end") if submatches else None,
                })
                if len(matches) >= max(1, max_matches):
                    break
            return {
                "success": completed.returncode in (0, 1),
                "engine": "ripgrep",
                "root_path": str(root),
                "matches": matches,
                "total_matches": len(matches),
                "truncated": len(matches) >= max(1, max_matches),
                "error": completed.stderr.strip() if completed.returncode not in (0, 1) else "",
            }
        except (OSError, subprocess.TimeoutExpired) as e:
            logger.warning(f"ripgrep search failed, using Python fallback: {e}")

    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        compiled = re.compile(pattern if regex else re.escape(pattern), flags)
    except re.error as e:
        return {"success": False, "error": f"Invalid regex: {e}", "matches": []}

    matches = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        relative_text = relative.as_posix()
        if any(part in _SKIP_DIRS for part in relative.parts) or not _matches_globs(relative_text, globs):
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        for line_number, line in enumerate(lines, 1):
            found = compiled.search(line)
            if not found:
                continue
            start = max(0, line_number - context_lines - 1)
            end = min(len(lines), line_number + context_lines)
            matches.append({
                "path": str(path.resolve()),
                "relative_path": relative_text,
                "line_number": line_number,
                "line_content": line,
                "context": "\n".join(lines[start:end]),
                "match_start": found.start(),
                "match_end": found.end(),
            })
            if len(matches) >= max(1, max_matches):
                return {
                    "success": True, "engine": "python", "root_path": str(root),
                    "matches": matches, "total_matches": len(matches), "truncated": True,
                }
    return {
        "success": True,
        "engine": "python",
        "root_path": str(root),
        "matches": matches,
        "total_matches": len(matches),
        "truncated": False,
    }


def build_progressive_context(
    root_path: str,
    query: str,
    level: int = 1,
    include_globs: Optional[List[str]] = None,
    token_budget: int = 8000,
) -> dict:
    """Build a bounded context package that expands after failed attempts."""
    level = min(3, max(1, int(level)))
    match_limits = {1: 5, 2: 12, 3: 24}
    context_lines = {1: 3, 2: 8, 3: 16}
    result = search_code(
        root_path=root_path,
        pattern=query,
        include_globs=include_globs,
        case_sensitive=False,
        regex=False,
        context_lines=context_lines[level],
        max_matches=match_limits[level],
    )
    if not result.get("success"):
        return result

    remaining_chars = max(1000, token_budget * 4)
    excerpts = []
    seen = set()
    for match in result.get("matches", []):
        key = (match.get("relative_path"), match.get("line_number"))
        if key in seen or remaining_chars <= 0:
            continue
        seen.add(key)
        context = match.get("context")
        if not context and match.get("path") and match.get("line_number"):
            try:
                lines = Path(match["path"]).read_text(encoding="utf-8").splitlines()
                line_index = max(0, int(match["line_number"]) - 1)
                radius = context_lines[level]
                context = "\n".join(lines[max(0, line_index - radius):line_index + radius + 1])
            except (OSError, UnicodeDecodeError, ValueError):
                context = None
        context = context or match.get("line_content", "")
        excerpt = context[:remaining_chars]
        excerpts.append({
            "path": match.get("path"),
            "relative_path": match.get("relative_path"),
            "line_number": match.get("line_number"),
            "content": excerpt,
        })
        remaining_chars -= len(excerpt)

    return {
        "success": True,
        "level": level,
        "query": query,
        "engine": result.get("engine"),
        "token_budget": token_budget,
        "estimated_tokens": sum(len(item["content"]) for item in excerpts) // 4,
        "excerpts": excerpts,
        "source_matches": result.get("total_matches", 0),
        "truncated": result.get("truncated", False) or remaining_chars <= 0,
    }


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
