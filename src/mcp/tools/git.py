"""
MCP Git Tools
=============
读取 Git 历史、blame 信息，辅助理解 bug 上下文。
"""

from __future__ import annotations

import os
import re
import logging
import subprocess
from pathlib import Path
from typing import Optional, List

logger = logging.getLogger(__name__)


def _run_git(cwd: str, *args: str) -> dict:
    """封装 git 命令执行"""
    try:
        result = subprocess.run(
            ["git"] + list(args),
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=30
        )
        return {
            "success": result.returncode == 0,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "returncode": result.returncode
        }
    except subprocess.TimeoutExpired:
        return {"success": False, "stdout": "", "stderr": "Git command timeout", "returncode": -1}
    except FileNotFoundError:
        return {"success": False, "stdout": "", "stderr": "Git not found", "returncode": -1}
    except Exception as e:
        return {"success": False, "stdout": "", "stderr": str(e), "returncode": -1}


def is_git_repo(path: str) -> dict:
    """检查路径是否在 Git 仓库中"""
    cwd = Path(path)
    result = _run_git(str(cwd), "rev-parse", "--is-inside-work-tree")
    is_repo = result["success"] and "true" in result["stdout"].lower()
    return {
        "success": True,
        "is_git_repo": is_repo,
        "path": str(cwd.resolve())
    }


def get_file_history(
    file_path: str,
    max_count: int = 20,
    format: str = "oneline"
) -> dict:
    """
    获取文件的提交历史。

    Args:
        file_path: 文件路径（相对于仓库根目录或绝对路径）
        max_count: 最大返回条数
        format: 输出格式，支持 oneline、short、full

    Returns:
        包含 commits 列表的字典
    """
    cwd = _find_git_root(file_path)
    if not cwd:
        return {"success": False, "error": "Not a git repository", "commits": []}

    # 使用相对路径
    rel_path = str(Path(file_path).relative_to(cwd))

    result = _run_git(cwd, "log", f"--format=%H|%ai|%an|%s", f"--max-count={max_count}", "--", rel_path)
    if not result["success"]:
        return {"success": False, "error": result["stderr"], "commits": []}

    commits = []
    for line in result["stdout"].strip().split("\n"):
        if not line:
            continue
        parts = line.split("|", 3)
        if len(parts) >= 4:
            commits.append({
                "hash": parts[0][:8],
                "full_hash": parts[0],
                "date": parts[1],
                "author": parts[2],
                "message": parts[3]
            })

    return {
        "success": True,
        "file": rel_path,
        "commits": commits,
        "total": len(commits)
    }


def get_blame(
    file_path: str,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None
) -> dict:
    """
    获取文件的 blame 信息：每行代码的最后修改信息。

    Args:
        file_path: 文件路径
        start_line: 起始行号（1-indexed）
        end_line: 结束行号

    Returns:
        包含 lines 列表的字典，每行包含 hash、author、date、summary
    """
    cwd = _find_git_root(file_path)
    if not cwd:
        return {"success": False, "error": "Not a git repository", "lines": []}

    rel_path = str(Path(file_path).relative_to(cwd))

    args = ["blame", "--line-porcelain"]
    if start_line and end_line:
        args.append(f"-L {start_line},{end_line}")
    elif start_line:
        args.append(f"-L {start_line},+100")
    args.extend(["--", rel_path])

    result = _run_git(cwd, *args)
    if not result["success"]:
        return {"success": False, "error": result["stderr"], "lines": []}

    # 解析 porcelain 格式
    lines = []
    current_line = {}

    for line in result["stdout"].split("\n"):
        if line.startswith("author "):
            current_line["author"] = line[7:]
        elif line.startswith("author-time "):
            current_line["timestamp"] = int(line[12:])
        elif line.startswith("summary "):
            current_line["message"] = line[8:]
        elif line.startswith("previous "):
            current_line["previous"] = line[9:]
        elif line.startswith("\t"):
            current_line["content"] = line[1:]
            lines.append(current_line)
            current_line = {}

    return {
        "success": True,
        "file": rel_path,
        "lines": lines,
        "total": len(lines)
    }


def get_diff(
    path: str,
    commit: Optional[str] = None,
    staged: bool = False,
    cached: bool = False
) -> dict:
    """
    获取文件或仓库的 diff。

    Args:
        path: 文件或目录路径
        commit: 指定 commit 的 diff，不指定则显示工作区 diff
        staged: 显示已暂存的 diff
        cached: staged 的别名

    Returns:
        包含 diff 字符串的字典
    """
    cwd = _find_git_root(path)
    if not cwd:
        return {"success": False, "error": "Not a git repository", "diff": ""}

    use_staged = staged or cached

    if commit:
        args = ["diff", commit, "--", str(Path(path).relative_to(cwd))]
    elif use_staged:
        args = ["diff", "--cached", "--", str(Path(path).relative_to(cwd))]
    else:
        args = ["diff", "--", str(Path(path).relative_to(cwd))]

    result = _run_git(cwd, *args)

    return {
        "success": result["returncode"] in (0, 1),  # 0=无变化，1=有变化
        "diff": result["stdout"],
        "has_changes": result["returncode"] == 1,
        "path": str(Path(path).resolve())
    }


def get_current_branch(repo_path: str) -> dict:
    """获取当前分支名"""
    cwd = _find_git_root(repo_path)
    if not cwd:
        return {"success": False, "error": "Not a git repository", "branch": ""}

    result = _run_git(cwd, "branch", "--show-current")
    branch = result["stdout"].strip()

    return {
        "success": True,
        "branch": branch,
        "repo": cwd
    }


def get_status(repo_path: str) -> dict:
    """
    获取仓库当前状态：有哪些文件被修改/新增/删除。

    Returns:
        包含 files 列表的字典，每个文件有 path、status
    """
    cwd = _find_git_root(repo_path)
    if not cwd:
        return {"success": False, "error": "Not a git repository", "files": []}

    result = _run_git(cwd, "status", "--porcelain")
    if not result["success"]:
        return {"success": False, "error": result["stderr"], "files": []}

    files = []
    for line in result["stdout"].strip().split("\n"):
        if not line or len(line) < 3:
            continue
        status = line[:2].strip()
        file_path = line[3:]
        files.append({
            "status": status,
            "path": file_path,
            "is_modified": "M" in status,
            "is_new": status == "??" or status == "A",
            "is_deleted": "D" in status
        })

    return {
        "success": True,
        "files": files,
        "total": len(files),
        "repo": cwd
    }


def get_last_commit_for_lines(
    file_path: str,
    line_numbers: List[int]
) -> dict:
    """
    获取指定行号的最后一次修改信息。

    Args:
        file_path: 文件路径
        line_numbers: 行号列表（1-indexed）

    Returns:
        每行对应的 commit 信息字典
    """
    cwd = _find_git_root(file_path)
    if not cwd:
        return {"success": False, "error": "Not a git repository", "line_commits": []}

    rel_path = str(Path(file_path).relative_to(cwd))
    line_commits = []

    for line_num in line_numbers:
        # 获取该行的最后一次修改
        result = _run_git(cwd, "log", "-1", f"--format=%H|%ai|%an|%s", f"-L {line_num},{line_num}", "--", rel_path)
        if result["success"] and result["stdout"].strip():
            parts = result["stdout"].strip().split("|", 3)
            if len(parts) >= 4:
                line_commits.append({
                    "line": line_num,
                    "hash": parts[0][:8],
                    "date": parts[1],
                    "author": parts[2],
                    "message": parts[3]
                })
        else:
            line_commits.append({
                "line": line_num,
                "hash": None,
                "error": "Could not get blame info"
            })

    return {
        "success": True,
        "file": rel_path,
        "line_commits": line_commits
    }


def _find_git_root(path: str) -> Optional[str]:
    """向上查找 Git 仓库根目录"""
    try:
        p = Path(path).resolve()
        if p.is_file():
            p = p.parent

        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(p),
            capture_output=True,
            text=True,
            timeout=5
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:
        pass
    return None
