#!/usr/bin/env python3
"""
Memory Agent: 三层记忆 + RAG 的统一调度层
========================================
职责：
  - 管理 L1/L2/L3 记忆读写
  - 调度 DualPoolMemory（E-pool / X-pool）
  - 与 RAG pipeline 协作提供上下文检索
  - 维护记忆质量（写入门槛、定期清理）

对外接口（通过 SharedContext）：
  - 输入: buggy_code, bug_description, bug_type
  - 输出: retrieved_memories (L1/L2/L3 + RAG), write_piece (待写入)
"""

from __future__ import annotations

import json
import logging
import time
import hashlib
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Any, Callable

from base_agent import BaseAgent, AgentProfile, AgentCapability, SharedContext, AgentMessage, MessageType
from dual_pool_memory import DualPoolMemory, MemoryPiece
from rag.enterprise_rag_pipeline import CodeRepairRAGPipeline
from memory.context_compressor import ContextCompressor

logger = logging.getLogger(__name__)


# ==================== L1/L2/L3 记忆操作 ====================

@dataclass
class MemoryQuery:
    """记忆检索请求"""
    query_text: str
    bug_type: str = ""
    bug_signature: str = ""
    keywords: List[str] = field(default_factory=list)
    stage: str = "L1"    # L1/L2/L3/L4 对应 CoT 4 步
    top_k: int = 3


@dataclass
class MemoryResult:
    """记忆检索结果"""
    l1_memories: List[Dict] = field(default_factory=list)   # 当前会话上下文
    l2_memories: List[Dict] = field(default_factory=list)   # 失败教训
    l3_memories: List[Dict] = field(default_factory=list)   # 成功 SOP
    e_pool_memories: List[Dict] = field(default_factory=list)  # 成功轨迹
    x_pool_memories: List[Dict] = field(default_factory=list)  # 候选策略
    rag_results: List[Dict] = field(default_factory=list)    # RAG 案例
    retrieval_time_ms: float = 0.0


# ==================== Memory Agent ====================

class MemoryAgent(BaseAgent):
    """
    记忆管理 Agent（去中心化记忆系统的调度中枢）

    职责拆分：
      1. L1 上下文压缩：当前任务上下文，token 级别压缩
      2. L2 失败教训：失败经验结构化，按 bug 类型组织
      3. L3 技能 SOP：成功修复标准操作流程，按 bug 类型组织
      4. E-pool / X-pool：DECENTMEM 双池（成功轨迹 / 候选策略）
      5. RAG 混合检索：BM25 + FAISS + Cross-Encoder 重排

    与现有代码的关系：
      - 复用 dual_pool_memory.DualPoolMemory
      - 复用 enterprise_rag_pipeline.CodeRepairRAGPipeline
    """

    def __init__(
        self,
        agent_id: str = "memory_agent",
        embedding_model=None,
        rag_pipeline: Optional[CodeRepairRAGPipeline] = None,
        dual_pool: Optional[DualPoolMemory] = None,
    ):
        profile = AgentProfile(
            name=agent_id,
            capabilities={AgentCapability.MEMORY_READ, AgentCapability.MEMORY_WRITE},
            description="三层记忆 + RAG + 双池记忆的统一调度层",
            timeout_seconds=10.0,
        )
        super().__init__(agent_id, profile)

        self.embedding_model = embedding_model

        # 双池记忆
        self.dual_pool = dual_pool or DualPoolMemory(
            agent_id=agent_id,
            embedding_model=embedding_model,
        )

        # RAG pipeline（可选，不强制依赖）
        self.rag_pipeline = rag_pipeline
        if rag_pipeline is None:
            try:
                self.rag_pipeline = CodeRepairRAGPipeline()
            except Exception:
                self.rag_pipeline = None

        # 三层记忆（会话级，不持久化）
        self.l1_context: List[Dict] = []  # 当前会话的上下文碎片
        self.l2_failures: List[Dict] = []  # 失败教训
        self.l3_skills: List[Dict] = []    # 成功 SOP

        # 写入质量门槛
        self.write_quality_threshold = 0.5

        # 5 层上下文压缩管线（参考 Claude Code 设计）
        self.compressor = ContextCompressor()

        # RAG 注入位置优化：保存上一轮反馈 RAG 结果，供下一轮 prompt 拼接
        self._last_feedback_rag: List[Dict] = []

    # ==================== 核心：检索 ====================

    def run(self, context: SharedContext) -> Dict[str, Any]:
        """检索相关记忆，供 Solver/Reviewer 使用"""
        t0 = time.time()

        # 构造检索请求
        query = MemoryQuery(
            query_text=f"{context.bug_description} {context.buggy_code[:200]}",
            bug_type=self._infer_bug_type(context),
            bug_signature=self._extract_signature(context.buggy_code),
            keywords=self._extract_keywords(context.buggy_code),
            stage="L1",
            top_k=3,
        )

        result = MemoryResult()

        # L1: 当前会话上下文（已经在内存中）
        result.l1_memories = self._retrieve_l1(query)

        # L2: 失败教训（从 DualPool X-pool + 本地 L2）
        result.l2_memories = self._retrieve_l2(query)
        result.x_pool_memories = self._retrieve_x_pool(query)

        # L3: 成功 SOP（从 DualPool E-pool + 本地 L3）
        result.l3_memories = self._retrieve_l3(query)
        result.e_pool_memories = self._retrieve_e_pool(query)

        # RAG: 混合检索（596 条知识库）
        result.rag_results = self._retrieve_rag(query)

        result.retrieval_time_ms = (time.time() - t0) * 1000

        # ---- Globex-inspired Cache Breakpoint：按 token 数触发压缩（非按步数）----
        # 触发阈值：token 超过 budget 的 47% 时压缩（约 15000 tokens）
        compressed_trajectory = None
        try:
            trajectory = getattr(context, "trajectory", None) or []
            current_tokens = trajectory_tokens(trajectory)
            token_budget = self.compressor.token_budget
            compress_threshold = int(token_budget * 0.47)

            if current_tokens > compress_threshold:
                compressed_trajectory = self.compressor.compress(
                    trajectory=trajectory,
                    llm_summarize_fn=None,
                    token_budget=token_budget,
                )
                # 写回 context，让下游能看到压缩后的轨迹
                context.trajectory = compressed_trajectory
                logger.debug(
                    f"[MemoryAgent] Cache breakpoint: "
                    f"{len(trajectory)} steps ({current_tokens} tokens) -> "
                    f"{len(compressed_trajectory)} steps"
                )
        except Exception as e:
            logger.debug(f"[MemoryAgent] trajectory compress skipped: {e}")

        # 写入 SharedContext
        context.memory_output = {
            "retrieval_result": self._to_dict(result),
            "query": {
                "bug_type": query.bug_type,
                "keywords": query.keywords,
            },
            # 如果有上一轮 feedback RAG，附加到 memory_output
            "feedback_rag": list(self._last_feedback_rag),
        }
        if compressed_trajectory is not None:
            context.memory_output["compressed_trajectory"] = compressed_trajectory

        # 更新 L1 上下文
        self._update_l1_context(context)

        return {
            "status": "ok",
            "retrieval_result": result,
            "retrieval_time_ms": result.retrieval_time_ms,
        }

    # ==================== L1 上下文 ====================

    def _retrieve_l1(self, query: MemoryQuery) -> List[Dict]:
        """L1: 当前会话的上下文记忆"""
        if not self.l1_context:
            return []

        # 基于关键词过滤 + 相似度排序
        scored = []
        for piece in self.l1_context:
            score = 0.0
            for kw in query.keywords:
                if kw.lower() in piece.get("content", "").lower():
                    score += 1
            if score > 0 or not query.keywords:
                scored.append((piece, score / max(len(query.keywords), 1)))

        scored.sort(key=lambda x: x[1], reverse=True)
        return [p for p, _ in scored[:query.top_k]]

    def _update_l1_context(self, context: SharedContext):
        """每次任务结束后，将成功/失败经验追加到 L1"""
        if context.status == "done" and context.reviewer_output:
            outcome = context.reviewer_output.get("outcome", "unknown")
            self.l1_context.append({
                "task_id": context.task_id,
                "bug_type": self._infer_bug_type(context),
                "content": context.buggy_code[:300],
                "outcome": outcome,
                "timestamp": time.time(),
            })
            # 限制 L1 大小，防止无限增长
            if len(self.l1_context) > 50:
                self.l1_context = self.l1_context[-30:]

    # ==================== L2 失败教训 ====================

    def _retrieve_l2(self, query: MemoryQuery) -> List[Dict]:
        """L2: 从本地失败教训 + X-pool 中检索"""
        results = []

        # 本地 L2 失败教训
        for piece in self.l2_failures:
            if query.bug_type in piece.get("bug_type", ""):
                results.append(piece)

        return results[:query.top_k]

    def record_failure(self, context: SharedContext, failure_reason: str):
        """记录一次失败经验到 L2"""
        piece = {
            "task_id": context.task_id,
            "bug_type": self._infer_bug_type(context),
            "buggy_code": context.buggy_code[:200],
            "failure_reason": failure_reason,
            "round": context.current_round,
            "timestamp": time.time(),
        }
        self.l2_failures.append(piece)
        # 限制大小
        if len(self.l2_failures) > 100:
            self.l2_failures = self.l2_failures[-50:]

    # ==================== L3 成功 SOP ====================

    def _retrieve_l3(self, query: MemoryQuery) -> List[Dict]:
        """L3: 从本地技能 SOP + E-pool 中检索"""
        results = []

        for piece in self.l3_skills:
            if query.bug_type in piece.get("bug_type", ""):
                results.append(piece)

        return results[:query.top_k]

    def extract_skill(self, context: SharedContext) -> Optional[Dict]:
        """从成功案例中提取 SOP 到 L3"""
        if context.reviewer_output and context.reviewer_output.get("outcome") == "success":
            solver_out = context.solver_output or {}
            return {
                "task_id": context.task_id,
                "bug_type": self._infer_bug_type(context),
                "sop_steps": solver_out.get("cot_steps", []),
                "fixed_code_snippet": solver_out.get("fixed_code", "")[:200],
                "quality_score": context.reviewer_output.get("quality_score", 0.0),
                "timestamp": time.time(),
            }
        return None

    # ==================== 双池记忆 ====================

    def _retrieve_e_pool(self, query: MemoryQuery) -> List[Dict]:
        """从 E-pool 检索成功轨迹"""
        pieces = self.dual_pool.retrieve(
            task={
                "task_type": query.bug_type,
                "bug_signature": query.bug_signature,
            },
            stage=query.stage,
            top_k=query.top_k,
            pool_type="E",
        )
        return [self._piece_to_dict(p) for p in pieces]

    def _retrieve_x_pool(self, query: MemoryQuery) -> List[Dict]:
        """从 X-pool 检索候选策略"""
        pieces = self.dual_pool.retrieve(
            task={
                "task_type": query.bug_type,
                "bug_signature": query.bug_signature,
            },
            stage=query.stage,
            top_k=query.top_k,
            pool_type="X",
        )
        return [self._piece_to_dict(p) for p in pieces]

    def write_to_pool(self, context: SharedContext, quality_score: float):
        """
        任务结束后，将轨迹写入双池。

        - 成功 → E-pool
        - 失败但有参考价值 → X-pool
        - 高质量 X-pool → 合并到 E-pool
        """
        if quality_score >= self.write_quality_threshold:
            # 写入 E-pool
            piece = self._build_memory_piece(context, quality_score)
            self.dual_pool.add_to_e_pool(piece)
        elif quality_score >= 0.3:
            # 写入 X-pool（候选策略）
            piece = self._build_memory_piece(context, quality_score)
            self.dual_pool.add_to_x_pool(piece)

    def consolidate_pools(self) -> int:
        """将 X-pool 中高质量碎片合并到 E-pool"""
        return self.dual_pool.consolidate_x_to_e()

    # ==================== A2A 处理（去中心化第一步） ====================

    def handle_message(self, message: AgentMessage) -> Optional[AgentMessage]:
        """
        Memory Agent 的 A2A 入口。

        现在支持两类消息：
          - request == "write_x_pool_lesson"（来自 Reviewer）
              把"被 reviewer 拒掉的回合"作为教训立刻写入 X-pool，
              不再等 Orchestrator 的 _phase_memory_write 阶段。
          - msg_type == REQUEST 且 content 里有 "hint"（来自 Reviewer 回复 Solver 的追问）
              把 hint 记录到 L2 failures 里，下轮 retrieve 时可被命中。
        """
        content = message.content or {}
        request = content.get("request", "")

        try:
            if request == "write_x_pool_lesson":
                self._handle_a2a_write_lesson(content)
                return AgentMessage(
                    msg_type=MessageType.RESPONSE,
                    sender=self.name,
                    recipient=message.sender,
                    content={"ack": True, "written": "x_pool"},
                    in_reply_to=message.msg_id,
                    related_task_id=message.related_task_id,
                    status="ok",
                )

            if "hint" in content:
                # Reviewer 给 Solver 的细粒度 hint，顺手落一份到 L2 failures
                self.l2_failures.append({
                    "task_id": content.get("task_id", message.related_task_id),
                    "round": content.get("round"),
                    "hint": content.get("hint", ""),
                    "source": "a2a_reviewer_hint",
                    "timestamp": time.time(),
                })
                # 也保留 pending 给 pop_messages()（兼容老调用方）
                self._pending_messages.append(message)
                return AgentMessage(
                    msg_type=MessageType.RESPONSE,
                    sender=self.name,
                    recipient=message.sender,
                    content={"ack": True, "stored": "l2"},
                    in_reply_to=message.msg_id,
                    related_task_id=message.related_task_id,
                    status="ok",
                )

            # 其它消息走基类默认行为（仅缓存到 _pending_messages）
            return super().handle_message(message)
        except Exception as e:
            logger.warning(f"[MemoryAgent] a2a handle failed: {e}")
            return AgentMessage(
                msg_type=MessageType.RESPONSE,
                sender=self.name,
                recipient=message.sender,
                content={"ack": False, "error": str(e)},
                in_reply_to=message.msg_id,
                related_task_id=message.related_task_id,
                status="error",
            )

    def _handle_a2a_write_lesson(self, content: Dict[str, Any]) -> None:
        """
        把"被 Reviewer 拒掉的回合"作为一条 X-pool 教训写入。
        """
        try:
            # MemoryPiece 没有 trajectory / error_pattern / timestamp 字段，
            # 修正为正确字段：round 信息存在 cot_steps，timestamp 用 last_used。
            piece = MemoryPiece(
                piece_id=hashlib.md5(
                    (content.get("task_id", "unknown") + "_a2a").encode()
                ).hexdigest()[:12],
                task_type="a2a_reviewer_reject",
                bug_signature=str(content.get("errors", []))[:200],
                full_buggy_code="",
                cot_steps=[{"round": content.get("round"), "source": "a2a"}],
                final_fix="",
                fix_status="failed",
                judge_scores={},
                execution_pass_rate=0.0,
                source="a2a_reviewer_reject",
                agent_pool="X-pool",
                stage_pool="L1",
                last_used=time.time(),
            )
            self.dual_pool.add_to_x_pool(piece)
            logger.debug(
                f"[MemoryAgent] A2A lesson written to X-pool "
                f"task={piece.task_id} round={content.get('round')}"
            )
        except Exception as e:
            logger.debug(f"[MemoryAgent] write lesson failed: {e}")

    # ==================== RAG ====================

    def _retrieve_rag(self, query: MemoryQuery) -> List[Dict]:
        """从 RAG 知识库检索相似案例"""
        if not self.rag_pipeline:
            return []

        try:
            rag_results = self.rag_pipeline.search(
                query=query.query_text,
                top_k=query.top_k,
                use_rerank=True,
            )
            return [
                {
                    "content": r.chunk.content[:300],
                    "score": r.score,
                    "relevance": r.relevance,
                    "source": r.source,
                }
                for r in rag_results
            ]
        except Exception:
            return []

    # ==================== Prompt 注入（首尾记忆 + RAG 位置优化）====================

    def _build_prompt_v2(
        self,
        buggy_code: str,
        bug_description: str,
        memory_output: Optional[Dict] = None,
    ) -> str:
        """
        优化后的 prompt 拼接顺序（首尾记忆核心）：
          [bug_desc + buggy_code] → [L2 lessons] → [L3 SOPs] → [E-pool] →
          [目标: buggy_code 末尾追加 RAG 结果] → [系统指令]

        关键：RAG 放在 buggy_code 之后、用户指令之前（首尾位置 → 强注意力区）。
        """
        retrieval = (memory_output or {}).get("retrieval_result", {})

        # ---- Part 1: 任务主体（最前面）----
        prompt_parts: List[str] = [
            f"Bug: {bug_description}",
            "",
            "Buggy Code:",
            "```python",
            buggy_code,
            "```",
        ]

        # ---- Part 2: L2 lessons ----
        l2 = retrieval.get("l2_memories", []) or []
        if l2:
            prompt_parts.append("")
            prompt_parts.append("--- LESSONS FROM PAST SIMILAR BUGS ---")
            for i, m in enumerate(l2[:2], 1):
                prompt_parts.append(
                    f"\nLesson {i}:\n"
                    f"- Bug type: {m.get('bug_type', 'unknown')}\n"
                    f"- What failed: {m.get('failure_reason', '')[:100]}"
                )
            prompt_parts.append("\nApply these lessons to avoid repeating the same mistakes.")

        # ---- Part 3: L3 SOPs ----
        l3 = retrieval.get("l3_memories", []) or []
        if l3:
            prompt_parts.append("")
            prompt_parts.append("--- RELEVANT FIX SOPs FROM PAST SUCCESSES ---")
            for i, m in enumerate(l3[:2], 1):
                prompt_parts.append(
                    f"\nSkill {i}:\n"
                    f"- Bug type: {m.get('bug_type', 'unknown')}\n"
                    f"- Fix snippet: {m.get('fixed_code_snippet', m.get('final_fix', ''))[:150]}"
                )
            prompt_parts.append("\nFollow these SOPs where applicable.")

        # ---- Part 4: E-pool 成功轨迹 ----
        e_pool = retrieval.get("e_pool_memories", []) or []
        if e_pool:
            prompt_parts.append("")
            prompt_parts.append("--- SIMILAR SUCCESSFUL FIXES ---")
            for i, m in enumerate(e_pool[:2], 1):
                prompt_parts.append(
                    f"\nExample {i} ({m.get('task_type', '')}):\n"
                    f"- Bug signature: {m.get('bug_signature', '')[:100]}\n"
                    f"- Fix: {m.get('final_fix', '')[:150]}"
                )

        # ---- Part 5: 目标位置 — buggy_code 末尾追加 RAG 结果（首尾记忆）----
        rag_results = retrieval.get("rag_results", []) or []
        feedback_rag = (memory_output or {}).get("feedback_rag", []) or []
        combined_rag = list(rag_results) + list(feedback_rag)

        if combined_rag:
            prompt_parts.append("")
            prompt_parts.append("--- TARGET: RAG NEAR BUGGY CODE ---")
            prompt_parts.append(
                "（下列知识库片段直接对应上述 buggy code，请优先参考）"
            )
            for i, r in enumerate(combined_rag[:3], 1):
                source_tag = r.get("source", "knowledge_base")
                score = r.get("score", 0.0)
                prompt_parts.append(
                    f"\nRAG {i} (source={source_tag}, score={score:.2f}):\n"
                    f"- {r.get('content', '')[:300]}"
                )
            # 把 RAG 段紧贴在 buggy_code 区块末尾（首尾记忆强化）
            prompt_parts.append("")
            prompt_parts.append("```python")
            prompt_parts.append(buggy_code)
            prompt_parts.append("```")

        # ---- Part 6: 系统指令（最后）----
        prompt_parts.append("")
        prompt_parts.append("Fix the bug. Follow the required format.")

        return "\n".join(prompt_parts)

    # ==================== Feedback RAG（失败后精准重检索）====================

    def trigger_feedback_rag(
        self,
        error_message: str = "",
        compile_error: str = "",
        top_k: int = 3,
    ) -> List[Dict]:
        """
        当 Reviewer 失败后，用更精准的失败信息作为 query 重新检索 RAG。
        把检索结果缓存到 self._last_feedback_rag，下一轮 prompt 会自动注入到 RAG 段。

        Args:
            error_message:  Reviewer 的整体错误信息
            compile_error:  编译错误的细节
            top_k:          返回多少条

        Returns:
            检索结果列表（dict），同时写入 self._last_feedback_rag
        """
        if not self.rag_pipeline:
            return []

        # 拼装更精准的 query：错误信息 + 编译错误
        query_parts: List[str] = []
        if error_message:
            query_parts.append(f"Error: {error_message}")
        if compile_error:
            query_parts.append(f"CompileError: {compile_error}")
        feedback_query = " ".join(query_parts) or "compile error in code repair"

        try:
            rag_results = self.rag_pipeline.search(
                query=feedback_query,
                top_k=top_k,
                use_rerank=True,
            )
            results = [
                {
                    "content": r.chunk.content[:300],
                    "score": r.score,
                    "relevance": r.relevance,
                    "source": f"{r.source}|feedback_rag",
                    "feedback_query": feedback_query,
                }
                for r in rag_results
            ]
        except Exception as e:
            logger.debug(f"[MemoryAgent] trigger_feedback_rag search failed: {e}")
            results = []

        self._last_feedback_rag = results
        logger.info(
            f"[MemoryAgent] trigger_feedback_rag: query_len={len(feedback_query)}, "
            f"hits={len(results)}"
        )
        return results

    def clear_feedback_rag(self) -> None:
        """清空 feedback RAG 缓存（任务成功 / 切换任务时调用）"""
        self._last_feedback_rag = []

    # ==================== 辅助方法 ====================

    def _infer_bug_type(self, context: SharedContext) -> str:
        """从代码和描述中推断 bug 类型"""
        code = context.buggy_code
        desc = context.bug_description

        combined = f"{desc} {code}".lower()

        bug_type_map = {
            "off-by-one": ["off-by-one", "off by one", "boundary", "range", "len()"],
            "null-pointer": ["null", "None", "NoneType", "attribute error"],
            "infinite-loop": ["infinite", "loop", "死循环", "timeout", "hang"],
            "logic-error": ["logic", "逻辑", "wrong", "incorrect", "result"],
            "type-error": ["type error", "类型错误", "cannot concat"],
            "index-error": ["index error", "索引错误", "list index", "out of range"],
            "syntax-error": ["syntax", "语法", "expected", "invalid syntax"],
        }

        for bug_type, keywords in bug_type_map.items():
            if any(kw in combined for kw in keywords):
                return bug_type

        return "general_bug"

    def _extract_signature(self, code: str) -> str:
        """提取代码特征签名（用于快速匹配）"""
        lines = [l.strip() for l in code.split("\n") if l.strip() and not l.strip().startswith("#")]
        sig_parts = []
        for line in lines[:5]:
            sig_parts.append(line[:50])
        return " | ".join(sig_parts)

    def _extract_keywords(self, code: str) -> List[str]:
        """提取关键词"""
        import re
        funcs = re.findall(r'def\s+(\w+)', code)
        funcs += re.findall(r'(\w+)\s*\(', code)
        keywords = [f for f in funcs if len(f) > 2 and f not in
                    {"def", "for", "while", "if", "else", "return", "import"}]
        return list(set(keywords))[:10]

    def _piece_to_dict(self, piece: MemoryPiece) -> Dict:
        return {
            "piece_id": piece.piece_id,
            "task_type": piece.task_type,
            "bug_signature": piece.bug_signature,
            "cot_steps": piece.cot_steps,
            "final_fix": piece.final_fix,
            "fix_status": piece.fix_status,
            "judge_scores": piece.judge_scores,
            "execution_pass_rate": piece.execution_pass_rate,
            "quality_score": piece.quality_score(),
        }

    def _build_memory_piece(self, context: SharedContext, quality_score: float) -> MemoryPiece:
        """从 SharedContext 构建 MemoryPiece"""
        solver_out = context.solver_output or {}
        reviewer_out = context.reviewer_output or {}

        return MemoryPiece(
            piece_id=hashlib.md5(context.task_id.encode()).hexdigest()[:12],
            task_type=self._infer_bug_type(context),
            bug_signature=self._extract_signature(context.buggy_code),
            full_buggy_code=context.buggy_code,
            cot_steps=solver_out.get("cot_steps", []),
            final_fix=solver_out.get("fixed_code", ""),
            fix_status=reviewer_out.get("outcome", "unknown"),
            judge_scores=reviewer_out.get("judge_scores", {}),
            execution_pass_rate=reviewer_out.get("test_pass_rate", 0.0),
            source="memory_agent",
            agent_pool="E-pool",
            stage_pool="L1",
        )

    def _to_dict(self, result: MemoryResult) -> Dict:
        return {
            "l1_memories": result.l1_memories,
            "l2_memories": result.l2_memories,
            "l3_memories": result.l3_memories,
            "e_pool_memories": result.e_pool_memories,
            "x_pool_memories": result.x_pool_memories,
            "rag_results": result.rag_results,
            "retrieval_time_ms": result.retrieval_time_ms,
        }

    def pool_stats(self) -> Dict:
        """返回双池统计"""
        return self.dual_pool.pool_stats()
