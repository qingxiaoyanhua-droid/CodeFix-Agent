#!/usr/bin/env python3
"""
ContextCompressor: 5 层上下文压缩管线（参考 Claude Code）
================================================================

设计目标：在多轮重试场景下，把 `SharedContext.trajectory` 的 token 占用压下去，
同时保留对决策有用的尾部信息和错误上下文，避免模型"中途失忆"。

层级（按从轻到重）：
  0. cot_step_aware  - 聚焦小模型 CoT 4 步结构，成功 round 只留 L4 verify / 失败 round 全保留
  1. snip_compact    - 旧 tool_result 超过 threshold 轮后替换为占位符
  2. micro_compact   - 尾部超过 keep_tail 条时，strip 中间条目的结果内容
  3. context_collapse- 同一 task_id 内连续多轮相同 outcome 时折叠
  4. auto_compact    - token 接近 budget 时调用 llm_summarize_fn 摘要
  5. reactive_compact- compile_error 出现时保留错误但压缩之前成功的轮次

每层都是纯函数（除 auto_compact 需要 llm_summarize_fn 外），不修改外部状态，
输入 trajectory（List[Dict]），输出新的 trajectory（List[Dict]）。
"""

from __future__ import annotations

import re
import time
import logging
from typing import List, Dict, Optional, Callable, Any

logger = logging.getLogger(__name__)


# ==================== Token 估算（兜底实现）====================

_TOKEN_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)


def estimate_tokens(text: str) -> int:
    """
    粗略估算 token 数。

    规则：英文 / 数字按词计 1 token，标点按 1 token，CJK 字符按 1.6 token。
    没有 tiktoken 时也能用，避免依赖外部库。
    """
    if not text:
        return 0
    cjk = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    non_cjk = len(_TOKEN_RE.findall(text))
    return int(cjk * 1.6) + non_cjk


def trajectory_tokens(trajectory: List[Dict]) -> int:
    """估算整条 trajectory 的 token 数"""
    total = 0
    for step in trajectory:
        for k, v in step.items():
            try:
                total += estimate_tokens(str(v))
            except Exception:
                pass
    return total


# ==================== 上下文压缩器 ====================


class ContextCompressor:
    """
    5 层上下文压缩管线。

    用法：
        compressor = ContextCompressor()
        compressed = compressor.compress(
            trajectory=context.trajectory,
            llm_summarize_fn=my_llm_summary,  # 可选
            token_budget=32000,
        )
        context.trajectory = compressed
    """

    # 默认配置
    DEFAULT_SNIP_THRESHOLD = 5       # 旧 tool_result 超过 5 轮后压缩
    DEFAULT_KEEP_TAIL = 20           # microcompact 保留尾部 20 条
    DEFAULT_COLLAPSE_AFTER = 3       # 同一 outcome 连续 3 轮后折叠
    DEFAULT_TOKEN_BUDGET = 32000     # auto compact 触发阈值

    def __init__(
        self,
        snip_threshold: int = DEFAULT_SNIP_THRESHOLD,
        keep_tail: int = DEFAULT_KEEP_TAIL,
        collapse_after: int = DEFAULT_COLLAPSE_AFTER,
        token_budget: int = DEFAULT_TOKEN_BUDGET,
    ):
        self.snip_threshold = snip_threshold
        self.keep_tail = keep_tail
        self.collapse_after = collapse_after
        self.token_budget = token_budget

    # ==================== 第0层：cot_step_aware_compact ====================

    def cot_step_aware_compact(
        self,
        trajectory: List[Dict],
    ) -> List[Dict]:
        """
        第0层：CoT 4 步结构感知压缩（小模型专用）。

        触发条件：trajectory 中含 `stage_pool in (L1/L2/L3/L4)` 或 `cot_step` 字段的条目。
        策略：把同一 round 的 4 步 CoT 当作一个语义单元处理：
          - 失败 round：完整保留失败步骤 + 上一轮尾巴作对照
          - 成功 round：只留 L4 (verify) 步骤，其他 3 步 strip 成 marker

        核心思想：CoT 4 步不是连续对话，是结构化推理链，可丢一半步骤仍能推理。
        这层为 1.5B 小模型定制：信号稀疏时不会被淹没，关键失败不被误删。
        """
        if not trajectory:
            return trajectory

        # 识别哪些条目是 CoT 步骤
        cot_entries = [
            (i, s) for i, s in enumerate(trajectory)
            if s.get("stage_pool") in ("L1", "L2", "L3", "L4") or "cot_step" in s
        ]
        if not cot_entries:
            # 没有 CoT 结构可感知，跳过这层
            return trajectory

        # 按 round 分组
        from collections import defaultdict
        rounds: Dict[Any, List[int]] = defaultdict(list)
        for idx, step in cot_entries:
            round_id = step.get("round", step.get("task_id", -1))
            rounds[round_id].append(idx)

        round_ids_sorted = sorted(rounds.keys())
        result: List[Dict] = []
        # 非 CoT 条目先原样保留
        non_cot_indices = {i for i, _ in cot_entries}
        for i, step in enumerate(trajectory):
            if i not in non_cot_indices:
                result.append(step)

        # 处理每个 round
        cot_compressed_rounds: List[Any] = []
        for rid in round_ids_sorted:
            indices = rounds[rid]
            round_steps = [trajectory[i] for i in indices]

            # 找失败步骤
            failed_step = None
            for step in round_steps:
                if step.get("outcome") in ("failed", "compile_error", "critical_bug"):
                    failed_step = step
                    break

            if failed_step:
                # 失败 round: 保留失败步骤
                result.append(failed_step)
                # 紧邻的上一轮也保留作为对照
                rid_idx = round_ids_sorted.index(rid)
                if rid_idx > 0:
                    prev_rid = round_ids_sorted[rid_idx - 1]
                    prev_indices = rounds[prev_rid]
                    # 上一轮的最后一个步骤
                    result.append(trajectory[prev_indices[-1]])
            else:
                # 成功 round: 只留 L4 (verify) 步骤，其他 3 步 strip 成 marker
                verify_step = next(
                    (s for s in round_steps if s.get("stage_pool") == "L4"),
                    round_steps[-1] if round_steps else None,
                )
                if verify_step:
                    compressed_entry = {
                        k: v for k, v in verify_step.items()
                        if k in ("agent", "action", "round", "timestamp", "stage_pool", "outcome")
                    }
                    compressed_entry["cot_compressed"] = True
                    compressed_entry["compressed_steps"] = [
                        s.get("stage_pool", f"step_{i}") for i, s in enumerate(round_steps)
                        if s is not verify_step
                    ]
                    compressed_entry["compressed_by"] = "cot_step_aware_compact"
                    result.append(compressed_entry)
                    cot_compressed_rounds.append(rid)

        logger.debug(
            f"[cot_step_aware_compact] {len(trajectory)} -> {len(result)} "
            f"(cot_rounds={len(rounds)}, compressed={len(cot_compressed_rounds)})"
        )
        return result

    # ==================== 第1层：snip_compact ====================

    def snip_compact(
        self,
        trajectory: List[Dict],
        threshold: Optional[int] = None,
    ) -> List[Dict]:
        """
        第1层：snip compact。

        超过 threshold 轮的旧 tool_result 用占位符替代：
            {"type": "snipped", "compressed_rounds": N, "agent": "..."}

        保留的字段：agent / action / round / timestamp / 标记 snipped=True。
        """
        thr = threshold if threshold is not None else self.snip_threshold
        if not trajectory or thr <= 0:
            return trajectory

        # 找到超过 thr 轮前的所有"已完成"条目
        if len(trajectory) <= thr:
            return trajectory

        # 前 N - thr 条进行 snip
        cut_idx = len(trajectory) - thr
        head = trajectory[:cut_idx]
        tail = trajectory[cut_idx:]

        compressed: List[Dict] = []
        # 按 agent 分组 snip
        by_agent: Dict[str, List[Dict]] = {}
        for step in head:
            agent = step.get("agent", "unknown")
            by_agent.setdefault(agent, []).append(step)

        for agent, steps in by_agent.items():
            if len(steps) <= 1:
                # 单条不需要 snip
                compressed.extend(steps)
            else:
                compressed.append({
                    "type": "snipped",
                    "agent": agent,
                    "compressed_rounds": len(steps),
                    "first_round": steps[0].get("round"),
                    "last_round": steps[-1].get("round"),
                    "summary": self._summarize_steps(steps),
                    "timestamp": steps[-1].get("timestamp", time.time()),
                    "compressed_by": "snip_compact",
                })

        # head 中若还混杂 orchestrator / human 等单独条目，追加
        snipped_agents = set(by_agent.keys())
        for step in head:
            if step.get("agent") not in snipped_agents:
                compressed.append(step)

        # 保留 tail 不动（最关键的最新状态）
        compressed.extend(tail)
        logger.debug(
            f"[snip_compact] {len(trajectory)} -> {len(compressed)} (threshold={thr})"
        )
        return compressed

    # ==================== 第2层：micro_compact ====================

    def micro_compact(
        self,
        trajectory: List[Dict],
        keep_tail: Optional[int] = None,
    ) -> List[Dict]:
        """
        第2层：microcompact。

        尾部超过 keep_tail 条时，strip 中间条目的 tool_result 内容（保留 action / agent / round）。
        中间条目被压缩为：
            {"agent": "...", "action": "...", "compressed": true, "round": N}
        """
        kt = keep_tail if keep_tail is not None else self.keep_tail
        if not trajectory or kt <= 0:
            return trajectory
        if len(trajectory) <= kt:
            return trajectory

        # 保留头 1 条 + 尾 kt 条
        head = trajectory[:1]
        middle = trajectory[1:-kt] if len(trajectory) > kt + 1 else []
        tail = trajectory[-kt:]

        compressed: List[Dict] = []
        if middle:
            for step in middle:
                # 跳过已经被 snip 的条目（type == snipped）
                if step.get("type") == "snipped":
                    compressed.append(step)
                    continue
                # 保留核心元数据，丢掉 result / raw 等重内容
                compressed.append({
                    "agent": step.get("agent", "unknown"),
                    "action": step.get("action", ""),
                    "round": step.get("round"),
                    "timestamp": step.get("timestamp"),
                    "compressed": True,
                    "compressed_by": "micro_compact",
                })

        # 在 head 和 compressed 之间插入一条 sentinel
        if compressed:
            compressed.insert(0, {
                "type": "microcompacted",
                "compressed_rounds": len(middle),
                "timestamp": time.time(),
                "compressed_by": "micro_compact",
            })

        result = head + compressed + tail
        logger.debug(
            f"[micro_compact] {len(trajectory)} -> {len(result)} (keep_tail={kt})"
        )
        return result

    # ==================== 第3层：context_collapse ====================

    def context_collapse(
        self,
        trajectory: List[Dict],
        collapse_after: Optional[int] = None,
    ) -> List[Dict]:
        """
        第3层：context collapse。

        同一 task_id 内连续 collapse_after 轮 outcome 相同 → 折叠成一个聚合条目。
        折叠策略：保留第一轮和最后一轮，丢掉中间重复的轮次。
        """
        ca = collapse_after if collapse_after is not None else self.collapse_after
        if not trajectory or ca <= 1:
            return trajectory

        result: List[Dict] = []
        i = 0
        n = len(trajectory)
        while i < n:
            step = trajectory[i]
            # 跳过已被压缩过的条目
            if step.get("type") in ("snipped", "microcompacted", "collapsed"):
                result.append(step)
                i += 1
                continue

            # 收集连续相同 outcome / agent 的条目
            outcome = step.get("outcome") or step.get("action")
            agent = step.get("agent")
            j = i + 1
            while j < n:
                nxt = trajectory[j]
                if nxt.get("type") in ("snipped", "microcompacted", "collapsed"):
                    break
                if nxt.get("agent") != agent:
                    break
                nxt_outcome = nxt.get("outcome") or nxt.get("action")
                if nxt_outcome != outcome:
                    break
                j += 1

            run_len = j - i
            if run_len >= ca:
                # 折叠：保留头尾，中间丢掉
                result.append({
                    "type": "collapsed",
                    "agent": agent,
                    "outcome": outcome,
                    "compressed_rounds": run_len,
                    "first_round": step.get("round"),
                    "last_round": trajectory[j - 1].get("round"),
                    "summary": self._summarize_steps(trajectory[i:j]),
                    "timestamp": trajectory[j - 1].get("timestamp", time.time()),
                    "compressed_by": "context_collapse",
                })
                i = j
            else:
                result.append(step)
                i += 1

        logger.debug(
            f"[context_collapse] {len(trajectory)} -> {len(result)} "
            f"(collapse_after={ca})"
        )
        return result

    # ==================== 第4层：auto_compact ====================

    def auto_compact(
        self,
        trajectory: List[Dict],
        llm_summarize_fn: Optional[Callable[[List[Dict]], str]] = None,
        token_budget: Optional[int] = None,
    ) -> List[Dict]:
        """
        第4层：auto compact。

        当 trajectory 的 token 估算接近 token_budget 时：
          - 若提供了 llm_summarize_fn：用 LLM 总结中间条目
          - 否则：降级为更激进的 snip（保留头 1 条 + 尾 5 条）
        """
        budget = token_budget if token_budget is not None else self.token_budget
        if not trajectory:
            return trajectory

        current_tokens = trajectory_tokens(trajectory)
        if current_tokens <= budget:
            return trajectory

        logger.info(
            f"[auto_compact] trajectory tokens={current_tokens} > budget={budget}, "
            f"triggering compact"
        )

        # 保留头 1 条 + 尾 10 条最关键条目
        head_keep = 1
        tail_keep = 10

        if len(trajectory) <= head_keep + tail_keep:
            return trajectory

        head = trajectory[:head_keep]
        middle = trajectory[head_keep:-tail_keep]
        tail = trajectory[-tail_keep:]

        # 尝试 LLM 摘要
        summary_text = ""
        if llm_summarize_fn is not None:
            try:
                summary_text = llm_summarize_fn(middle) or ""
            except Exception as e:
                logger.warning(f"[auto_compact] llm_summarize_fn failed: {e}")
                summary_text = ""

        summary_entry: Dict[str, Any] = {
            "type": "auto_compacted",
            "compressed_rounds": len(middle),
            "compressed_by": "auto_compact",
            "timestamp": time.time(),
        }
        if summary_text:
            summary_entry["llm_summary"] = summary_text[:2000]
        else:
            summary_entry["summary"] = self._summarize_steps(middle)[:1000]

        result = head + [summary_entry] + tail
        new_tokens = trajectory_tokens(result)
        logger.info(
            f"[auto_compact] {current_tokens} tokens -> {new_tokens} tokens "
            f"(budget={budget})"
        )
        return result

    # ==================== 第5层：reactive_compact ====================

    def reactive_compact(
        self,
        trajectory: List[Dict],
        error_key: str = "compile_error",
    ) -> List[Dict]:
        """
        第5层：reactive compact。

        触发条件：trajectory 中出现 `error_key`（默认 compile_error）相关的失败轮次。
        策略：保留最新一轮错误 + 上一轮成功（或最早一轮），丢掉中间所有成功轮次的详情。
        这样模型能聚焦"我刚刚错在哪"，而不是被一堆成功轮次淹没。
        """
        if not trajectory:
            return trajectory

        # 找最新一条 error_key 非空的条目
        error_idx = -1
        for idx in range(len(trajectory) - 1, -1, -1):
            step = trajectory[idx]
            if step.get(error_key) or step.get("outcome") in (
                "failed", "critical_bug", "compile_error"
            ):
                error_idx = idx
                break

        if error_idx < 0:
            # 没有错误，跳过 reactive compact
            return trajectory

        # 在错误之前的"成功轮次"进行压缩
        head_success = trajectory[:error_idx]
        error_step = trajectory[error_idx]
        tail_after_error = trajectory[error_idx + 1:]

        compressed_head: List[Dict] = []
        if head_success:
            # 只保留最早的一条 + 错误前紧邻的一条作为对照
            if len(head_success) >= 2:
                compressed_head.append({
                    "type": "reactive_compressed",
                    "agent": head_success[0].get("agent", "unknown"),
                    "compressed_rounds": len(head_success) - 1,
                    "kept_first_round": head_success[0].get("round"),
                    "kept_last_round": head_success[-1].get("round"),
                    "summary": self._summarize_steps(head_success[:-1]),
                    "timestamp": head_success[-2].get("timestamp", time.time()),
                    "compressed_by": "reactive_compact",
                })
                compressed_head.append(head_success[-1])
            else:
                compressed_head.append(head_success[0])

        result = compressed_head + [error_step] + tail_after_error
        logger.debug(
            f"[reactive_compact] error_idx={error_idx}, "
            f"{len(trajectory)} -> {len(result)}"
        )
        return result

    # ==================== 综合 compress ====================

    def compress(
        self,
        trajectory: List[Dict],
        llm_summarize_fn: Optional[Callable[[List[Dict]], str]] = None,
        token_budget: Optional[int] = None,
    ) -> List[Dict]:
        """
        综合压缩：按顺序执行 6 层。

        顺序：
          0. cot_step_aware_compact - CoT 4 步结构感知压缩（小模型专用）
          1. snip_compact           - 把旧轮次缩成占位符
          2. micro_compact          - 进一步压扁中间条目
          3. context_collapse       - 折叠连续相同 outcome
          4. auto_compact           - token 超限时 LLM 摘要
          5. reactive_compact       - compile_error 时聚焦错误
        """
        if not trajectory:
            return trajectory

        budget = token_budget if token_budget is not None else self.token_budget

        result = trajectory
        result = self.cot_step_aware_compact(result)
        result = self.snip_compact(result)
        result = self.micro_compact(result)
        result = self.context_collapse(result)
        # auto_compact 仅在 token 超限时触发
        if llm_summarize_fn is not None and trajectory_tokens(result) > budget:
            result = self.auto_compact(result, llm_summarize_fn, budget)
        result = self.reactive_compact(result)

        logger.info(
            f"[ContextCompressor.compress] {len(trajectory)} -> {len(result)} steps"
        )
        return result

    # ==================== 辅助方法 ====================

    @staticmethod
    def _summarize_steps(steps: List[Dict]) -> str:
        """为压缩条目生成一段简短摘要"""
        if not steps:
            return ""
        actions = [s.get("action", "") for s in steps if s.get("action")]
        agents = list({s.get("agent", "unknown") for s in steps})
        rounds = [s.get("round") for s in steps if s.get("round") is not None]
        summary_parts = [
            f"agents={','.join(agents)}",
            f"actions={','.join(a for a in actions if a)[:80]}",
        ]
        if rounds:
            summary_parts.append(f"rounds=[{min(rounds)}..{max(rounds)}]")
        return "; ".join(summary_parts)


__all__ = [
    "ContextCompressor",
    "estimate_tokens",
    "trajectory_tokens",
]