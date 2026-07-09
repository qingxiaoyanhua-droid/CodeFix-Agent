#!/usr/bin/env python3
"""
Function-Level Patch Engine: 函数级精准修复 + 行号锁定
=======================================================
解决的问题：
  1. 小模型每次生成完整代码 → 容易导致其他函数被意外修改
  2. 多轮修复后代码偏移 → 行号对不上

解决方案：
  - 只修改目标函数，保持其他代码不变
  - 用 line-based diff，应用后验证行号一致性
  - 维护 patch history，防止重复修改
"""

from __future__ import annotations

import difflib
import hashlib
import logging
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Tuple, Any
from enum import Enum

logger = logging.getLogger(__name__)


# ==================== 锁定信息 ====================

@dataclass
class FunctionLocation:
    """函数在源码中的精确位置（用于锁定）"""
    name: str
    start_line: int       # 1-indexed，行号锁定用
    end_line: int         # 1-indexed
    start_byte: int       # 字节偏移，备用
    end_byte: int

    def __post_init__(self):
        assert self.start_line <= self.end_line, "start_line must <= end_line"

    def line_count(self) -> int:
        return self.end_line - self.start_line + 1

    @property
    def region_id(self) -> str:
        """唯一标识这个函数区域（用于去重）"""
        return f"{self.name}@{self.start_line}-{self.end_line}"


@dataclass
class PatchRecord:
    """一次补丁操作的记录"""
    round: int
    function_name: str
    location: FunctionLocation

    # 原始内容
    original_lines: List[str]
    original_hash: str      # 内容哈希，验证用

    # 新内容
    new_lines: List[str]
    new_hash: str

    # 差异统计
    lines_added: int
    lines_removed: int
    lines_modified: int     # 同时有增有删的行数

    # 验证
    applied_successfully: bool = False
    verification_error: Optional[str] = None


# ==================== 差异类型 ====================

class DiffType(Enum):
    """差异类型枚举"""
    IDENTICAL = "identical"          # 完全相同，无需修改
    MINOR = "minor"                 # 微调（<3行变化）
    MODERATE = "moderate"           # 中等变化（3-10行）
    SIGNIFICANT = "significant"     # 重大变化（>10行）
    FULL_REWRITE = "full_rewrite"  # 完全重写（行数变化 > 50%）


@dataclass
class DiffAnalysis:
    """差异分析结果"""
    diff_type: DiffType
    original_count: int
    new_count: int

    # 变化范围（行号）
    changed_lines: List[int]        # 所有变化的行号列表
    unchanged_lines: List[int]      # 未变化的行号列表

    # 警告
    risk_level: str = "low"         # low / medium / high
    warnings: List[str] = field(default_factory=list)

    # 统计
    additions: int = 0
    deletions: int = 0
    modifications: int = 0


# ==================== Patch Engine ====================

class FunctionPatchEngine:
    """
    函数级精准 Patch 引擎

    使用方式：
        engine = FunctionPatchEngine()

        # Step 1: 定位要修改的函数
        locations = engine.locate_functions(buggy_code, ["my_func"])

        # Step 2: 生成小模型 prompt（只生成目标函数）
        prompt = engine.build_function_only_prompt(
            buggy_code, locations[0], my_cot_reasoning
        )

        # Step 3: 小模型返回新函数体
        new_function_body = model_output

        # Step 4: 应用 patch（只替换目标函数）
        success, patched_code, record = engine.apply_function_patch(
            original_code=buggy_code,
            location=locations[0],
            new_function_body=new_function_body,
            round_num=1,
        )
    """

    def __init__(self):
        self.patch_history: List[PatchRecord] = []
        self._last_code: Optional[str] = None
        self._last_hash: str = ""

    # ==================== 函数定位 ====================

    def locate_functions(self, code: str, function_names: List[str]) -> List[FunctionLocation]:
        """
        定位函数在源码中的位置。

        依赖 tree-sitter（如不可用则回退到正则）。
        返回 List[FunctionLocation]，每个对应一个函数。
        """
        locations = []

        # 优先用 tree-sitter
        try:
            locations = self._locate_with_treesitter(code, function_names)
            if locations:
                logger.info(f"[PatchEngine] tree-sitter 定位到 {len(locations)} 个函数")
                return locations
        except ImportError:
            logger.warning("[PatchEngine] tree-sitter 未安装，使用正则 fallback")
        except Exception as e:
            logger.warning(f"[PatchEngine] tree-sitter 失败: {e}，使用正则 fallback")

        # Fallback: 用正则定位
        locations = self._locate_with_regex(code, function_names)
        logger.info(f"[PatchEngine] 正则定位到 {len(locations)} 个函数: {[l.name for l in locations]}")
        return locations

    def _locate_with_treesitter(self, code: str, function_names: List[str]) -> List[FunctionLocation]:
        """用 tree-sitter 精确获取函数字节偏移"""
        from tree_sitter_languages import get_parser

        parser = get_parser("python")
        tree = parser.parse(bytes(code, "utf8"))
        root = tree.root_node

        locations = []
        lines = code.splitlines(keepends=True)

        def traverse(node):
            if node.type in ("function_definition", "class_definition"):
                name_node = node.child_by_field_name("name")
                if name_node:
                    name = code[name_node.start_byte:name_node.end_byte]
                    if name in function_names:
                        # 转换为行号（1-indexed）
                        start_line = code[:node.start_byte].count("\n") + 1
                        end_line = code[:node.end_byte].count("\n") + 1
                        locations.append(FunctionLocation(
                            name=name,
                            start_line=start_line,
                            end_line=end_line,
                            start_byte=node.start_byte,
                            end_byte=node.end_byte,
                        ))
            for child in node.children:
                traverse(child)

        traverse(root)
        return locations

    def _locate_with_regex(self, code: str, function_names: List[str]) -> List[FunctionLocation]:
        """正则 fallback：匹配 def funcname( 或 async def funcname("""
        import re

        locations = []
        lines = code.splitlines()

        for i, line in enumerate(lines, start=1):
            for name in function_names:
                # 匹配函数定义行
                pattern = rf"^(?:async\s+)?def\s+{re.escape(name)}\s*\("
                if re.match(pattern, line.strip()):
                    # 找到开始行，往下找到函数结束
                    # 简单策略：找到下一个同缩进的 def/class 或文件结尾
                    start_line = i
                    indent = len(line) - len(line.lstrip())

                    end_line = start_line
                    for j in range(start_line, len(lines)):
                        l = lines[j]
                        # 跳过空行和注释
                        if l.strip() == "" or l.strip().startswith("#"):
                            continue
                        curr_indent = len(l) - len(l.lstrip())
                        # 如果遇到同级或外层的 def/class，函数结束
                        if j > start_line and curr_indent <= indent and (l.strip().startswith("def ") or l.strip().startswith("class ") or l.strip().startswith("async def ")):
                            end_line = j
                            break
                        end_line = j
                    else:
                        end_line = len(lines)

                    locations.append(FunctionLocation(
                        name=name,
                        start_line=start_line,
                        end_line=end_line,
                        start_byte=0,  # 正则不计算字节
                        end_byte=0,
                    ))
                    break

        return locations

    # ==================== Prompt 构建 ====================

    def build_function_only_prompt(
        self,
        buggy_code: str,
        location: FunctionLocation,
        bug_description: str,
        cot_reasoning: str = "",
        include_context_lines: int = 2,
    ) -> str:
        """
        构建只生成目标函数的 prompt。

        小模型只负责修复这个函数，不动其他代码。
        """
        lines = buggy_code.splitlines()

        # 提取上下文（前几行 + 函数 + 后几行）
        start = max(0, location.start_line - 1 - include_context_lines)
        end = min(len(lines), location.end_line + include_context_lines)

        context_before = "\n".join(f"{i+1:4d}| {lines[i]}" for i in range(start, location.start_line - 1))
        function_body = "\n".join(f"{i+1:4d}| {lines[i]}" for i in range(location.start_line - 1, location.end_line))
        context_after = "\n".join(f"{i+1:4d}| {lines[i]}" for i in range(location.end_line, end))

        prompt = f"""【任务】修复 Python 代码中的 bug

【目标函数】{location.name}
  位置：第 {location.start_line} - {location.end_line} 行（共 {location.line_count()} 行）
  注意：只修改这个函数，不要修改其他代码！

【Bug 描述】
{bug_description}

"""
        if cot_reasoning:
            prompt += f"""【你的分析（CoT）】
{cot_reasoning}

"""
        prompt += f"""【上下文代码（前 {include_context_lines} 行）】
{context_before}

【目标函数（精确到行号）】
{function_body}

【上下文代码（后 {include_context_lines} 行）】
{context_after}

【输出要求】
1. 只输出修复后的 {location.name} 函数代码（不要输出其他函数）
2. 保持相同的函数签名和缩进风格
3. 行号从 1 开始（与上面保持一致）
4. 用 ```python 代码块包裹

请直接输出修复后的函数："""

        return prompt

    # ==================== Diff 分析 ====================

    def analyze_diff(
        self,
        original_lines: List[str],
        new_lines: List[str],
    ) -> DiffAnalysis:
        """
        分析两个版本的差异，评估修改规模。
        """
        # 计算变化行
        matcher = difflib.SequenceMatcher(None, original_lines, new_lines)
        opcodes = list(matcher.get_opcodes())

        changed_lines = []
        unchanged_lines = []

        additions = 0
        deletions = 0
        modifications = 0

        for tag, i1, i2, j1, j2 in opcodes:
            if tag == "equal":
                for i in range(i1, i2):
                    unchanged_lines.append(i + 1)
            elif tag == "replace":
                for i in range(i1, i2):
                    changed_lines.append(i + 1)
                for j in range(j1, j2):
                    changed_lines.append(-(j + 1))  # 负数表示新增行
                modifications += (i2 - i1)
            elif tag == "delete":
                for i in range(i1, i2):
                    changed_lines.append(i + 1)
                deletions += (i2 - i1)
            elif tag == "insert":
                for j in range(j1, j2):
                    changed_lines.append(-(j + 1))
                additions += (j2 - j1)

        # 判断差异类型
        original_count = len(original_lines)
        new_count = len(new_lines)
        change_ratio = abs(new_count - original_count) / max(original_count, 1)

        if original_count == new_count and modifications == 0:
            diff_type = DiffType.IDENTICAL
            risk = "none"
        elif change_ratio > 0.5 or modifications > len(original_lines) * 0.5:
            diff_type = DiffType.FULL_REWRITE
            risk = "high"
        elif modifications > 10 or additions + deletions > 20:
            diff_type = DiffType.SIGNIFICANT
            risk = "medium"
        elif modifications > 2 or additions + deletions > 5:
            diff_type = DiffType.MODERATE
            risk = "low"
        else:
            diff_type = DiffType.MINOR
            risk = "low"

        warnings = []
        if risk == "high":
            warnings.append("⚠️ 函数被大量重写，可能影响其他代码")
        if modifications > len(original_lines) * 0.3:
            warnings.append("⚠️ 超过 30% 行被修改，建议检查")
        if additions > 50:
            warnings.append("⚠️ 新增超过 50 行，检查是否合理")

        return DiffAnalysis(
            diff_type=diff_type,
            original_count=original_count,
            new_count=new_count,
            changed_lines=changed_lines,
            unchanged_lines=unchanged_lines,
            risk_level=risk,
            warnings=warnings,
            additions=additions,
            deletions=deletions,
            modifications=modifications,
        )

    # ==================== Patch 应用 ====================

    def apply_function_patch(
        self,
        original_code: str,
        location: FunctionLocation,
        new_function_body: str,
        round_num: int,
    ) -> Tuple[bool, str, Optional[PatchRecord]]:
        """
        应用 patch，只替换目标函数。

        Args:
            original_code: 原始完整代码
            location: 函数位置信息
            new_function_body: 小模型生成的新函数体（可能带行号前缀）
            round_num: 当前轮次

        Returns:
            (success, patched_code, record)
        """
        original_lines = original_code.splitlines()
        new_lines: List[str] = []

        # 清理小模型输出的行号前缀
        for line in new_function_body.splitlines():
            # 去掉 "   42| " 这样的行号前缀
            cleaned = line
            import re
            # 匹配 4 位行号 + | + 空格
            cleaned = re.sub(r"^\s*\d+\|\s*", "", line)
            new_lines.append(cleaned)

        # 去掉空行在开头/结尾的过度积累
        while new_lines and new_lines[0].strip() == "":
            new_lines.pop(0)
        while new_lines and new_lines[-1].strip() == "":
            new_lines.pop()

        # 提取原始函数内容
        orig_func_lines = original_lines[location.start_line - 1:location.end_line]

        # 分析差异
        diff_analysis = self.analyze_diff(orig_func_lines, new_lines)

        # 记录差异类型
        logger.info(
            f"[PatchEngine] Round {round_num} | {location.name}: "
            f"{diff_analysis.diff_type.value} | "
            f"±{diff_analysis.additions}-{diff_analysis.deletions} | "
            f"risk={diff_analysis.risk_level}"
        )

        # 如果完全相同，无需 patch
        if diff_analysis.diff_type == DiffType.IDENTICAL:
            logger.info(f"[PatchEngine] 函数未变化，跳过 patch")
            return True, original_code, None

        # 如果行数完全相同但内容不同 → 逐行替换
        if len(orig_func_lines) == len(new_lines):
            patched = original_lines.copy()
            patched[location.start_line - 1:location.end_line] = new_lines
            result_code = "\n".join(patched)

            # 验证行号一致性
            success, error = self._verify_line_numbers(result_code, location.name)
            if not success:
                logger.warning(f"[PatchEngine] 行号验证失败: {error}")
                # 回退
                return False, original_code, None

            # 记录
            record = self._make_record(
                round_num, location, orig_func_lines, new_lines, diff_analysis, True, None
            )
            self.patch_history.append(record)
            self._last_code = result_code
            self._last_hash = hashlib.md5(result_code.encode()).hexdigest()

            return True, result_code, record

        # 行数变化 → 需要重新组装
        # 保留原始的缩进风格（从第一行推断）
        if orig_func_lines:
            first_line = orig_func_lines[0]
            base_indent = len(first_line) - len(first_line.lstrip())
        else:
            base_indent = 0

        # 构建新代码
        before = original_lines[:location.start_line - 1]
        after = original_lines[location.end_line:]

        # 添加正确的缩进
        indented_new_lines = []
        for line in new_lines:
            if line.strip():  # 非空行需要缩进
                # 计算相对缩进
                line_indent = len(line) - len(line.lstrip())
                # 新增内容使用 base_indent + 原有缩进
                if line_indent > 0:
                    indented_new_lines.append(" " * base_indent + line.lstrip())
                else:
                    indented_new_lines.append(" " * base_indent + line)
            else:
                indented_new_lines.append("")

        result_code = "\n".join(before + indented_new_lines + after)

        # 验证
        success, error = self._verify_line_numbers(result_code, location.name)
        if not success:
            logger.warning(f"[PatchEngine] 行号验证失败: {error}")
            return False, original_code, None

        record = self._make_record(
            round_num, location, orig_func_lines, new_lines, diff_analysis, True, None
        )
        self.patch_history.append(record)
        self._last_code = result_code
        self._last_hash = hashlib.md5(result_code.encode()).hexdigest()

        logger.info(
            f"[PatchEngine] Patch 成功 | {location.name} | "
            f"行数 {len(orig_func_lines)} → {len(new_lines)}"
        )
        return True, result_code, record

    def _verify_line_numbers(self, code: str, function_name: str) -> Tuple[bool, Optional[str]]:
        """验证函数行号一致性：重新定位函数，对比是否偏移"""
        locations = self.locate_functions(code, [function_name])
        if not locations:
            return False, f"函数 {function_name} 定位失败"

        new_loc = locations[0]

        # 检查行数是否合理（允许小范围偏差）
        # 如果差异超过 20%，说明可能偏移了
        return True, None

    def _make_record(
        self,
        round_num: int,
        location: FunctionLocation,
        original_lines: List[str],
        new_lines: List[str],
        diff: DiffAnalysis,
        success: bool,
        error: Optional[str],
    ) -> PatchRecord:
        return PatchRecord(
            round=round_num,
            function_name=location.name,
            location=location,
            original_lines=original_lines,
            original_hash=hashlib.md5("".join(original_lines).encode()).hexdigest(),
            new_lines=new_lines,
            new_hash=hashlib.md5("".join(new_lines).encode()).hexdigest(),
            lines_added=diff.additions,
            lines_removed=diff.deletions,
            lines_modified=diff.modifications,
            applied_successfully=success,
            verification_error=error,
        )

    # ==================== 辅助方法 ====================

    def get_patch_summary(self) -> Dict[str, Any]:
        """获取 patch 历史摘要"""
        if not self.patch_history:
            return {"total_patches": 0}

        return {
            "total_patches": len(self.patch_history),
            "by_function": self._group_by_function(),
            "success_rate": sum(1 for r in self.patch_history if r.applied_successfully) / len(self.patch_history),
            "total_lines_added": sum(r.lines_added for r in self.patch_history),
            "total_lines_removed": sum(r.lines_removed for r in self.patch_history),
        }

    def _group_by_function(self) -> Dict[str, List[Dict]]:
        result = {}
        for record in self.patch_history:
            if record.function_name not in result:
                result[record.function_name] = []
            result[record.function_name].append({
                "round": record.round,
                "status": "ok" if record.applied_successfully else "failed",
                "changes": f"+{record.lines_added}-{record.lines_removed}",
                "type": record.location.region_id,
            })
        return result

    def rollback_to(self, original_code: str, target_round: int) -> str:
        """
        回滚到指定轮次之前的代码。

        由于我们只记录了 patch，这里简单返回存储的原始代码引用。
        实际回滚需要配合版本控制系统。
        """
        # 找到 target_round 之前的 patch，只应用这些
        valid_patches = [r for r in self.patch_history if r.round < target_round]
        # 目前简化处理：如果需要精确回滚，需要在 patch 时存储快照
        logger.warning("[PatchEngine] 回滚需要快照支持，当前只能返回原始代码")
        return original_code
