#!/usr/bin/env python3
"""
仓库级别 AST 扫描 + 函数调用图构建
=====================================
目标：
  1. 扫描整个 repo，提取所有文件的函数
  2. 构建函数级调用图 (who calls who)
  3. 根据错误栈定位到具体函数
  4. 生成给模型看的项目结构摘要

集成方式：
  analyzer = RepoAnalyzer("/path/to/repo")
  report = analyzer.analyze()
  summary = analyzer.generate_context(target_function="process_data")
"""

from __future__ import annotations

import os
import re
import json
import logging
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple, Any
from dataclasses import dataclass, field
from collections import defaultdict

logger = logging.getLogger(__name__)


# ==================== 数据结构 ====================

@dataclass
class FuncDef:
    """一个函数的定义信息"""
    name: str
    file_path: str              # 相对路径
    start_line: int             # 1-indexed
    end_line: int
    qual_name: str              # qualified name: "module.ClassName.method"
    calls: List[str] = field(default_factory=list)   # 调用了哪些函数
    called_by: List[str] = field(default_factory=list)  # 被谁调用
    params: List[str] = field(default_factory=list)
    docstring: str = ""

    @property
    def loc(self) -> int:
        return self.end_line - self.start_line + 1

    def to_dict(self) -> Dict:
        return {
            "name": self.name,
            "qual_name": self.qual_name,
            "file": self.file_path,
            "lines": f"{self.start_line}-{self.end_line}",
            "loc": self.loc,
            "calls": self.calls,
            "called_by": self.called_by,
            "params": self.params,
        }


@dataclass
class RepoReport:
    """仓库分析报告"""
    root: str
    language: str
    total_files: int = 0
    total_functions: int = 0
    modules: List[str] = field(default_factory=list)     # 顶级模块
    call_graph: Dict[str, List[str]] = field(default_factory=dict)  # func_id -> [callees]
    functions: Dict[str, FuncDef] = field(default_factory=dict)      # func_id -> FuncDef
    file_map: Dict[str, List[str]] = field(default_factory=dict)    # file -> [func_ids]

    def find_function(self, name: str) -> Optional[FuncDef]:
        """模糊匹配函数名"""
        for fid, f in self.functions.items():
            if name == f.name or name in f.qual_name:
                return f
        return None

    def find_functions_in_file(self, file_path: str) -> List[FuncDef]:
        """找某个文件里的所有函数"""
        funcs = []
        for fid, f in self.functions.items():
            if file_path in f.file_path or f.file_path.endswith(file_path):
                funcs.append(f)
        return funcs

    def find_call_chain(self, caller: str, callee: str, max_depth: int = 5) -> List[List[str]]:
        """找从 caller 到 callee 的调用链（可能有多个）"""
        chains = []

        def dfs(current: str, path: List[str], depth: int):
            if depth > max_depth:
                return
            if current == callee:
                chains.append(path[:])
                return
            for next_func in self.call_graph.get(current, []):
                if next_func not in path:
                    path.append(next_func)
                    dfs(next_func, path, depth + 1)
                    path.pop()

        dfs(caller, [caller], 0)
        return chains

    def to_summary(self) -> str:
        """生成人类可读的仓库摘要"""
        lines = [
            f"## 仓库分析报告: {self.root}",
            f"- 语言: {self.language}",
            f"- 文件数: {self.total_files}",
            f"- 函数数: {self.total_functions}",
            f"- 模块: {', '.join(self.modules[:10])}",
            "",
            "### 函数列表 (按文件分组)",
        ]

        for file_path, func_ids in sorted(self.file_map.items()):
            lines.append(f"\n#### {file_path}")
            for fid in func_ids:
                f = self.functions[fid]
                lines.append(
                    f"  - {f.qual_name} (line {f.start_line}, {f.loc} LOC)"
                    f"{' -> ' + ', '.join(f.calls[:3]) if f.calls else ''}"
                )

        if self.call_graph:
            lines.append("\n### 调用关系 (Top 20)")
            shown = 0
            for caller, callees in self.call_graph.items():
                if shown >= 20:
                    break
                c = self.functions.get(caller)
                if c and callees:
                    lines.append(f"  {c.qual_name} → {', '.join(callees[:5])}")
                    shown += 1

        return "\n".join(lines)


# ==================== AST 解析器 ====================

@dataclass
class _ParsedFile:
    path: str
    funcs: List[FuncDef]
    raw_calls: Dict[int, List[str]]  # line -> [called_names]


class _PythonParser:
    """Python AST 解析（标准库）"""

    # 标准库/第三方模块，不计入调用分析
    SKIP_MODULES = {
        "os", "sys", "re", "json", "time", "datetime", "collections",
        "typing", "itertools", "functools", "logging", "pathlib",
        "numpy", "pandas", "torch", "tensorflow", "requests", "flask",
        "fastapi", "django", "sqlalchemy", "pytest", "unittest",
        "abc", "ast", "inspect", "traceback", "warnings",
    }

    def __init__(self):
        self._module_stack: List[str] = []  # 当前嵌套的模块名

    def parse(self, source: str, rel_path: str) -> _ParsedFile:
        """解析单个 Python 文件"""
        funcs: List[FuncDef] = []
        raw_calls: Dict[int, List[str]] = defaultdict(list)
        module = self._path_to_module(rel_path)

        try:
            tree = __import__("ast").parse(source)
        except SyntaxError as e:
            logger.warning(f"Syntax error in {rel_path}: {e}")
            return _ParsedFile(rel_path, funcs, raw_calls)

        visitor = _FunctionVisitor(module, raw_calls)
        visitor.visit(tree)
        funcs = visitor.functions

        return _ParsedFile(rel_path, funcs, raw_calls)

    def _path_to_module(self, path: str) -> str:
        """relative path → module name"""
        path = path.replace("/", ".").replace("\\", ".")
        if path.endswith(".py"):
            path = path[:-3]
        if path.startswith("."):
            path = path[1:]
        return path.strip(".")


class _FunctionVisitor:
    """AST visitor：收集函数定义 + 调用"""

    def __init__(self, module: str, raw_calls: Dict):
        self.module = module
        self.raw_calls = raw_calls
        self.functions: List[FuncDef] = []
        self._class_stack: List[str] = []
        self._in_function = False

    def visit(self, node):
        """递归访问 AST 节点"""
        method = f"visit_{node.__class__.__name__}"
        visitor = getattr(self, method, self.generic_visit)
        return visitor(node)

    def generic_visit(self, node):
        for child in getattr(node, "_fields", []):
            if isinstance(child, list):
                for item in child:
                    if hasattr(item, "_fields"):
                        self.visit(item)
            elif hasattr(child, "_fields"):
                self.visit(child)

    def visit_Module(self, node):
        for stmt in node.body:
            self.visit(stmt)

    def visit_ClassDef(self, node):
        self._class_stack.append(node.name)
        for stmt in node.body:
            self.visit(stmt)
        self._class_stack.pop()

    def visit_FunctionDef(self, node):
        self._visit_func(node, is_async=False)

    def visit_AsyncFunctionDef(self, node):
        self._visit_func(node, is_async=True)

    def _visit_func(self, node, is_async: bool):
        qual_name = ".".join(self._class_stack + [node.name]) if self._class_stack else node.name

        params = [arg.arg for arg in node.args.args] if hasattr(node.args, "args") else []

        # 收集函数体内的调用
        calls = self._collect_calls(node)

        func = FuncDef(
            name=node.name,
            qual_name=qual_name,
            file_path="",
            start_line=node.lineno,
            end_line=node.end_lineno or node.lineno,
            params=params,
            calls=calls,
        )
        self.functions.append(func)

        # 继续遍历子节点（找嵌套函数）
        old_in_func = self._in_function
        self._in_function = True
        for stmt in node.body:
            self.visit(stmt)
        self._in_function = old_in_func

    def _collect_calls(self, node) -> List[str]:
        """收集函数体中的函数调用"""
        calls = []
        for child in node.walk() if hasattr(node, "walk") else []:
            if isinstance(child, __import__("ast").Call):
                fn = child.func
                if isinstance(fn, __import__("ast").Name):
                    calls.append(fn.id)
                elif isinstance(fn, __import__("ast").Attribute):
                    calls.append(fn.attr)
        return list(set(calls))  # 去重


# ==================== RepoAnalyzer ====================

class RepoAnalyzer:
    """
    仓库级别 AST 扫描 + 调用图构建

    用法：
        analyzer = RepoAnalyzer("/path/to/repo")
        report = analyzer.analyze()
        summary = analyzer.generate_context(target_file="api/user.py", target_line=42)
    """

    EXT_MAP = {
        ".py": "python",
        ".js": "javascript",
        ".java": "java",
    }

    def __init__(self, root_path: str, language: str = "python"):
        self.root = str(Path(root_path).resolve())
        self.language = language
        self.report: Optional[RepoReport] = None

        self._parser = _PythonParser() if language == "python" else None

    def analyze(self) -> RepoReport:
        """执行全量分析"""
        report = RepoReport(
            root=self.root,
            language=self.language,
        )

        all_funcs: Dict[str, FuncDef] = {}
        file_map: Dict[str, List[str]] = defaultdict(list)

        for root_dir, dirs, files in os.walk(self.root):
            # 跳过隐藏目录、虚拟环境、缓存
            dirs[:] = [
                d for d in dirs
                if not d.startswith(".")
                and d not in {"__pycache__", "node_modules", ".venv", "venv", ".git"}
            ]

            for fname in files:
                ext = Path(fname).suffix
                if ext not in self.EXT_MAP:
                    continue

                fpath = os.path.join(root_dir, fname)
                rel_path = os.path.relpath(fpath, self.root)

                if self.language == "python":
                    parsed = self._analyze_py(fpath, rel_path)
                else:
                    parsed = None

                if parsed:
                    for func in parsed:
                        func_id = self._func_id(func)
                        func.file_path = rel_path
                        all_funcs[func_id] = func
                        file_map[rel_path].append(func_id)

        # 构建模块列表
        modules = sorted(set(
            f.module.split(".")[0] if "." in f.module else f.module
            for f in all_funcs.values()
        ))

        # 构建调用图 + 反向调用
        call_graph: Dict[str, List[str]] = {}
        for func_id, func in all_funcs.items():
            callees = []
            for called_name in func.calls:
                # 尝试解析被调用的函数
                target = self._resolve_call(called_name, func, all_funcs)
                if target:
                    callees.append(target)
                    # 更新被调用者的 called_by
                    if func_id not in all_funcs[target].called_by:
                        all_funcs[target].called_by.append(func_id)

            if callees:
                call_graph[func_id] = callees

        report.total_files = len(file_map)
        report.total_functions = len(all_funcs)
        report.modules = modules
        report.functions = all_funcs
        report.file_map = dict(file_map)
        report.call_graph = call_graph

        self.report = report
        return report

    def _analyze_py(self, fpath: str, rel_path: str) -> Optional[List[FuncDef]]:
        """解析一个 Python 文件"""
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                source = f.read()
        except Exception as e:
            logger.warning(f"Cannot read {rel_path}: {e}")
            return None

        parsed = self._parser.parse(source, rel_path)
        return parsed.funcs

    def _func_id(self, func: FuncDef) -> str:
        return f"{func.file_path}::{func.qual_name}"

    def _resolve_call(self, called_name: str, caller: FuncDef, all_funcs: Dict[str, FuncDef]) -> Optional[str]:
        """解析一个函数调用指向哪个函数定义"""
        # 1. 优先在同文件内找
        for fid, f in all_funcs.items():
            if f.file_path == caller.file_path and f.name == called_name:
                return fid

        # 2. 在全局函数中找同名
        candidates = [f for f in all_funcs.values() if f.name == called_name]
        if len(candidates) == 1:
            return self._func_id(candidates[0])

        return None

    # ==================== 上下文生成 ====================

    def generate_context(
        self,
        target_file: str = "",
        target_line: int = 0,
        target_function: str = "",
        error_message: str = "",
    ) -> str:
        """
        根据错误位置生成给模型的上下文

        Args:
            target_file: 报错的文件（相对路径）
            target_line: 报错的行号
            target_function: 报错的函数名
            error_message: 错误信息
        """
        if not self.report:
            self.analyze()

        r = self.report
        lines: List[str] = []

        # 标题
        lines.append(f"# 仓库分析上下文")
        lines.append(f"**仓库根目录**: `{r.root}`")
        lines.append(f"**语言**: {r.language}  **文件**: {r.total_files}  **函数**: {r.total_functions}")
        lines.append(f"**模块**: {' / '.join(r.modules[:8])}")
        lines.append("")

        # 错误定位
        if target_file or target_function:
            lines.append(f"## 错误定位")
            if error_message:
                lines.append(f"**错误信息**: {error_message}")
            if target_file:
                lines.append(f"**目标文件**: `{target_file}`")
            if target_line:
                lines.append(f"**目标行号**: {target_line}")

            # 找到目标函数
            target_func: Optional[FuncDef] = None
            if target_function:
                target_func = r.find_function(target_function)
            elif target_file and target_line:
                funcs_in_file = r.find_functions_in_file(target_file)
                for f in funcs_in_file:
                    if f.start_line <= target_line <= f.end_line:
                        target_func = f
                        break

            if target_func:
                lines.append("")
                lines.append(f"**目标函数**: `{target_func.qual_name}` (line {target_func.start_line}-{target_func.end_line}, {target_func.loc} LOC)")
                lines.append(f"**参数**: {', '.join(target_func.params)}")

                # 调用链
                if target_func.called_by:
                    callers = [r.functions[c].qual_name for c in target_func.called_by if c in r.functions]
                    lines.append(f"**被调用者**: {', '.join(callers)}")
                if target_func.calls:
                    callees = [r.functions[c].qual_name for c in target_func.calls if c in r.functions]
                    lines.append(f"**调用**: {', '.join(callees)}")

                # 调用链追踪
                if target_func.called_by:
                    lines.append("")
                    lines.append("**调用链 (逆向)**:")
                    for caller_id in target_func.called_by[:5]:
                        caller = r.functions.get(caller_id)
                        if caller:
                            chain = r.find_call_chain(caller_id, self._func_id(target_func))
                            if chain:
                                path_str = " → ".join(r.functions[fid].qual_name for fid in chain[0])
                                lines.append(f"  - {path_str}")
            else:
                # 没找到函数，显示文件内所有函数
                if target_file:
                    funcs_in_file = r.find_functions_in_file(target_file)
                    if funcs_in_file:
                        lines.append(f"**文件内函数 ({len(funcs_in_file)} 个)**:")
                        for f in funcs_in_file:
                            lines.append(f"  - `{f.qual_name}` (line {f.start_line})")

        # 项目结构摘要（token 友好）
        lines.append("")
        lines.append("## 项目结构摘要")
        for module in r.modules[:6]:
            module_funcs = [f for fid, f in r.functions.items() if f.qual_name.startswith(module + ".")]
            if module_funcs:
                lines.append(f"### {module}/")
                for f in module_funcs[:8]:
                    lines.append(f"  - `{f.qual_name}` ({f.loc} LOC)")
                if len(module_funcs) > 8:
                    lines.append(f"  ... 还有 {len(module_funcs) - 8} 个函数")

        return "\n".join(lines)


# ==================== 集成到 Orchestrator ====================

def analyze_repo_for_bug(
    repo_path: str,
    error_message: str = "",
    target_file: str = "",
    target_line: int = 0,
) -> str:
    """
    便捷函数：为 Orchestrator 生成仓库上下文

    输入：错误栈信息
    输出：给模型看的项目结构和调用链摘要
    """
    analyzer = RepoAnalyzer(repo_path)
    report = analyzer.analyze()
    return analyzer.generate_context(
        target_file=target_file,
        target_line=target_line,
        error_message=error_message,
    )


# ==================== 示例 ====================

if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("用法: python repo_analyzer.py /path/to/repo [--target file.py --line 42]")
        sys.exit(1)

    repo_path = sys.argv[1]
    target_file = ""
    target_line = 0

    for i, arg in enumerate(sys.argv[2:], 2):
        if arg == "--target" and i + 1 < len(sys.argv):
            target_file = sys.argv[i + 1]
        if arg == "--line" and i + 1 < len(sys.argv):
            target_line = int(sys.argv[i + 1])

    report = analyze_repo_for_bug(
        repo_path,
        error_message="IndexError: list index out of range",
        target_file=target_file,
        target_line=target_line,
    )

    print(report)
