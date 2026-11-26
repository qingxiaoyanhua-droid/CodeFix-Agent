#!/usr/bin/env python3
"""
BadcaseRegistry: badcase 全生命周期管理
==========================================

模块职责（白话版）：
  1. 失败样本自动登记（不需要人肉录）
  2. 严重程度分级 P0/P1/P2
  3. 人工复核 → 补入评测集
  4. 和 L2/L3 记忆打通：badcase 产生 reflection/skill，形成数据飞轮闭环

面试话术：
  "Badcase 不是丢在那里的日志，是飞轮的输入。
   我设计了 BadcaseRegistry：模型跑完自动把失败样本写进来，
   按根因自动打 P0/P1/P2 标签，P0 必须 48 小时内人工复核，
   确认是模型问题后补入固定评测集，触发回归测试。
   同时失败样本自动触发 L2 Reflection 生成，不丢任何教训。"
"""

from __future__ import annotations

import json
import os
import time
import hashlib
import logging
from enum import IntEnum, Enum
from dataclasses import dataclass, field, asdict
from typing import List, Dict, Optional, Any, Callable

logger = logging.getLogger(__name__)


def build_attempt_history(result: Any) -> str:
    """Serialize every repair iteration into reflection-friendly JSONL."""
    parts = []
    for record in getattr(result, "iterations", []) or []:
        execution = getattr(record, "execution_result", None)
        feedback = getattr(record, "large_model_feedback", None)
        cot_steps = [
            {
                "step_id": getattr(step, "step_id", None),
                "step_name": getattr(step, "step_name", ""),
                "content": getattr(step, "content", "")[:300],
            }
            for step in (getattr(record, "cot_steps", None) or [])
        ]
        attempt = {
            "iteration": getattr(record, "iteration", None),
            "cot_steps": cot_steps,
            "fixed_code": (getattr(record, "fixed_code", "") or "")[:1000],
            "execution": {
                "success": getattr(execution, "success", False),
                "error_type": getattr(execution, "error_type", ""),
                "error_message": (getattr(execution, "error_message", "") or "")[:500],
                "failed_test": getattr(execution, "failed_test", None),
                "passed_tests": getattr(execution, "passed_tests", 0),
                "total_tests": getattr(execution, "total_tests", 0),
            },
            "large_model_feedback": {
                "status": getattr(feedback, "status", ""),
                "error_type": getattr(feedback, "error_type", ""),
                "hint": (getattr(feedback, "hint", "") or "")[:300],
            } if feedback else None,
            "used_large_model": getattr(record, "used_large_model", False),
            "time_ms": getattr(record, "time_ms", 0.0),
        }
        parts.append(json.dumps(attempt, ensure_ascii=False))
    return "\n".join(parts) or "no detailed history"


# ==================== 严重程度 ====================

class Priority(IntEnum):
    """
    P0: 必须修，阻塞核心功能
    P1: 应该修，影响明显
    P2: 最好修，不影响主流程
    """
    P2 = 2
    P1 = 1
    P0 = 0

class FailureCategory(str, Enum):
    ROUTING_ERROR = "routing_error"
    RETRIEVAL_ERROR = "retrieval_error"
    GENERATION_ERROR = "generation_error"
    COMPILE_ERROR = "compile_error"
    LOCALIZATION_ERROR = "localization_error"
    CONTEXT_INSUFFICIENT = "context_insufficient"
    MODEL_CAPABILITY_GAP = "model_capability_gap"
    ENVIRONMENT_FAILURE = "environment_failure"
    TEST_FAILURE = "test_failure"
    DEPENDENCY_FAILURE = "dependency_failure"
    TOOL_ERROR = "tool_error"
    SECURITY_REJECTION = "security_rejection"
    BUDGET_EXHAUSTED = "budget_exhausted"
    UNCLASSIFIED = "unclassified"


# ==================== Badcase 数据结构 ====================

@dataclass
class Badcase:
    """
    一个失败样本的完整记录。

    字段说明（面试要能说出来）：
      - id: 唯一标识，等于 bug_hash 前 12 位
      - priority: 严重程度，P0/P1/P2
      - root_cause: 根因（可选，没分析完就先空着）
      - review_status: 当前状态（pending/confirmed/rejected/fixed）
      - confirmed_at: 人工复核时间
      - added_to_benchmark: 是否已补入评测集
    """
    id: str                    # hash(buggy_code)[:12]
    buggy_code: str
    bug_description: str
    model_output: str          # 模型给的答案
    error_type: str            # compile_error / wrong_answer / timeout / crash
    root_cause: str = ""
    priority: Priority = Priority.P2
    review_status: str = "pending"  # pending | confirmed | rejected | fixed
    confirmed_at: float = 0.0
    added_to_benchmark: bool = False
    benchmark_path: str = ""
    tags: List[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    reviewer: str = ""
    note: str = ""
    attempt_history: str = ""
    failure_category: str = "unclassified"
    triage_confidence: float = 0.0
    evidence: List[str] = field(default_factory=list)
    repo_id: str = ""
    source_version: str = ""
    model_version: str = ""
    prompt_version: str = ""
    rag_version: str = ""
    safety_checked: bool = False
    approved_for_memory: bool = False
    approved_for_training: bool = False
    benchmark_version: str = ""
    # A recurrence is counted only when a case that was previously fixed fails again.
    failure_count: int = 1
    recurrence_count: int = 0
    last_failed_at: float = 0.0
    fixed_at: float = 0.0

    def to_dict(self) -> Dict:
        d = asdict(self)
        d["priority"] = self.priority.name  # 保存为字符串
        return d

    @staticmethod
    def from_dict(d: Dict) -> "Badcase":
        raw_priority = d.get("priority", "P2")
        p = Priority[raw_priority] if isinstance(raw_priority, str) else Priority(raw_priority)
        return Badcase(
            id=d["id"],
            buggy_code=d["buggy_code"],
            bug_description=d["bug_description"],
            model_output=d["model_output"],
            error_type=d["error_type"],
            root_cause=d.get("root_cause", ""),
            priority=p,
            review_status=d.get("review_status", "pending"),
            confirmed_at=d.get("confirmed_at", 0.0),
            added_to_benchmark=d.get("added_to_benchmark", False),
            benchmark_path=d.get("benchmark_path", ""),
            tags=d.get("tags", []),
            created_at=d.get("created_at", 0.0),
            reviewer=d.get("reviewer", ""),
            note=d.get("note", ""),
            attempt_history=d.get("attempt_history", ""),
            failure_category=d.get("failure_category", "unclassified"),
            triage_confidence=float(d.get("triage_confidence", 0.0)),
            evidence=d.get("evidence", []), repo_id=d.get("repo_id", ""),
            source_version=d.get("source_version", ""), model_version=d.get("model_version", ""),
            prompt_version=d.get("prompt_version", ""), rag_version=d.get("rag_version", ""),
            safety_checked=bool(d.get("safety_checked", False)),
            approved_for_memory=bool(d.get("approved_for_memory", False)),
            approved_for_training=bool(d.get("approved_for_training", False)),
            benchmark_version=d.get("benchmark_version", ""),
            failure_count=max(1, int(d.get("failure_count", 1))),
            recurrence_count=max(0, int(d.get("recurrence_count", 0))),
            last_failed_at=float(d.get("last_failed_at", d.get("created_at", 0.0))),
            fixed_at=float(d.get("fixed_at", 0.0)),
        )


# ==================== Registry ====================

class BadcaseRegistry:
    """
    Badcase 全生命周期管理器。

    核心流程（面试要能边画边说）：
      [模型跑分]
         ↓ 失败
      [自动登记 BadcaseRegistry]
         ↓
      [PriorityTriage: 自动打 P0/P1/P2]
         ↓
      [人工复核 P0 优先]
         ↓ 确认是模型问题
      [补入固定评测集] ←────────┐
         ↓                    │
      [触发回归测试]           │
         ↓                    │
      [观测 pass@1 是否下降]───┘（飞轮）

    同时在登记时触发 L2 Reflection 生成，不丢任何教训。
    """

    def __init__(
        self,
        storage_path: str = "./runs/badcase_registry.json",
        auto_triage: bool = True,
    ):
        self.storage_path = storage_path
        self.auto_triage = auto_triage
        self._cases: List[Badcase] = []
        self._load()

    # ----- 持久化 -----

    def _load(self):
        import os
        os.makedirs(os.path.dirname(self.storage_path) or ".", exist_ok=True)
        if os.path.exists(self.storage_path):
            try:
                with open(self.storage_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self._cases = [Badcase.from_dict(d) for d in data]
                logger.info(f"[BadcaseRegistry] Loaded {len(self._cases)} badcases.")
            except (json.JSONDecodeError, KeyError) as e:
                logger.warning(f"[BadcaseRegistry] Load failed: {e}")
                self._cases = []

    def save(self):
        import os
        os.makedirs(os.path.dirname(self.storage_path) or ".", exist_ok=True)
        with open(self.storage_path, "w", encoding="utf-8") as f:
            json.dump([c.to_dict() for c in self._cases], f, indent=2, ensure_ascii=False)
        logger.info(f"[BadcaseRegistry] Saved {len(self._cases)} badcases.")

    # ----- 登记 -----

    def register(
        self,
        buggy_code: str,
        bug_description: str,
        model_output: str,
        error_type: str,
        tags: Optional[List[str]] = None,
        attempt_history: str = "",
        failure_category: str = "",
        triage_confidence: float = 0.0,
        evidence: Optional[List[str]] = None,
        repo_id: str = "", source_version: str = "", model_version: str = "",
        prompt_version: str = "", rag_version: str = "", safety_checked: bool = False,
    ) -> Badcase:
        """
        登记一个失败样本，自动做：
          1. 生成 id
          2. Priority triage
          3. 去重（同样 bug 已有记录不重复）
        """
        bc_id = hashlib.md5(buggy_code.encode()).hexdigest()[:12]

        # 去重
        existing = self.find(bc_id)
        if existing:
            was_fixed = existing.review_status == "fixed"
            existing.bug_description = bug_description or existing.bug_description
            existing.model_output = model_output
            existing.error_type = error_type
            existing.failure_count += 1
            existing.last_failed_at = time.time()
            if was_fixed:
                existing.recurrence_count += 1
                existing.review_status = "pending"
            if attempt_history:
                existing.attempt_history = attempt_history
            for name, value in (("failure_category", failure_category), ("repo_id", repo_id), ("source_version", source_version), ("model_version", model_version), ("prompt_version", prompt_version), ("rag_version", rag_version)):
                if value: setattr(existing, name, value)
            existing.triage_confidence = max(existing.triage_confidence, triage_confidence)
            if evidence: existing.evidence = sorted(set(existing.evidence).union(evidence))
            existing.safety_checked = existing.safety_checked or safety_checked
            if tags:
                existing.tags = sorted(set(existing.tags).union(tags))
            if self.auto_triage:
                existing.priority = min(
                    existing.priority,
                    self._auto_triage(error_type, bug_description, model_output),
                )
            self.save()
            logger.debug(f"[BadcaseRegistry] Duplicate badcase {bc_id}, refreshed latest attempt.")
            return existing

        priority = Priority.P2
        if self.auto_triage:
            priority = self._auto_triage(error_type, bug_description, model_output)

        bc = Badcase(
            id=bc_id,
            buggy_code=buggy_code,
            bug_description=bug_description,
            model_output=model_output,
            error_type=error_type,
            priority=priority,
            tags=tags or [],
            attempt_history=attempt_history,
            failure_category=failure_category or "unclassified", triage_confidence=triage_confidence,
            evidence=evidence or [], repo_id=repo_id, source_version=source_version,
            model_version=model_version, prompt_version=prompt_version, rag_version=rag_version,
            safety_checked=safety_checked,
            last_failed_at=time.time(),
        )
        self._cases.append(bc)
        self.save()
        logger.info(f"[BadcaseRegistry] Registered {bc_id} priority={priority.name}")
        return bc

    def _auto_triage(self, error_type: str, bug_desc: str, model_output: str) -> Priority:
        """
        自动打标签规则（面试要能解释为什么这样分）：

          P0: compile_error / crash / 答案完全错误（说明模型推理错了）
          P1: wrong_answer（非核心功能）/ 性能问题
          P2: 边界 case / 低质量问题

        以后可以替换成小模型分类器。
        """
        error_lower = error_type.lower()
        desc_lower = bug_desc.lower()
        output_lower = model_output.lower()[:200]  # 只看前200字判断

        # P0 条件
        if any(k in error_lower for k in ("crash", "compile_error", "segmentation")):
            return Priority.P0
        if "crash" in output_lower or "error" in output_lower and len(model_output) < 50:
            return Priority.P0

        # P1 条件
        if any(k in error_lower for k in ("wrong_answer", "timeout", "runtime_error")):
            return Priority.P1

        # P2: 其余
        return Priority.P2

    # ----- 查询 -----

    def find(self, case_id: str) -> Optional[Badcase]:
        for c in self._cases:
            if c.id == case_id:
                return c
        return None

    def pending_cases(self) -> List[Badcase]:
        """所有待复核的 case，按 P0 先排"""
        pending = [c for c in self._cases if c.review_status == "pending"]
        pending.sort(key=lambda c: c.priority.value)
        return pending

    def unfixed_cases(self) -> List[Badcase]:
        """仍未修复的 case（confirmed 但未 add_to_benchmark）"""
        return [c for c in self._cases if c.review_status == "confirmed" and not c.added_to_benchmark]

    def by_priority(self, priority: Priority) -> List[Badcase]:
        return [c for c in self._cases if c.priority == priority]

    def stats(self) -> Dict[str, Any]:
        """返回统计摘要（面试时被问到'你们 badcase 有多少'要能回答）"""
        total = len(self._cases)
        by_status = {}
        by_priority = {}
        by_category = {}
        for c in self._cases:
            by_status[c.review_status] = by_status.get(c.review_status, 0) + 1
            by_priority[c.priority.name] = by_priority.get(c.priority.name, 0) + 1
            by_category[c.failure_category] = by_category.get(c.failure_category, 0) + 1
        ever_fixed = [c for c in self._cases if c.fixed_at > 0]
        recurred = [c for c in ever_fixed if c.recurrence_count > 0]
        return {
            "total": total,
            "by_status": by_status,
            "by_priority": by_priority,
            "by_failure_category": by_category,
            "pending_p0": len(self.by_priority(Priority.P0)),
            "ever_fixed": len(ever_fixed),
            "recurred_fixed_cases": len(recurred),
            "fixed_badcase_recurrence_rate": (
                len(recurred) / len(ever_fixed) if ever_fixed else None
            ),
        }

    # ----- 复核操作 -----

    def confirm(self, case_id: str, root_cause: str, reviewer: str = "admin") -> Optional[Badcase]:
        """
        人工复核确认：确认是模型问题，填写根因。
        """
        bc = self.find(case_id)
        if bc is None:
            return None
        bc.review_status = "confirmed"
        bc.root_cause = root_cause
        bc.confirmed_at = time.time()
        bc.reviewer = reviewer
        self.save()
        logger.info(f"[BadcaseRegistry] Confirmed {case_id} root_cause={root_cause[:50]}")
        return bc

    def reject(self, case_id: str, reason: str, reviewer: str = "admin") -> Optional[Badcase]:
        """
        复核拒绝：不是模型问题（是测试集本身有 bug）。
        """
        bc = self.find(case_id)
        if bc is None:
            return None
        bc.review_status = "rejected"
        bc.root_cause = reason
        bc.confirmed_at = time.time()
        bc.reviewer = reviewer
        self.save()
        logger.info(f"[BadcaseRegistry] Rejected {case_id}: {reason[:80]}")
        return bc

    def mark_added_to_benchmark(
        self,
        case_id: str,
        benchmark_path: str,
    ) -> Optional[Badcase]:
        """
        补入评测集后标记。
        """
        bc = self.find(case_id)
        if bc is None:
            return None
        bc.added_to_benchmark = True
        bc.benchmark_path = benchmark_path
        self.save()
        logger.info(f"[BadcaseRegistry] {case_id} added to benchmark: {benchmark_path}")
        return bc

    def approve_for_memory(self, case_id: str, reviewer: str = "admin") -> Optional[Badcase]:
        bc = self.find(case_id)
        if not bc or bc.review_status != "confirmed" or not bc.root_cause or not bc.safety_checked:
            return None
        bc.approved_for_memory = True; bc.reviewer = reviewer; self.save(); return bc

    def approve_for_training(self, case_id: str, reviewer: str = "admin") -> Optional[Badcase]:
        bc = self.find(case_id)
        if not bc or bc.review_status != "confirmed" or not bc.root_cause or not bc.safety_checked:
            return None
        bc.approved_for_training = True; bc.reviewer = reviewer; self.save(); return bc

    def mark_fixed_by_code(self, buggy_code: str) -> Optional[Badcase]:
        """Mark a previously registered failure as fixed by a later run."""
        case_id = hashlib.md5(buggy_code.encode()).hexdigest()[:12]
        bc = self.find(case_id)
        if bc is None:
            return None
        bc.review_status = "fixed"
        bc.fixed_at = time.time()
        self.save()
        logger.info(f"[BadcaseRegistry] {case_id} marked fixed")
        return bc

    def append_confirmed_to_benchmark(
        self,
        case_id: str,
        benchmark_path: str,
    ) -> Optional[Badcase]:
        """Atomically append one human-confirmed case to a JSON benchmark."""
        bc = self.find(case_id)
        if bc is None or bc.review_status != "confirmed":
            return None
        if bc.added_to_benchmark:
            return bc

        path = os.path.abspath(benchmark_path)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        data: List[Dict[str, Any]] = []
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, list):
                    data = [item for item in loaded if isinstance(item, dict)]
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning(f"[BadcaseRegistry] Benchmark load failed: {exc}")
                return None

        if not any(item.get("id") == bc.id for item in data):
            data.append({
                "id": bc.id,
                "buggy_code": bc.buggy_code,
                "bug_description": bc.bug_description,
                "model_output": bc.model_output,
                "error_type": bc.error_type,
                "root_cause": bc.root_cause,
                "priority": bc.priority.name,
                "attempt_history": bc.attempt_history,
                "failure_category": bc.failure_category, "evidence": bc.evidence,
                "repo_id": bc.repo_id, "source_version": bc.source_version,
                "model_version": bc.model_version, "prompt_version": bc.prompt_version,
                "rag_version": bc.rag_version, "safety_checked": bc.safety_checked,
                "created_at": bc.created_at,
            })
            temp_path = f"{path}.tmp"
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, path)

        return self.mark_added_to_benchmark(bc.id, path)

    # ----- 导出（用于补入评测集） -----

    def export_for_benchmark(self, min_priority: Priority = Priority.P1) -> List[Dict]:
        """
        导出已确认的 case，供评测集补入使用。
        只导出 P0 及以上的已确认 case。
        """
        result = []
        for c in self._cases:
            if (c.review_status == "confirmed"
                    and c.priority.value <= min_priority.value
                    and not c.added_to_benchmark):
                result.append({
                    "id": c.id,
                    "buggy_code": c.buggy_code,
                    "bug_description": c.bug_description,
                    "error_type": c.error_type,
                    "root_cause": c.root_cause,
                    "priority": c.priority.name,
                    "created_at": c.created_at,
                    "attempt_history": c.attempt_history,
                })
        return result


# ==================== 与 L2/L3 记忆联动 ====================

class BadcaseFlightLoop:
    """
    Badcase 飞轮：把登记 → 复核 → 评测集补入 → 触发 reflection/skill 生成串起来。

    面试话术（要能边画图边讲）：
      "Badcase 不是终点，是飞轮的起点。
       失败样本进来，自动触发 Reflection(L2) 生成，失败教训永久留存；
       人工确认后，补入评测集，触发回归测试；
       如果修复成功，同一个 bug 还会生成 Skill(L3)，
       下次遇到类似问题直接复用。

       这样每一次失败，都变成模型变强的养料。"
    """

    def __init__(
        self,
        registry: BadcaseRegistry,
        reflection_memory=None,
        skill_manager=None,
        benchmark_path: Optional[str] = None,
        regression_trigger_fn: Optional[Callable[[str], None]] = None,
    ):
        self.registry = registry
        self.reflection_memory = reflection_memory
        self.skill_manager = skill_manager
        self.benchmark_path = benchmark_path
        self.regression_trigger_fn = regression_trigger_fn

    def on_failure(
        self,
        buggy_code: str,
        bug_description: str,
        model_output: str,
        error_type: str,
        attempt_history: str = "",
        failure_category: str = "",
    ):
        """
        模型修复失败时调用：登记 badcase + 触发 L2 Reflection。
        """
        # 1. 登记
        bc = self.registry.register(
            buggy_code=buggy_code,
            bug_description=bug_description,
            model_output=model_output,
            error_type=error_type,
            attempt_history=attempt_history,
            failure_category=failure_category,
        )
        logger.info(f"[FlightLoop] Badcase registered: {bc.id} priority={bc.priority.name}")

        # 2. 触发 L2 Reflection（如果可用）
        if self.reflection_memory is not None:
            try:
                self.reflection_memory.add_from_failure(
                    bug_description=bug_description,
                    buggy_code=buggy_code,
                    attempt_history=attempt_history,
                )
                logger.debug(f"[FlightLoop] L2 Reflection generated for {bc.id}")
            except Exception as e:
                logger.warning(f"[FlightLoop] L2 Reflection failed: {e}")

        return bc

    def on_fix_success(
        self,
        buggy_code: str,
        bug_description: str,
        fixed_code: str,
        skill_extractor_fn: Optional[Callable] = None,
    ):
        """
        模型修复成功时调用：触发 L3 Skill 提取。
        """
        if self.skill_manager is not None and skill_extractor_fn is not None:
            try:
                skill_extractor_fn(bug_description, buggy_code, fixed_code)
                logger.debug(f"[FlightLoop] L3 Skill extracted for {bug_description[:50]}")
            except Exception as e:
                logger.warning(f"[FlightLoop] L3 Skill extraction failed: {e}")
        return self.registry.mark_fixed_by_code(buggy_code)

    def on_review_confirmed(
        self,
        case_id: str,
        root_cause: str,
    ):
        """
        人工复核确认后：记录根因，准备补入评测集。
        """
        bc = self.registry.confirm(case_id, root_cause)
        if bc and self.benchmark_path:
            bc = self.registry.append_confirmed_to_benchmark(case_id, self.benchmark_path)
            if bc and self.regression_trigger_fn is not None:
                try:
                    self.regression_trigger_fn(self.benchmark_path)
                except Exception as e:
                    logger.warning(f"[FlightLoop] Regression trigger failed: {e}")
        if bc:
            logger.info(
                f"[FlightLoop] Review confirmed {case_id}, "
                f"benchmark_synced={bc.added_to_benchmark}"
            )
        return bc

    def get_pending_review_summary(self) -> Dict[str, Any]:
        """供前端展示待复核列表"""
        stats = self.registry.stats()
        pending = self.registry.pending_cases()
        return {
            **stats,
            "pending_cases": [
                {
                    "id": c.id,
                    "priority": c.priority.name,
                    "error_type": c.error_type,
                    "bug_description": c.bug_description[:80],
                    "age_hours": round((time.time() - c.created_at) / 3600, 1),
                }
                for c in pending[:20]  # 最多展示 20 条
            ],
        }


__all__ = [
    "Badcase",
    "BadcaseRegistry",
    "BadcaseFlightLoop",
    "Priority",
    "FailureCategory",
    "build_attempt_history",
]
