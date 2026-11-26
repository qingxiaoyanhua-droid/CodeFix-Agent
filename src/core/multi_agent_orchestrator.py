#!/usr/bin/env python3
"""
Multi-Agent Orchestrator: 去中心化协作调度中枢
=============================================
职责：
  - 任务生命周期管理（init → solving → reviewing → memory → done/failed）
  - 协调 Solver / Reviewer / Memory / CodeFixer 四个 Agent 的执行顺序
  - 管理 SharedContext 的读写
  - 控制重试循环（max 3 轮）+ 循环检测（多维度 stall 检测）
  - 收集轨迹用于 GRPO 训练数据
  - 去中心化记忆：每个 Agent 有独立 DualPoolMemory，通过共享存储层同步

两种模式：
  1. 经典模式：SolverAgent → ReviewerAgent → 循环重试（多轮）
  2. CodeFixer 模式：CodeFixer 原子操作（封装小大模型协同循环）

去中心化设计原则（参考 MAC 论文）：
  - 多个 Agent 各自独立，有明确边界
  - Orchestrator 只负责协调，不做具体生成/审查/记忆操作
  - Agent 之间通过 SharedContext 通信，不直接调用彼此
  - 每个 Agent 有独立的 DualPoolMemory（去中心化记忆）
  - 记忆通过共享存储层（SharedMemoryStore）实现跨 Agent 同步
  - 支持异步消息队列（未来扩展）

Classic 协作流程（Solver + Reviewer 循环）：
  Round 0:
    Orchestrator ──→ MemoryAgent: 检索记忆
              ←── memory_output

    Orchestrator ──→ SolverAgent: 首轮生成
              ←── solver_output

    Orchestrator ──→ ReviewerAgent: 审查
              ←── reviewer_output

    Reviewer ✅ → Orchestrator: 写轨迹 → done

    Reviewer ❌ → Orchestrator: 写教训到 MemoryAgent → 下一轮

  Round N (N > 0):
    Orchestrator ──→ SolverAgent: 重试（注入审查反馈）
              ←── solver_output

    Orchestrator ──→ ReviewerAgent: 审查
              ←── reviewer_output
    ...
"""

from __future__ import annotations

import time
import re
import json
import logging
import hashlib
from enum import Enum
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Any, Set

from agents.base_agent import (
    BaseAgent, AgentProfile, AgentCapability,
    SharedContext, AgentMessage, MessageType, A2ARouter
)
from agents.codefixer import CodeFixer, FixResult, FixStatus
from memory.context_compressor import ContextCompressor
from state_manager import StateManager
from session_manager import SessionManager

# P1-3: 工具注册中心（用于 pytest 报错溯源等场景）
try:
    from tools.ast_tool import ToolRegistry, CallGraphTraceTool
    _TOOL_REGISTRY_AVAILABLE = True
except Exception:  # ImportError or other load-time errors
    ToolRegistry = None  # type: ignore
    CallGraphTraceTool = None  # type: ignore
    _TOOL_REGISTRY_AVAILABLE = False

# P2-1: 调用链影响分析器（Orchestrator 定位 bug 后、交给小模型之前）
try:
    from tools.impact_analyzer import ImpactAnalyzer
    _IMPACT_ANALYZER_AVAILABLE = True
except Exception:
    ImpactAnalyzer = None  # type: ignore
    _IMPACT_ANALYZER_AVAILABLE = False

# P2-2: 修复后回归影响验证（reviewer 里接入）
try:
    from tools.postfix_regression import PostFixRegression
    _POSTFIX_REGRESSION_AVAILABLE = True
except Exception:
    PostFixRegression = None  # type: ignore
    _POSTFIX_REGRESSION_AVAILABLE = False

# P0-03: 容错降级层（重试 + 熔断 + fallback）
# 接入点：_phase_solve / _phase_review / api_server OllamaModel
try:
    from src.core.resilience import (
        safe_call,
        SafeCallResult,
        get_solver_circuit_breaker,
        make_solver_retry_policy,
        make_reviewer_retry_policy,
        CircuitOpenError,
        RETRYABLE_EXCEPTIONS,
    )
    # Ollama 层新增的异常类型也注册为可重试
    try:
        from src.api.api_server import OllamaUnavailableError, EmptyGenerationError
        _OLLAMA_ERRORS = (OllamaUnavailableError, EmptyGenerationError)
    except ImportError:
        _OLLAMA_ERRORS = ()
    _RESILIENCE_AVAILABLE = True
except Exception as e:
    # 降级：resilience 不可用时回退到原逻辑（向后兼容）
    safe_call = None  # type: ignore
    SafeCallResult = None  # type: ignore
    get_solver_circuit_breaker = None  # type: ignore
    make_solver_retry_policy = None  # type: ignore
    make_reviewer_retry_policy = None  # type: ignore
    CircuitOpenError = None  # type: ignore
    RETRYABLE_EXCEPTIONS = ()
    _OLLAMA_ERRORS = ()
    _RESILIENCE_AVAILABLE = False
    import logging
    logging.getLogger(__name__).warning(f"[Orchestrator] resilience module unavailable: {e}")

logger = logging.getLogger(__name__)


# ==================== 循环检测（包装 StateManager.loop_detector）====================
#
# P0-1: 删除 Orchestrator 自己的多维 CycleDetector，统一使用 StateManager.loop_detector。
# 为保持向后兼容（_handle_stuck 需要 CycleDetectionResult），这里提供一个薄包装类，
# 它把 StateManager.loop_detector.check() 的结果转换为 CycleDetectionResult 格式。
# 状态语义映射：
#   - StateManager.loop_detector.check() 返回 (is_loop, msg)
#   - 包装为 CycleDetectionResult(is_stuck=is_loop, reason=msg, stall_rounds=0, suggestions=[])


@dataclass
class CycleDetectionResult:
    """循环检测结果（兼容旧接口）"""
    is_stuck: bool
    reason: str
    stall_rounds: int
    suggestions: List[str] = field(default_factory=list)


class CycleDetector:
    """
    P0-1 兼容层：薄包装 StateManager.loop_detector，对外暴露旧接口。
    推荐直接使用 state_manager.loop_detector。
    """

    def __init__(
        self,
        max_consecutive_same_bug: int = 2,
        max_consecutive_quality_plateau: int = 3,
        max_message_chain_depth: int = 5,
    ):
        # 参数仅用于向后兼容签名；真实检测逻辑在 StateManager.loop_detector
        self.max_consecutive_same_bug = max_consecutive_same_bug
        self.max_consecutive_quality_plateau = max_consecutive_quality_plateau
        self.max_message_chain_depth = max_message_chain_depth
        self._wrapped_detector: Optional[Any] = None

    def bind_state_manager(self, state_manager: "StateManager") -> None:
        """绑定到 StateManager，使用其 LoopDetector。"""
        self._wrapped_detector = state_manager.loop_detector

    def _reset(self):
        # 兼容旧调用；具体状态由 StateManager.loop_detector 管理
        if self._wrapped_detector is not None:
            try:
                # 清空历史
                self._wrapped_detector._history.clear()
                self._wrapped_detector._tool_call_count.clear()
            except Exception:
                pass

    @staticmethod
    def _code_hash(code: str) -> str:
        return hashlib.md5(code.encode()).hexdigest()[:16]

    def detect(self, context: SharedContext, current_round: int) -> CycleDetectionResult:
        """
        使用 StateManager.loop_detector 执行循环检测。
        仍保留对 context.solver_output/reviewer_output/message_history 的轻量检查，
        以确保和旧的四维检测语义尽量对齐。
        """
        suggestions: List[str] = []
        stall_rounds = 0
        is_stuck = False
        reason = ""

        # ---- 优先使用绑定的 StateManager.loop_detector ----
        if self._wrapped_detector is not None:
            # 每次检测前，先把本轮的 solver/reviewer 结果喂入循环检测器
            try:
                if context.solver_output:
                    code = context.solver_output.get("fixed_code", "")
                    self._wrapped_detector.record(
                        tool="SolverAgent",
                        result=code[:200],
                        step_id=current_round,
                    )
                if context.reviewer_output:
                    outcome = (context.reviewer_output or {}).get("outcome", "failed")
                    self._wrapped_detector.record(
                        tool="ReviewerAgent",
                        result=outcome,
                        step_id=current_round,
                    )
            except Exception:
                pass

            is_loop, msg = self._wrapped_detector.check("Orchestrator")
            if is_loop:
                is_stuck = True
                reason = msg or "StateManager.loop_detector 触发循环警告"
                suggestions.append("通过 StateManager 注入新的提示策略")

        # ---- 维度4：message_history 套娃（保留旧逻辑，不在 StateManager 内）----
        message_history = getattr(context, "message_history", [])
        if len(message_history) >= self.max_message_chain_depth:
            recent = message_history[-self.max_message_chain_depth:]
            agents_in_chain = [msg.sender for msg in recent]
            unique_agents = set(agents_in_chain)
            if len(unique_agents) <= 2:
                is_stuck = True
                if not reason:
                    reason = (
                        f"Agent 套娃循环：message_history 检测到 {len(agents_in_chain)} 次 "
                        f"反复调用 [{', '.join(unique_agents)}]"
                    )
                suggestions.append("终止循环，回退到上一轮有效结果")
                stall_rounds = max(stall_rounds, len(agents_in_chain))

        if is_stuck:
            logger.warning(
                f"[CycleDetector→StateManager] STUCK @ round {current_round}: {reason}"
            )

        return CycleDetectionResult(
            is_stuck=is_stuck,
            reason=reason,
            stall_rounds=stall_rounds,
            suggestions=suggestions,
        )


# ==================== 去中心化记忆共享存储层 ====================


class SharedMemoryStore:
    """
    去中心化记忆的共享存储层。

    设计原则：
    - 每个 Agent 有独立的 DualPoolMemory 实例（per-agent 本地记忆）
    - 通过 SharedMemoryStore 实现跨 Agent 记忆同步
    - 同步策略：任务完成后，Agent 将高质量记忆碎片写入共享存储
    - 其他 Agent 下次检索时，从共享存储拉取最新碎片
    - 使用文件锁保证多进程写入安全

    对应 DECENTMEM 论文 Section 4.3：
    "记忆碎片通过共享存储层实现跨 Agent 传播，同时保留 Agent 私有记忆"
    """

    def __init__(self, shared_dir: str = "runs/shared_memory"):
        import os
        from pathlib import Path
        self.shared_dir = Path(shared_dir)
        self.shared_dir.mkdir(parents=True, exist_ok=True)
        self.shared_e_path = self.shared_dir / "shared_e_pool.jsonl"
        self.shared_x_path = self.shared_dir / "shared_x_pool.jsonl"
        self._lock_file = self.shared_dir / ".sync.lock"

        # P1-1: 修复 last_read_line bug——为每个 agent 维护独立读取位置
        # 之前 pull_new(last_read_line=0) 每次都从 0 开始，导致重复拉取。
        self._read_positions: Dict[str, int] = {}

    def _acquire_lock(self) -> bool:
        """简单文件锁，防止多进程同时写入"""
        import os
        import time
        for _ in range(10):
            try:
                fd = os.open(str(self._lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                return True
            except FileExistsError:
                time.sleep(0.1)
        return False

    def _release_lock(self):
        import os
        try:
            os.remove(str(self._lock_file))
        except FileNotFoundError:
            pass

    def publish(self, piece: Dict, pool: str = "E"):
        """Agent 任务完成后，将记忆碎片发布到共享存储"""
        if not self._acquire_lock():
            logger.warning("[SharedMemory] Failed to acquire lock, skipping publish")
            return
        try:
            path = self.shared_e_path if pool == "E" else self.shared_x_path
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(piece, ensure_ascii=False) + "\n")
        finally:
            self._release_lock()

    def pull_new(self, last_read_line: int = 0) -> tuple[List[Dict], int]:
        """
        从共享存储拉取新碎片（自 last_read_line 之后的行）。

        Returns:
            (new_pieces, last_read_line)
        """
        if not self.shared_e_path.exists():
            return [], last_read_line

        pieces = []
        try:
            with open(self.shared_e_path, encoding="utf-8") as f:
                lines = f.readlines()

            for i, line in enumerate(lines):
                if i >= last_read_line:
                    stripped = line.strip()
                    if stripped:
                        try:
                            pieces.append(json.loads(stripped))
                        except json.JSONDecodeError:
                            pass

            new_last = len(lines)
            return pieces, new_last
        except (IOError, OSError):
            return [], last_read_line

    def pull_new_for_agent(self, agent_id: str) -> tuple[List[Dict], int]:
        """
        P1-1 修复：基于每个 agent 独立的 last_read_line 拉取新碎片。

        之前 merge_to_agent_pool() 总是传 last_read_line=0，导致每次都重新拉取所有碎片。
        现在为每个 agent 维护独立的读取位置（_read_positions[agent_id]），
        每次只拉取自上次读取以来的新碎片，并自动更新位置。

        Args:
            agent_id: Agent 唯一标识（如 "solver"、"reviewer"）

        Returns:
            (new_pieces, current_total_lines)
        """
        if not self.shared_e_path.exists():
            return [], 0

        last_read = self._read_positions.get(agent_id, 0)
        pieces, new_last = self.pull_new(last_read_line=last_read)
        # 更新该 agent 的读取位置
        self._read_positions[agent_id] = new_last
        return pieces, new_last

    def merge_to_agent_pool(self, agent_e_pool: List, agent_x_pool: List,
                             e_weight: float = 0.7,
                             agent_id: Optional[str] = None) -> tuple[int, int]:
        """
        将共享存储中的碎片合并到 Agent 本地池。

        基于权重决定加入 E-pool 还是 X-pool：
        - quality >= e_weight → E-pool（成功经验）
        - quality < e_weight → X-pool（候选策略）

        P1-1 修复：传入 agent_id 时使用独立读取位置，避免重复拉取。
        保留旧接口（agent_id=None）向后兼容（fallback 到全量拉取）。
        """
        new_e, new_x = 0, 0
        if agent_id:
            pieces, _ = self.pull_new_for_agent(agent_id)
        else:
            # 向后兼容：未提供 agent_id 时回退到旧行为
            pieces, _ = self.pull_new(last_read_line=0)

        for piece in pieces:
            quality = piece.get("quality_score", 0.5)
            if quality >= e_weight:
                agent_e_pool.append(piece)
                new_e += 1
            else:
                agent_x_pool.append(piece)
                new_x += 1

        return new_e, new_x


# ==================== 任务状态 ====================

class TaskPhase(Enum):
    """任务执行阶段"""
    INIT          = "init"
    MEMORY_RETRIEVE = "memory_retrieve"
    SOLVING       = "solving"
    REVIEWING     = "reviewing"
    MEMORY_WRITE  = "memory_write"
    DONE          = "done"
    FAILED        = "failed"
    SUSPENDED     = "suspended"  # P0-2: 任务被挂起，等待恢复


# ==================== 调度结果 ====================

@dataclass
class OrchestratorResult:
    """Orchestrator 最终输出"""
    success: bool
    task_id: str
    phase: str
    final_code: str = ""
    quality_score: float = 0.0
    total_rounds: int = 0
    total_time_ms: float = 0.0
    trajectory: List[Dict] = field(default_factory=list)

    # 各 Agent 统计
    solver_calls: int = 0
    reviewer_calls: int = 0
    memory_retrievals: int = 0
    memory_writes: int = 0

    # CodeFixer 统计（当使用 CodeFixer 模式时）
    codefixer_calls: int = 0
    small_model_calls: int = 0
    large_model_calls: int = 0
    sandbox_runs: int = 0
    large_model_took_over: bool = False

    # ---- 量化指标层（改进 B）----
    # Langfuse-style token 统计：每个任务精确计算 compute 成本
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    total_cost_usd: float = 0.0
    model_name: str = ""

    # 错误信息
    error: str = ""

    # FixStatus（来自 CodeFixer）
    fix_status: str = ""

    # P2-2: 修复后回归检查（PostFixRegression）
    regression_check_passed: bool = True

    def to_dict(self) -> Dict:
        return {
            "success": self.success,
            "task_id": self.task_id,
            "phase": self.phase,
            "final_code": self.final_code,
            "quality_score": self.quality_score,
            "total_rounds": self.total_rounds,
            "total_time_ms": self.total_time_ms,
            "trajectory": self.trajectory,
            "solver_calls": self.solver_calls,
            "reviewer_calls": self.reviewer_calls,
            "memory_retrievals": self.memory_retrievals,
            "memory_writes": self.memory_writes,
            "codefixer_calls": self.codefixer_calls,
            "small_model_calls": self.small_model_calls,
            "large_model_calls": self.large_model_calls,
            "sandbox_runs": self.sandbox_runs,
            "large_model_took_over": self.large_model_took_over,
            "error": self.error,
            "fix_status": self.fix_status,
            # 量化指标
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "total_cost_usd": self.total_cost_usd,
            "model_name": self.model_name,
            # P2-2: 回归检查
            "regression_check_passed": self.regression_check_passed,
        }


# ==================== MultiAgentOrchestrator ====================

class MultiAgentOrchestrator:
    """
    去中心化 Multi-Agent 调度中枢

    核心设计：
      1. 支持两种模式：
         - 经典模式：Solver + Reviewer + Memory 三 Agent 并行注册
         - CodeFixer 模式：CodeFixer 原子操作（封装小大模型协同）
      2. 状态机驱动：每个 phase 对应一个 Agent 调用
      3. SharedContext 作为唯一真数据源
      4. 轨迹收集：用于 GRPO 训练数据
      5. StateManager 集成（P0-1）：每个任务有独立 StateManager 实例，
         所有 phase 通过 add_step/complete_step/fail_step 记录；
         循环检测复用 StateManager.loop_detector，避免重复实现。
      6. 暂停/恢复（P0-2）：支持 SUSPENDED 状态，写入 SessionManager checkpoint。

    使用方式（经典模式）：
      orchestrator = MultiAgentOrchestrator(
          solver_agent=solver,
          reviewer_agent=reviewer,
          memory_agent=memory,
      )
      result = orchestrator.run(buggy_code="...", bug_description="...")

    使用方式（CodeFixer 模式）：
      codefixer = create_codefixer_agent(
          small_model_fn=small_fn,
          large_model_fn=large_fn,
      )
      orchestrator = MultiAgentOrchestrator(
          codefixer_agent=codefixer,
          memory_agent=memory,
      )
      result = orchestrator.run(buggy_code="...", bug_description="...")
    """

    # 后台线程默认空闲时间阈值（秒）：连续 N 秒无进展则触发暂停
    DEFAULT_IDLE_SUSPEND_SECONDS = 600.0

    def __init__(
        self,
        solver_agent: Optional[BaseAgent] = None,
        reviewer_agent: Optional[BaseAgent] = None,
        memory_agent: Optional[BaseAgent] = None,
        codefixer_agent: Optional[BaseAgent] = None,
        max_rounds: int = 3,
        enable_memory_write: bool = True,
        use_codefixer_mode: bool = False,
        shared_memory_dir: str = "runs/shared_memory",
        human_intervention_fn: Optional[callable] = None,
        session_manager: Optional[SessionManager] = None,
        state_manager: Optional[StateManager] = None,
        suspend_on_stuck: bool = True,
        idle_suspend_seconds: float = DEFAULT_IDLE_SUSPEND_SECONDS,
    ):
        self.solver_agent = solver_agent
        self.reviewer_agent = reviewer_agent
        self.memory_agent = memory_agent
        self.codefixer_agent = codefixer_agent
        self.max_rounds = max_rounds
        self.enable_memory_write = enable_memory_write
        self.use_codefixer_mode = use_codefixer_mode

        # ---- SessionManager (P0-2: 用于断点保存/恢复) ----
        self.session_manager = session_manager or SessionManager()

        # ---- StateManager (P0-1: 由 Orchestrator 持有并注入到 SharedContext) ----
        # 不在此处立即创建，run() 时按 task_id 懒加载；保留引用以便外部注入。
        self._state_manager_template = state_manager  # 可选预创建实例

        # ---- A2A Router: supervised agent-to-agent messaging ----
        self.a2a_router = A2ARouter()
        self._register_agents_for_a2a()

        # 循环检测器（StateManager.loop_detector，run 时绑定到具体任务）
        # 兼容旧字段：保留 _cycle_detector 但实际指向 state_manager.loop_detector
        self._cycle_detector: Optional[Any] = None
        self._last_valid_result: Optional[Dict] = None  # stall 时回退用

        # 去中心化记忆共享存储层
        self._shared_memory = SharedMemoryStore(shared_dir=shared_memory_dir)

        # P1-3: 工具注册中心（AST 工具集，含 CallGraphTrace）
        # 仅在 tools 子模块可用时初始化，否则保持 None（向后兼容）
        self.tool_registry = ToolRegistry() if _TOOL_REGISTRY_AVAILABLE else None

        # P2-1: 调用链影响分析器（懒加载，用到时再初始化）
        self.impact_analyzer: Optional[Any] = None
        self._impact_analyzer_repo_path: str = ""

        # P2-2: 修复后回归验证器（懒加载）
        self.postfix_regression: Optional[Any] = None

        # ---- 5 层上下文压缩管线（参考 Claude Code 设计）----
        # 单独维护一份，与 MemoryAgent 内的 compressor 互为补充；
        # 当 trajectory > 15 条时由 _phase_memory_retrieve 触发压缩。
        self.context_compressor = ContextCompressor(
            snip_threshold=5,
            keep_tail=20,
            collapse_after=3,
            token_budget=32000,
        )

        # 人工介入（stuck 时调用，传入上下文，返回 (code, ok)）
        # code: 用户修复后的代码（空字符串表示跳过人工介入）
        # ok: True=成功修复，False=放弃
        self._human_intervention_fn = (
            human_intervention_fn or self._default_cli_intervention
        )

        # 暂停/恢复相关配置（P0-2）
        self._suspend_on_stuck = suspend_on_stuck
        self._idle_suspend_seconds = idle_suspend_seconds

        # 当前任务的 StateManager（每次 run() 都新建一个）
        self._state_manager: Optional[StateManager] = None

        # 暂停状态跟踪（P0-2）
        self._is_paused: bool = False
        self._pause_event = __import__("threading").Event()
        self._pause_event.set()  # 默认不在暂停状态

        # P0-03: 熔断器实例（按调用方隔离）
        # solver 专用的熔断器：5 次失败 → OPEN → 30s 冷却
        self._solver_circuit_breaker = (
            get_solver_circuit_breaker(model_name="solver", failure_threshold=5, recovery_timeout=30.0)
            if _RESILIENCE_AVAILABLE else None
        )
        # reviewer 专用熔断器
        self._reviewer_circuit_breaker = (
            get_solver_circuit_breaker(model_name="reviewer", failure_threshold=5, recovery_timeout=30.0)
            if _RESILIENCE_AVAILABLE else None
        )

        # ---- P3-1: Agent 安全护栏（OWASP ASI01-10）----
        # 注入 SecurityBundle：在不破坏现有接口的前提下，
        # 自动给所有 Solver/Reviewer 调用前后加上：注入检测 / PII 脱敏 / 工具风险扫描 / 审计日志 / 行为监控。
        # 失败时全部降级（不抛异常），保证主流程稳定。
        try:
            from src.core.security import SecurityBundle
            self.security: Optional[Any] = SecurityBundle(
                a2a_router=self.a2a_router,
                shared_memory_store=self._shared_memory,
            )
            logger.info("[Orchestrator] SecurityBundle enabled (OWASP ASI01-10)")
        except Exception as e:
            logger.warning(f"[Orchestrator] SecurityBundle unavailable, security disabled: {e}")
            self.security = None

        # P3: OpenTelemetry 追踪层（可开关降级）
        # ENABLE_OTEL=true 时打真实 span 并导出到 OTLP；
        # ENABLE_OTEL=false（默认）时降级到现有 audit_log/alert_system，性能零影响。
        try:
            from src.core.observability import AgentTracer
            import os as _os
            self.tracer = AgentTracer(
                enable_otel=_os.environ.get("ENABLE_OTEL", "false").lower() == "true"
            )
            logger.info(f"[Orchestrator] AgentTracer enabled (otel={self.tracer._enabled})")
        except Exception as e:
            logger.warning(f"[Orchestrator] AgentTracer unavailable: {e}")
            self.tracer = None

        # 统计
        self._stats = {
            "solver_calls": 0,
            "reviewer_calls": 0,
            "memory_retrievals": 0,
            "memory_writes": 0,
            "codefixer_calls": 0,
            "small_model_calls": 0,
            "large_model_calls": 0,
            "sandbox_runs": 0,
            "a2a_routes": 0,
            "state_steps": 0,
            "suspend_count": 0,
            "resume_count": 0,
            # 量化指标（改进 B）
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "total_cost_usd": 0.0,
            "model_name": "",
        }

    # ==================== A2A Registration ====================

    def _register_agents_for_a2a(self):
        """Register agents with the A2A router for supervised routing.

        同时把 router 反向注入到每个 Agent，
        让 Agent 能通过 self.a2a() 主动发消息（去中心化第一步）。
        """
        agents = [
            self.solver_agent,
            self.reviewer_agent,
            self.memory_agent,
            self.codefixer_agent,
        ]
        for agent in agents:
            if agent is not None:
                self.a2a_router.register(agent.name, agent.handle_message)
                # 反向注入：让 Agent 拿到 router 引用
                agent.attach_router(self.a2a_router)

    def get_router(self) -> A2ARouter:
        """Expose the A2A router for agent-level route_message() calls."""
        return self.a2a_router

    # ==================== 主入口 ====================

    def run(
        self,
        buggy_code: str,
        bug_description: str = "",
        error_message: str = "",
        language: str = "python",
        test_cases: List[Dict] = None,
        task_id: str = "",
    ) -> OrchestratorResult:
        """
        完整的多 Agent 协作流程。

        根据 use_codefixer_mode 决定使用哪种模式：
          - False（默认）：经典模式，Solver + Reviewer 循环
          - True：CodeFixer 原子操作模式

        每个任务经历：
          1. 初始化 SharedContext
          2. 记忆检索（Memory Agent）
          3. 代码修复（Solver+Reviewer 或 CodeFixer）
          4. 记忆写入（任务结束后）
        """
        t0 = time.time()
        task_id_final = task_id or f"task_{int(t0)}"

        # ---- P0-1: 为每个任务创建独立 StateManager ----
        if self._state_manager_template is not None:
            self._state_manager = self._state_manager_template
        else:
            self._state_manager = StateManager(task_id=task_id_final)

        # 兼容旧字段：循环检测器复用 StateManager.loop_detector
        self._cycle_detector = CycleDetector()
        if hasattr(self._cycle_detector, "bind_state_manager"):
            self._cycle_detector.bind_state_manager(self._state_manager)
        self._last_valid_result = None

        # ---- P0-2: 启动 Session（用于 checkpoint 持久化）----
        try:
            self.session_manager.start_session(
                session_id=task_id_final,
                metadata={
                    "buggy_code_len": len(buggy_code),
                    "bug_description": bug_description[:200],
                    "use_codefixer_mode": self.use_codefixer_mode
                    or self.codefixer_agent is not None,
                },
            )
        except Exception as e:
            logger.warning(f"[Orchestrator] start_session failed: {e}")

        # 初始化
        context = self._init_context(
            task_id=task_id_final,
            buggy_code=buggy_code,
            bug_description=bug_description,
            error_message=error_message,
            language=language,
            test_cases=test_cases or [],
        )

        # 将 StateManager 注入到 SharedContext（Agent 可读取）
        context.state_manager = self._state_manager

        # 注册一个 INIT step
        try:
            self._state_manager.add_step(
                name="task_init",
                tool="Orchestrator",
                input_snapshot={
                    "buggy_code_len": len(buggy_code),
                    "language": language,
                },
            )
            self._stats["state_steps"] += 1
        except Exception as e:
            logger.debug(f"[Orchestrator] add_step init failed: {e}")

        try:
            if self.use_codefixer_mode or self.codefixer_agent is not None:
                self._execute_codefixer_mode(context)
            else:
                self._execute_task(context)
        except Exception as e:
            context.status = "failed"
            logger.error(f"Task {context.task_id} failed: {e}")

        elapsed_ms = (time.time() - t0) * 1000

        # 提取结果
        final_code = ""
        quality_score = 0.0
        fix_status = ""
        large_model_took_over = False

        if context.reviewer_output:
            quality_score = context.reviewer_output.get("quality_score", 0.0)
        if context.solver_output:
            final_code = context.solver_output.get("fixed_code", "")

        # CodeFixer 结果
        codefixer_result = getattr(context, "_codefixer_result", None)
        if codefixer_result:
            final_code = codefixer_result.final_code
            quality_score = codefixer_result.quality_score
            fix_status = codefixer_result.status.value
            large_model_took_over = codefixer_result.large_model_took_over

        # P0-1: 同步 task 状态到 StateManager
        if context.status == "done":
            self._state_manager.mark_succeeded()
        elif context.status in ("failed", "suspended"):
            self._state_manager.mark_failed(
                getattr(context, "_error", "") or context.suspended_reason or context.status
            )

        # P0-2: 结束 Session（suspended 不 end，等 resume 时再 end）
        if context.status != "suspended":
            try:
                self.session_manager.end_session(
                    session_id=task_id_final,
                    success=context.status == "done",
                    metrics={
                        "bug_type": "unknown",
                        "latency_ms": elapsed_ms,
                        "iterations": context.current_round,
                    },
                )
            except Exception as e:
                logger.warning(f"[Orchestrator] end_session failed: {e}")

        return OrchestratorResult(
            success=context.status == "done",
            task_id=context.task_id,
            phase=context.status,
            final_code=final_code,
            quality_score=quality_score,
            total_rounds=context.current_round,
            total_time_ms=elapsed_ms,
            trajectory=context.trajectory,
            solver_calls=self._stats["solver_calls"],
            reviewer_calls=self._stats["reviewer_calls"],
            memory_retrievals=self._stats["memory_retrievals"],
            memory_writes=self._stats["memory_writes"],
            codefixer_calls=self._stats["codefixer_calls"],
            small_model_calls=self._stats["small_model_calls"],
            large_model_calls=self._stats["large_model_calls"],
            sandbox_runs=self._stats["sandbox_runs"],
            large_model_took_over=large_model_took_over,
            error=getattr(context, "_error", ""),
            fix_status=fix_status,
            # 量化指标（改进 B）
            prompt_tokens=self._stats["prompt_tokens"],
            completion_tokens=self._stats["completion_tokens"],
            total_tokens=self._stats["total_tokens"],
            total_cost_usd=self._stats["total_cost_usd"],
            model_name=self._stats["model_name"],
            # P2-2: 回归检查
            regression_check_passed=getattr(context, "_regression_check_passed", True),
        )

    # ==================== CodeFixer 模式执行 ====================

    def _execute_codefixer_mode(self, context: SharedContext):
        """执行 CodeFixer 原子操作模式"""
        if self.codefixer_agent is None:
            logger.error("[Orchestrator] No CodeFixer agent configured")
            context.status = "failed"
            return

        # Phase 1: 记忆检索
        self._phase_memory_retrieve(context)

        # Phase 2: CodeFixer 执行
        logger.info(f"[Orchestrator] Executing CodeFixer for task {context.task_id}")

        try:
            result = self.codefixer_agent.run(context)
            self._stats["codefixer_calls"] += 1

            # 提取 CodeFixer 统计
            if isinstance(result, dict):
                self._stats["small_model_calls"] += result.get("small_model_calls", 0)
                self._stats["large_model_calls"] += result.get("large_model_calls", 0)
                self._stats["sandbox_runs"] += result.get("sandbox_runs", 0)

            # 保存 FixResult
            fix_result = result.get("fix_result")
            context._codefixer_result = fix_result

            if result.get("status") == "ok":
                logger.info(
                    f"[Orchestrator] CodeFixer done: "
                    f"success={result.get('success')}, "
                    f"status={result.get('status')}, "
                    f"rounds={result.get('total_rounds')}, "
                    f"large_took_over={result.get('large_model_took_over')}, "
                    f"code_len={len(result.get('final_code', ''))}"
                )

                # 根据结果决定状态
                if result.get("success"):
                    context.status = "done"
                    context.solver_output = {
                        "fixed_code": result.get("final_code", ""),
                        "quality_score": result.get("quality_score", 0.0),
                    }
                    self._phase_memory_write(context)
                else:
                    context.status = "failed"
                    context._error = result.get("error", "")
                    # 失败也写入记忆
                    self._phase_memory_write(context)
            else:
                logger.warning(f"[Orchestrator] CodeFixer returned: {result.get('error')}")
                context.status = "failed"
                context._error = result.get("error", "")

        except Exception as e:
            logger.error(f"[Orchestrator] CodeFixer exception: {e}")
            context.status = "failed"
            context._error = str(e)

    # ==================== 任务执行流程 ====================

    def _execute_task(self, context: SharedContext):
        """执行任务主流程（带循环检测 + 暂停检查）"""
        # Phase 1: 记忆检索（每轮只做一次）
        self._phase_memory_retrieve(context)

        # 记录本轮 orchestrator 的入口
        context.record_step("orchestrator", "task_start", context.task_id)

        # 循环重试
        while context.current_round < self.max_rounds:
            # ---- P0-2: 检查暂停 ----
            if self._is_paused:
                logger.info(f"[Orchestrator] Task {context.task_id} is paused, exiting loop")
                self._handle_suspended(context, reason="paused externally")
                return

            context.current_round += 1
            context.status = f"round_{context.current_round}"

            # 记录 round 进入
            context.record_step("orchestrator", f"round_{context.current_round}_start", "")

            # ---- P0-1: 注册本轮 solver step ----
            solve_step_id = None
            try:
                solve_step = self._state_manager.add_step(
                    name=f"solve_round_{context.current_round}",
                    tool="SolverAgent",
                    input_snapshot={
                        "round": context.current_round,
                        "buggy_code_len": len(context.buggy_code),
                    },
                )
                solve_step_id = solve_step.step_id
                self._stats["state_steps"] += 1
            except Exception as e:
                logger.debug(f"[Orchestrator] add_step solve failed: {e}")

            # Phase 2: Solver 生成
            solve_t0 = time.time()
            self._phase_solve(context)
            solve_ms = (time.time() - solve_t0) * 1000

            # 标记 solver step 结果
            if solve_step_id is not None:
                if context.solver_output and context.solver_output.get("fixed_code"):
                    self._state_manager.complete_step(
                        solve_step_id,
                        {"code_len": len(context.solver_output.get("fixed_code", ""))},
                        duration_ms=solve_ms,
                    )
                else:
                    err = getattr(context, "_error", "solver produced no output")
                    # P0-1: StateManager.should_retry() 判断
                    can_retry = self._state_manager.should_retry(solve_step_id)
                    self._state_manager.fail_step(solve_step_id, err, can_retry=can_retry)
                    if not can_retry:
                        context.status = "failed"
                        context._error = f"solver max retries reached: {err}"
                        self._phase_memory_write(context)
                        return

            # ---- P0-1: 注册 reviewer step ----
            review_step_id = None
            try:
                review_step = self._state_manager.add_step(
                    name=f"review_round_{context.current_round}",
                    tool="ReviewerAgent",
                    input_snapshot={
                        "round": context.current_round,
                        "solver_code_len": len(
                            (context.solver_output or {}).get("fixed_code", "")
                        ),
                    },
                )
                review_step_id = review_step.step_id
                self._stats["state_steps"] += 1
            except Exception as e:
                logger.debug(f"[Orchestrator] add_step review failed: {e}")

            # Phase 3: Reviewer 审查
            review_t0 = time.time()
            self._phase_review(context)
            review_ms = (time.time() - review_t0) * 1000

            # P1-2: 高风险修复需要人工审批
            self._maybe_request_human_approval(context)

            # 标记 reviewer step 结果
            if review_step_id is not None:
                reviewer_out = context.reviewer_output or {}
                if reviewer_out.get("outcome") == "success":
                    self._state_manager.complete_step(
                        review_step_id,
                        {"quality_score": reviewer_out.get("quality_score", 0.0)},
                        duration_ms=review_ms,
                    )
                else:
                    err = (
                        reviewer_out.get("compile_error")
                        or reviewer_out.get("test_error")
                        or f"outcome={reviewer_out.get('outcome', 'failed')}"
                    )
                    can_retry = self._state_manager.should_retry(review_step_id)
                    self._state_manager.fail_step(review_step_id, err, can_retry=can_retry)
                    if not can_retry:
                        context.status = "failed"
                        context._error = f"reviewer max retries reached: {err}"
                        self._phase_memory_write(context)
                        return

            # 记录本轮有效结果（用于 stall 时回退）
            if context.solver_output or context.reviewer_output:
                self._last_valid_result = {
                    "code": context.solver_output.get("fixed_code", "") if context.solver_output else "",
                    "quality": context.reviewer_output.get("quality_score", 0.0) if context.reviewer_output else 0.0,
                    "round": context.current_round,
                }

            # 判断是否继续
            reviewer_out = context.reviewer_output or {}
            outcome = reviewer_out.get("outcome", "failed")

            if outcome == "success":
                context.status = "done"
                self._phase_memory_write(context)
                return

            # ---- 循环检测（每轮失败后执行）----
            cycle_result = self._cycle_detector.detect(context, context.current_round)
            if cycle_result.is_stuck:
                self._handle_stuck(context, cycle_result)
                return

            # 失败：记录到 Memory Agent
            if self.memory_agent:
                failure_reason = (
                    reviewer_out.get("compile_error") or
                    reviewer_out.get("test_error") or
                    f"Review outcome: {outcome}"
                )
                try:
                    self.memory_agent.record_failure(context, failure_reason)
                except Exception:
                    pass

            # 达到最大轮数
            if context.current_round >= self.max_rounds:
                context.status = "failed"
                self._phase_memory_write(context)
                return

        context.status = "failed"

    def _handle_suspended(self, context: SharedContext, reason: str = ""):
        """
        处理任务被挂起的情况（P0-2）：
        1. 更新 context.status = SUSPENDED
        2. 设置 suspended_reason / suspended_at
        3. 写入 SessionManager checkpoint
        4. 等待 pause_event（外部 resume 后继续）
        """
        import threading
        context.status = TaskPhase.SUSPENDED.value
        context.suspended_reason = reason or "manual pause"
        context.suspended_at = time.time()
        context.checkpoint_id = f"{context.task_id}_{int(context.suspended_at)}"

        # 保存 checkpoint 到 SessionManager
        try:
            self.session_manager.save_checkpoint(
                session_id=context.task_id,
                iteration=context.current_round,
                state={
                    "task_id": context.task_id,
                    "status": context.status,
                    "current_round": context.current_round,
                    "solver_output": context.solver_output,
                    "reviewer_output": context.reviewer_output,
                    "memory_output": context.memory_output,
                    "suspended_reason": context.suspended_reason,
                    "suspended_at": context.suspended_at,
                    "trajectory_tail": context.trajectory[-20:],
                    "state_manager_json": (
                        self._state_manager.to_json() if self._state_manager else ""
                    ),
                },
                metadata={
                    "checkpoint_id": context.checkpoint_id,
                    "phase": context.status,
                },
            )
        except Exception as e:
            logger.warning(f"[Orchestrator] save_checkpoint failed: {e}")

        self._stats["suspend_count"] += 1
        context.trajectory.append({
            "agent": "orchestrator",
            "action": "suspended",
            "reason": context.suspended_reason,
            "checkpoint_id": context.checkpoint_id,
            "round": context.current_round,
            "timestamp": time.time(),
        })

        logger.info(
            f"[Orchestrator] Task {context.task_id} SUSPENDED "
            f"(reason={context.suspended_reason}, checkpoint={context.checkpoint_id})"
        )

        # 阻塞等待 resume（外部调用 pause() 触发、resume() 释放）
        self._pause_event.wait()

    def _handle_stuck(self, context: SharedContext, cycle_result: CycleDetectionResult):
        """
        处理循环 / stall 情况：
        1. 询问人工介入
        2. 人工有修复 → 用人工代码验证
        3. 无人工介入 → 回退到上一轮有效结果
        4. 无有效结果 → 失败
        5. 将 stall 写入记忆（X-pool）
        """
        context.trajectory.append({
            "agent": "orchestrator",
            "action": "cycle_detected",
            "reason": cycle_result.reason,
            "stall_rounds": cycle_result.stall_rounds,
            "suggestions": cycle_result.suggestions,
            "round": context.current_round,
            "timestamp": time.time(),
        })

        # ---- 1. 尝试人工介入 ----
        user_code, human_ok = self._human_intervention_fn(context, cycle_result)
        if human_ok and user_code:
            logger.info(f"[Orchestrator] Human intervened with {len(user_code)} chars of code")
            context.trajectory.append({
                "agent": "human",
                "action": "manual_fix",
                "code_len": len(user_code),
                "round": context.current_round,
                "timestamp": time.time(),
            })
            # 用人工代码替换 solver_output，触发一次审查验证
            context.solver_output = {"fixed_code": user_code}
            self._phase_review(context)

            reviewer_out = context.reviewer_output or {}
            if reviewer_out.get("outcome") == "success":
                context.status = "done"
                logger.info("[Orchestrator] Human fix passed review!")
            else:
                context.status = "done"  # 人工确认了就结束，不再反复
                logger.warning("[Orchestrator] Human fix did not pass review, but accepted as-is")

            self._phase_memory_write(context)
            return

        logger.info("[Orchestrator] No human intervention, falling back")

        # ---- 2. 无人工介入 → 回退策略 ----
        # P0-02 fix: stall 回退后不再直接标记 done，
        # 必须追加一次 Reviewer 验证，消除「假成功」风险。
        if self._last_valid_result:
            logger.warning(
                f"[Orchestrator] Stall: {cycle_result.reason}. "
                f"Rolling back to round {self._last_valid_result['round']} "
                f"(quality={self._last_valid_result['quality']:.2f}). "
                f"Forcing reviewer verification before marking done."
            )
            # 回退：复用上一轮质量最高的代码
            context.solver_output = {"fixed_code": self._last_valid_result["code"]}
            # 重置状态，不直接 done——等待 Reviewer 验证
            context.status = "stall_fallback"

            # 追加一次 reviewer 验证轮次（强制，不占 round 配额）
            context._stall_verification_round = True
            try:
                self._phase_review(context)
            finally:
                context._stall_verification_round = False

            # Reviewer 验证通过才标记 done；否则交给主循环决定是否继续
            review_outcome = None
            if context.reviewer_output:
                review_outcome = context.reviewer_output.get("outcome")
            if review_outcome == "success":
                logger.info(
                    f"[Orchestrator] Stall fallback verified by Reviewer: marking done"
                )
                context.status = "done"
            else:
                logger.warning(
                    f"[Orchestrator] Stall fallback rejected by Reviewer "
                    f"(outcome={review_outcome}), falling back to failed"
                )
                context.status = "failed"
        else:
            logger.error(f"[Orchestrator] Stall with no fallback: {cycle_result.reason}")
            context.status = "failed"

        # 3. 写入 X-pool
        context._cycle_stall_reason = cycle_result.reason
        context._cycle_suggestions = cycle_result.suggestions

        if self.memory_agent:
            try:
                self.memory_agent.record_failure(
                    context,
                    f"[STALL] {cycle_result.reason}"
                )
            except Exception:
                pass

        self._phase_memory_write(context)

    # ==================== Phase 1: 记忆检索 ====================

    def _phase_memory_retrieve(self, context: SharedContext):
        """Memory Agent 检索相关记忆"""
        if self.memory_agent is None:
            return

        logger.info(f"[Orchestrator] Round 0: Memory retrieve for task {context.task_id}")

        # P0-1: 注册 memory retrieve step
        step_id = None
        try:
            step = self._state_manager.add_step(
                name="memory_retrieve",
                tool="MemoryAgent",
                input_snapshot={"task_id": context.task_id, "language": context.language},
            )
            step_id = step.step_id
            self._stats["state_steps"] += 1
        except Exception:
            pass

        t0 = time.time()
        _mem_span = None
        if self.tracer:
            _mem_span = self.tracer.start_span(
                "memory.retrieve",
                {"task_id": context.task_id, "round": context.current_round}
            )
        try:
            result = self.memory_agent.run(context)
            if result.get("status") == "ok":
                self._stats["memory_retrievals"] += 1
                logger.info(
                    f"[Orchestrator] Memory retrieved in {result.get('retrieval_time_ms', 0):.0f}ms"
                )
                if step_id is not None:
                    self._state_manager.complete_step(
                        step_id, {"retrievals": 1}, duration_ms=(time.time() - t0) * 1000
                    )
            else:
                if step_id is not None:
                    self._state_manager.fail_step(
                        step_id,
                        result.get("error", "memory retrieve returned non-ok"),
                        can_retry=False,
                    )
        except Exception as e:
            logger.warning(f"[Orchestrator] Memory retrieve failed: {e}")
            if step_id is not None:
                self._state_manager.fail_step(str(e), str(e), can_retry=False)
        finally:
            if self.tracer and _mem_span:
                _mem_span.set_attribute("duration_ms", (time.time() - t0) * 1000)
                self.tracer.end_span(_mem_span)

        # ---- Globex-inspired Cache Breakpoint：按 token 数触发压缩（非按步数）----
        # Globex 核心设计：按 token 数触发压缩，10+ 轮对话 token 不超 30k，命中率 80%
        # 我们升级为：trajectory_tokens > 阈值 时触发，并附带结构化摘要标记
        try:
            from memory.context_compressor import trajectory_tokens
            trajectory = getattr(context, "trajectory", None) or []
            current_tokens = trajectory_tokens(trajectory)
            # 触发阈值：15000 tokens（约 10 步 CoT），留 30% buffer
            token_budget = self.context_compressor.token_budget
            compress_threshold = int(token_budget * 0.47)  # ~15000 for default 32000 budget

            if current_tokens > compress_threshold:
                compressed = self.context_compressor.compress(
                    trajectory=trajectory,
                    llm_summarize_fn=None,
                    token_budget=token_budget,
                )
                context.trajectory = compressed
                if context.memory_output is None:
                    context.memory_output = {}
                context.memory_output["compressed_trajectory"] = compressed
                context.memory_output["compress_stats"] = {
                    "triggered_by": "token_budget",
                    "before_tokens": current_tokens,
                    "before_steps": len(trajectory),
                    "after_steps": len(compressed),
                    "compress_threshold": compress_threshold,
                }
                logger.info(
                    f"[Orchestrator] Cache breakpoint: "
                    f"{len(trajectory)} steps ({current_tokens} tokens) -> "
                    f"{len(compressed)} steps, threshold={compress_threshold}"
                )
        except Exception as e:
            logger.debug(f"[Orchestrator] trajectory compress skipped: {e}")

    # ==================== Phase 2: Solver 生成 ====================

    def _phase_solve(self, context: SharedContext):
        """Solver Agent 生成修复代码"""
        if self.solver_agent is None:
            logger.error("[Orchestrator] No SolverAgent configured")
            context.status = "failed"
            return

        logger.info(
            f"[Orchestrator] Round {context.current_round}: "
            f"Solver generating (reviewer outcome: "
            f"{(context.reviewer_output or {}).get('outcome', 'init')})"
        )

        # P1-3: 检查 reviewer_output 是否携带 callgraph_suggestion。
        # 重试轮（current_round > 0）若存在，则下游 _build_retry_prompt
        # 会读取该字段并追加到 user_prompt 末尾。
        callgraph_suggestion = (context.reviewer_output or {}).get(
            "callgraph_suggestion", ""
        )
        if context.current_round > 0 and callgraph_suggestion:
            logger.info(
                f"[Orchestrator] Injecting callgraph_suggestion "
                f"into solver retry prompt "
                f"(len={len(callgraph_suggestion)})"
            )

        # P2-1: 调用链影响分析——在交给小模型之前，分析这次修改会影响到哪些调用者
        # 仅在首轮且 impact_analyzer 可用时执行；重试轮已有 caller_context
        if context.current_round == 1 and _IMPACT_ANALYZER_AVAILABLE:
            self._maybe_run_impact_analysis(context)

        # P3-1: Agent 安全护栏——交给 LLM 前先扫一遍（防御 OWASP ASI01）
        # 检测 user_input 和 memory_output 中的 prompt injection，
        # 命中风险阈值则直接拒绝 + 写审计 + 触发审批。
        if self.security is not None:
            try:
                user_text = (context.bug_description or "") + "\n" + (context.error_message or "")
                mem_text = ""
                if context.memory_output:
                    for piece in (context.memory_output.get("reflections") or [])[:3]:
                        mem_text += str(piece) + "\n"

                risk = self.security.scan_input(user_text, source="user")
                risk2 = self.security.scan_input(mem_text, source="memory")
                if (risk.blocked or risk2.blocked):
                    blocked_src = "user" if risk.blocked else "memory"
                    blocked_score = max(risk.risk_score, risk2.risk_score)
                    logger.warning(
                        f"[Orchestrator] Prompt injection blocked from {blocked_src} "
                        f"(score={blocked_score:.2f})"
                    )
                    context._error = f"security_block: prompt injection detected in {blocked_src}"
                    context.status = "failed"
                    # 写入哈希链审计（绕过 bundle，用更精确的 event_type）
                    try:
                        from src.core.security.audit_log import AuditEventType
                        self.security.audit_log.record(
                            event_type=AuditEventType.INJECTION_DETECTED,
                            actor="orchestrator",
                            action="block_prompt_injection",
                            payload={
                                "source": blocked_src,
                                "round": context.current_round,
                                "risk_score": float(blocked_score),
                                "attack_type": str(
                                    risk.attack_type.value if risk.blocked else risk2.attack_type.value
                                ),
                            },
                        )
                    except Exception as ae:
                        logger.debug(f"[Orchestrator] audit write skipped: {ae}")
                    return
            except Exception as e:
                # 安全模块故障不能阻塞主流程，降级放行
                logger.debug(f"[Orchestrator] security.scan_input skipped: {e}")

        _solve_span = None
        if self.tracer:
            _solve_span = self.tracer.start_span(
                "solver.generate",
                {"task_id": context.task_id, "round": context.current_round, "model": ""}
            )

        # P0-03: safe_call 包装 solver 调用，带重试 + 熔断
        # - 重试：3次，指数退避+抖动，不可重试异常（ValueError 等）直接跳过重试
        # - 熔断：5次失败 OPEN，冷却30s，半开时放1个试探
        # - fallback_fn=None：solver 失败不 fallback（由 orchestrator 主循环处理）
        _call_result: Optional[SafeCallResult] = None
        if _RESILIENCE_AVAILABLE:
            _call_result = safe_call(
                fn=self.solver_agent.run,
                args=(context,),
                fallback_fn=None,
                retry_policy=make_solver_retry_policy(),
                circuit_breaker=self._solver_circuit_breaker,
                model_name="solver",
                log_prefix="[Orchestrator]",
                extra_retryable=_OLLAMA_ERRORS,
            )
            if _call_result.circuit_breaker_state == "open":
                logger.warning(
                    f"[Orchestrator] Solver circuit breaker OPEN "
                    f"(cooldown={self._solver_circuit_breaker.recovery_timeout}s), "
                    f"proceeding without solver for this round"
                )

        try:
            # 有 resilience 层：用 safe_call 结果；无 resilience：降级到直接调用
            if _RESILIENCE_AVAILABLE and _call_result is not None:
                result = _call_result.data if _call_result.ok else {
                    "status": "error",
                    "error": str(_call_result.error),
                    "circuit_open": _call_result.circuit_breaker_state == "open",
                    "retry_count": _call_result.retry_count,
                }
            else:
                result = self.solver_agent.run(context)

            self._stats["solver_calls"] += 1

            if result.get("status") == "ok":
                logger.info(
                    f"[Orchestrator] Solver done: "
                    f"model={result.get('model_used', '?')}, "
                    f"code_len={len(result.get('fixed_code', ''))}"
                )
                # 量化指标（改进 B）：汇总 token 消耗
                token_stats = result.get("token_stats", {})
                if token_stats:
                    self.record_token_usage(
                        prompt_tokens=token_stats.get("prompt_tokens", 0),
                        completion_tokens=token_stats.get("completion_tokens", 0),
                        model_name=token_stats.get("model", "small"),
                    )
                    if self.tracer:
                        self.tracer.record_tokens(
                            task_id=context.task_id,
                            prompt_tokens=token_stats.get("prompt_tokens", 0),
                            completion_tokens=token_stats.get("completion_tokens", 0),
                            model=token_stats.get("model", "small"),
                        )
                # 显式记录 solve 结果（确保 trajectory 完整）
                context.record_step(
                    "orchestrator",
                    f"solve_round_{context.current_round}",
                    {
                        "model": result.get("model_used"),
                        "code_len": len(result.get("fixed_code", "")),
                        "status": "ok",
                    },
                )
            else:
                logger.warning(
                    f"[Orchestrator] Solver returned: {result.get('error')}"
                    + (f" (retry={_call_result.retry_count})" if _call_result else "")
                )
                context.record_step(
                    "orchestrator",
                    f"solve_round_{context.current_round}_failed",
                    result.get("error"),
                )
        except Exception as e:
            logger.error(f"[Orchestrator] Solver exception: {e}")
            context.record_step("orchestrator", "solve_exception", str(e))
        finally:
            if self.tracer and _solve_span:
                _solve_span.set_attribute("model", result.get("model_used", "") if result else "")
                _solve_span.set_attribute("code_len", len(result.get("fixed_code", "")) if result and result.get("status") == "ok" else 0)
                self.tracer.end_span(_solve_span)

    # ==================== Phase 3: Reviewer 审查 ====================

    # 简单的函数名检测正则（仅匹配可能的 Python 标识符 + 前后有错误语境）
    _COMPILE_ERR_FUNCNAME_RE = re.compile(
        r"(?:File\s+\"[^\"]+\",\s*line\s+\d+,?\s*in\s+|"
        r"Traceback|"
        r"NameError:\s*name\s*'|"
        r"AttributeError:\s*'|"
        r"TypeError:\s*')"
        r"([A-Za-z_][A-Za-z0-9_]{2,})",
        re.IGNORECASE,
    )

    def _extract_func_name_from_error(self, error_text: str) -> Optional[str]:
        """
        从编译/测试错误文本中粗略抽取一个可疑函数名。

        仅作为启发式，不要求 100% 精确；找不到时返回 None。
        """
        if not error_text:
            return None
        match = self._COMPILE_ERR_FUNCNAME_RE.search(error_text)
        if match:
            return match.group(1)
        return None

    def _phase_review(self, context: SharedContext):
        """Reviewer Agent 审查修复代码"""
        if self.reviewer_agent is None:
            logger.error("[Orchestrator] No ReviewerAgent configured")
            return

        logger.info(
            f"[Orchestrator] Round {context.current_round}: "
            f"Reviewer reviewing"
        )

        _review_span = None
        if self.tracer:
            _review_span = self.tracer.start_span(
                "reviewer.validate",
                {"task_id": context.task_id, "round": context.current_round}
            )

        # P0-03: safe_call 包装 reviewer 调用，带重试 + 熔断
        _call_result: Optional[SafeCallResult] = None
        if _RESILIENCE_AVAILABLE:
            _call_result = safe_call(
                fn=self.reviewer_agent.run,
                args=(context,),
                fallback_fn=None,
                retry_policy=make_reviewer_retry_policy(),
                circuit_breaker=self._reviewer_circuit_breaker,
                model_name="reviewer",
                log_prefix="[Orchestrator]",
                extra_retryable=_OLLAMA_ERRORS,
            )

        try:
            # 有 resilience 层：用 safe_call 结果；无 resilience：降级到直接调用
            if _RESILIENCE_AVAILABLE and _call_result is not None:
                result = _call_result.data if _call_result.ok else {
                    "status": "error",
                    "error": str(_call_result.error),
                    "retry_count": _call_result.retry_count,
                }
            else:
                result = self.reviewer_agent.run(context)
            self._stats["reviewer_calls"] += 1

            if result.get("status") == "ok":
                review_result = result.get("review_result")
                logger.info(
                    f"[Orchestrator] Review done: "
                    f"outcome={review_result.outcome}, "
                    f"quality={review_result.quality_score:.2f}, "
                    f"ruff={review_result.ruff_passed}, "
                    f"nudge={review_result.nudge_triggered}, "
                    f"time={review_result.review_time_ms:.0f}ms"
                )
                # 显式记录 review 结果（确保 trajectory 完整）
                context.record_step(
                    "orchestrator",
                    f"review_round_{context.current_round}",
                    {
                        "outcome": review_result.outcome,
                        "quality_score": review_result.quality_score,
                        "nudge_triggered": review_result.nudge_triggered,
                    },
                )

                # P1-3: 编译失败时，调用 CallGraphTraceTool 溯源
                self._maybe_run_callgraph_trace(context)

                # P2-2: 修复后回归影响验证——检查小模型修改是否破坏了调用者
                self._maybe_run_postfix_regression(context)

                # P2-1: Reviewer 失败时自动触发影响分析
                # 将分析结果注入 callgraph_suggestion，供下一轮 Solver 重试时读取
                if review_result.outcome != "success":
                    self._maybe_run_impact_on_review_fail(context)
            else:
                logger.warning(
                    f"[Orchestrator] Reviewer returned: {result.get('error')}"
                    + (f" (retry={_call_result.retry_count})" if _call_result else "")
                )
                context.record_step(
                    "orchestrator",
                    f"review_round_{context.current_round}_failed",
                    result.get("error"),
                )
        except Exception as e:
            logger.error(f"[Orchestrator] Reviewer exception: {e}")
            context.record_step("orchestrator", "review_exception", str(e))
        finally:
            if self.tracer and _review_span:
                outcome = (result.get("review_result").outcome if result and result.get("status") == "ok" and result.get("review_result") else "unknown")
                _review_span.set_attribute("outcome", outcome)
                if result and result.get("status") == "ok" and result.get("review_result"):
                    _review_span.set_attribute("quality_score", result["review_result"].quality_score)
                self.tracer.end_span(_review_span)

    def _maybe_run_callgraph_trace(self, context: SharedContext) -> None:
        """
        P1-3: 当 Reviewer 检测到编译/测试错误且包含可疑函数名时，
        使用 CallGraphTraceTool 反向追踪调用链，并将结果写入
        context.reviewer_output["callgraph_suggestion"]。

        仅当 tool_registry 与 reviewer_output 可用时执行；
        任何异常都被吞掉以保证主流程稳定。
        """
        if self.tool_registry is None:
            return
        if context.reviewer_output is None:
            return

        # 优先看 compile_error；缺失则回退到 test_error
        err_text = (
            context.reviewer_output.get("compile_error")
            or context.reviewer_output.get("test_error")
            or ""
        )
        if not err_text:
            return

        func_name = self._extract_func_name_from_error(err_text)
        if not func_name:
            return

        try:
            tool = self.tool_registry.get("callgraph_trace")
            if tool is None:
                return
            invocation = self.tool_registry.execute(
                "callgraph_trace", {"func_name": func_name, "max_depth": 3})
            if not invocation.success:
                logger.debug("callgraph_trace failed: %s", invocation.error)
                return
            trace_result = invocation.result
            suggestion = trace_result.get("suggestion") or ""
            if suggestion:
                context.reviewer_output["callgraph_suggestion"] = suggestion
                logger.info(
                    f"[Orchestrator] CallGraph trace attached "
                    f"(func={func_name}, suggestion_len={len(suggestion)})"
                )
        except Exception as e:
            # 溯源失败不能阻塞主流程
            logger.debug(f"[Orchestrator] callgraph_trace failed: {e}")

    def _maybe_run_impact_analysis(self, context: SharedContext) -> None:
        """
        P2-1: 在 _phase_solve 开始处、交给小模型之前，调用 ImpactAnalyzer
        分析这次修改会影响到哪些调用者，把影响提示注入 context。

        影响提示格式：
          "⚠️ 下游影响警告：
           - 该函数被 N 个调用者依赖
           - 高风险：...
           - 调用链深度 > 3 请特别小心
           - 修改时请勿改变接口"

        写入 context.impact_analysis（字典），SolverAgent 的 prompt 构建函数读取并追加。
        """
        if not _IMPACT_ANALYZER_AVAILABLE:
            return

        # 从 context 中提取目标函数信息
        # 优先从 bug_description 里提取函数名（格式："function XXX in file YYY"）
        target_func = ""
        target_file = ""

        # 启发式：从 buggy_code 首行或 bug_description 提取函数名
        code_lines = (context.buggy_code or "").split("\n")
        for line in code_lines[:20]:
            # 匹配 "def function_name" 或 "async def function_name"
            m = __import__("re").search(r"(?:async\s+)?def\s+(\w+)", line)
            if m:
                target_func = m.group(1)
                break

        if not target_func:
            # 从 bug_description 提取（格式："process_data in src/api.py"）
            desc_m = __import__("re").search(
                r"(\w+)\s+in\s+([^\s,]+)", context.bug_description or ""
            )
            if desc_m:
                target_func = desc_m.group(1)
                target_file = desc_m.group(2)

        if not target_func:
            return

        try:
            # 懒加载：只初始化一次
            if self.impact_analyzer is None:
                # 从 context 提取 repo_path（如果有）
                repo_path = getattr(context, "repo_path", ".") or "."
                self.impact_analyzer = ImpactAnalyzer(repo_path)

            report = self.impact_analyzer.analyze_impact(target_func, target_file)
            context.impact_analysis = report.to_dict()

            hint = report.to_context_hint()
            if hint:
                # 注入到 solver context 的 special_hints（SolverAgent prompt 构建时读取）
                if not hasattr(context, "special_hints"):
                    context.special_hints = []
                if hint not in context.special_hints:
                    context.special_hints.append(hint)

                logger.info(
                    f"[Orchestrator] Impact analysis attached "
                    f"(func={target_func}, callers={len(report.callers)}, "
                    f"depth={report.call_chain_depth}, hint_len={len(hint)})"
                )
        except Exception as e:
            logger.debug(f"[Orchestrator] impact_analysis failed: {e}")

    def _maybe_run_impact_on_review_fail(self, context: SharedContext) -> None:
        """
        P2-1: 当 Reviewer 审查失败时，自动触发影响分析。
        将分析结果写入 context.reviewer_output["callgraph_suggestion"]，
        供下一轮 Solver 重试时读取。

        仅当 reviewer_outcome != "success" 且 impact_analyzer 可用时执行。
        任意异常吞掉，不阻塞主流程。
        """
        if not _IMPACT_ANALYZER_AVAILABLE:
            return

        reviewer_out = context.reviewer_output
        if reviewer_out is None:
            return

        # 从 Reviewer 的错误信息中提取目标函数名
        err_text = (
            reviewer_out.get("compile_error") or
            reviewer_out.get("test_error") or
            ""
        )
        if not err_text:
            return

        func_name = self._extract_func_name_from_error(err_text)
        if not func_name:
            # 兜底：从 buggy_code 提取第一个 def
            code_lines = (context.buggy_code or "").split("\n")
            for line in code_lines[:20]:
                m = __import__("re").search(r"(?:async\s+)?def\s+(\w+)", line)
                if m:
                    func_name = m.group(1)
                    break

        if not func_name:
            return

        try:
            if self.impact_analyzer is None:
                repo_path = getattr(context, "repo_path", ".") or "."
                self.impact_analyzer = ImpactAnalyzer(repo_path)

            report = self.impact_analyzer.analyze_impact(func_name, "")
            hint = report.to_context_hint()
            if hint:
                reviewer_out["callgraph_suggestion"] = (
                    reviewer_out.get("callgraph_suggestion", "") + "\n" + hint
                )
                logger.info(
                    f"[Orchestrator] Impact analysis on review fail attached "
                    f"(func={func_name}, callers={len(report.callers)}, "
                    f"depth={report.call_chain_depth})"
                )
        except Exception as e:
            logger.debug(f"[Orchestrator] impact_on_review_fail failed: {e}")

    # ==================== Phase 4: 记忆写入 ====================

    def _phase_memory_write(self, context: SharedContext):
        """任务结束后，Memory Agent 写入记忆并同步到共享存储层"""
        if not self.enable_memory_write or self.memory_agent is None:
            return

        if context.reviewer_output is None:
            return

        quality_score = context.reviewer_output.get("quality_score", 0.0)

        _mem_write_span = None
        if self.tracer:
            _mem_write_span = self.tracer.start_span(
                "memory.write",
                {"task_id": context.task_id, "quality_score": quality_score}
            )

        try:
            self.memory_agent.write_to_pool(context, quality_score)
            self._stats["memory_writes"] += 1

            # 尝试提取 SOP
            skill = self.memory_agent.extract_skill(context)
            if skill:
                self.memory_agent.l3_skills.append(skill)
                logger.info(f"[Orchestrator] Skill extracted: {skill.get('bug_type')}")

            # ---- 去中心化记忆同步：发布到共享存储层 ----
            if hasattr(self.memory_agent, "dual_pool"):
                piece = self.memory_agent.dual_pool.e_pool  # 本地写入后取最新碎片
                # 发布到共享存储供其他 Agent 拉取
                pool_type = "E" if context.status == "done" else "X"
                if hasattr(piece, "to_dict"):
                    shared_piece = piece.to_dict()
                else:
                    shared_piece = dict(piece)
                self._shared_memory.publish(shared_piece, pool=pool_type)
                logger.debug(
                    f"[Orchestrator] Published memory piece to shared storage (pool={pool_type})"
                )

            logger.info(
                f"[Orchestrator] Memory written: quality={quality_score:.2f}, "
                f"outcome={context.reviewer_output.get('outcome')}"
            )
        except Exception as e:
            logger.warning(f"[Orchestrator] Memory write failed: {e}")
        finally:
            if self.tracer and _mem_write_span:
                self.tracer.end_span(_mem_write_span)

    # ==================== 初始化 ====================

    def _init_context(
        self,
        task_id: str,
        buggy_code: str,
        bug_description: str,
        error_message: str,
        language: str,
        test_cases: List[Dict],
    ) -> SharedContext:
        """初始化 SharedContext"""
        context = SharedContext(
            task_id=task_id,
            buggy_code=buggy_code,
            bug_description=bug_description,
            error_message=error_message,
            language=language,
            test_cases=test_cases,
        )
        context.status = "init"
        logger.info(f"[Orchestrator] Task {task_id} initialized, code len={len(buggy_code)}")
        return context

    # ==================== P0-2: 暂停/恢复（公开 API） ====================

    def pause(self) -> None:
        """
        外部暂停信号：触发正在执行的 run() 在下一轮 while 检查点退出循环并 SUSPEND。

        用法（异步场景）：
          orchestrator.pause()    # 后台线程调用，置位暂停标志
          ... run() 将在下个 round 边界被挂起 ...
          orchestrator.resume()   # 解除阻塞，run() 继续
        """
        self._is_paused = True
        self._pause_event.clear()
        logger.info(f"[Orchestrator] pause() requested (is_paused={self._is_paused})")

    def resume(self) -> None:
        """
        恢复被暂停的任务。释放 _pause_event 让 _handle_suspended 返回。
        """
        self._is_paused = False
        self._pause_event.set()
        self._stats["resume_count"] += 1
        logger.info(f"[Orchestrator] resume() called (is_paused={self._is_paused})")

    def suspend_task(self, context: SharedContext, reason: str = "") -> str:
        """
        主动挂起当前任务并保存 checkpoint。

        Args:
            context: 共享上下文
            reason:  暂停原因（如"等待人工审批"）

        Returns:
            checkpoint_id
        """
        self._handle_suspended(context, reason=reason or "manual suspend")
        return context.checkpoint_id

    def resume_task(self, task_id: str) -> Optional[Dict]:
        """
        从 checkpoint 恢复任务状态。

        Returns:
            恢复的状态字典（含 current_round / solver_output / reviewer_output 等），
            供调用方基于此重建 SharedContext 后再次调用 run()。
        """
        if not self.session_manager.has_incomplete_session(task_id):
            logger.warning(f"[Orchestrator] No checkpoint found for task {task_id}")
            return None

        ckpt = self.session_manager.load_checkpoint(task_id)
        if ckpt is None:
            return None

        logger.info(
            f"[Orchestrator] Resuming task {task_id} "
            f"(iteration={ckpt.get('iteration')}, status={ckpt.get('state', {}).get('status')})"
        )
        self._stats["resume_count"] += 1
        return ckpt.get("state", {})

    def _should_suspend(self, context: SharedContext) -> bool:
        """
        判断当前是否应该暂停：
          1. 外部 pause() 被调用
          2. 长时间无进展（trajectory 最后一条距今超过 idle_suspend_seconds）
          3. 内存压力（trajectory 过长）
        """
        if self._is_paused:
            return True

        if not context.trajectory:
            return False

        # 长时间无进展
        try:
            last_ts = context.trajectory[-1].get("timestamp", time.time())
            idle = time.time() - float(last_ts)
            if idle > self._idle_suspend_seconds:
                logger.info(
                    f"[Orchestrator] idle {idle:.1f}s > {self._idle_suspend_seconds}s, "
                    f"recommend suspend"
                )
                return True
        except Exception:
            pass

        # 轨迹过长（> 1000 条）
        if len(context.trajectory) > 1000:
            logger.info("[Orchestrator] trajectory too long, recommend suspend")
            return True

        return False

    # ==================== P1-2: 人工审批（A2A） ====================

    def _maybe_request_human_approval(self, context: SharedContext) -> None:
        """
        高风险修复 → 通过 A2A 路由发送审批请求给 human。
        如 human agent 未注册，则降级为同步等待 CLI 介入。
        """
        if not self._is_high_risk_fix(context):
            return

        # 构造审批请求
        approval_msg = AgentMessage(
            sender="orchestrator",
            recipient="human",
            content={
                "action": "approval_request",
                "task_id": context.task_id,
                "round": context.current_round,
                "diff_summary": self._summarize_diff(context),
                "reviewer_outcome": (context.reviewer_output or {}).get("outcome"),
                "quality_score": (context.reviewer_output or {}).get("quality_score", 0.0),
            },
            msg_type=MessageType.REQUEST,
            related_task_id=context.task_id,
        )

        response = self.a2a_router.route(approval_msg, context)
        self._stats["a2a_routes"] += 1

        if response is None:
            logger.info("[Orchestrator] human approval not available, fallback to CLI")
            return

        approved = response.content.get("approved", False) if response.content else False
        if approved:
            logger.info("[Orchestrator] Human approved the fix via A2A")
            if response.content.get("fixed_code"):
                context.solver_output = {
                    "fixed_code": response.content["fixed_code"],
                    "human_approved": True,
                }
        else:
            logger.warning("[Orchestrator] Human REJECTED the fix via A2A, suspending")
            context._error = "human_rejected"
            self._handle_suspended(context, reason="waiting for human approval after rejection")

    @staticmethod
    def _is_high_risk_fix(context: SharedContext) -> bool:
        """判断是否是高风险修复（需要人工审批）"""
        reviewer_out = context.reviewer_output or {}
        # 条件1: 审查触发 Nudge（提示潜在风险）
        if reviewer_out.get("nudge_triggered"):
            return True
        # 条件2: 触发了敏感模块（heuristic: 文件名包含 auth/security/payment/crypto）
        buggy = (context.buggy_code or "").lower()
        risky_keywords = ["auth", "security", "payment", "crypto", "token", "password", "secret"]
        if any(k in buggy for k in risky_keywords):
            return True
        # 条件3: 修复 diff 超过阈值（修复了 30% 以上代码）
        if context.solver_output and context.buggy_code:
            new_code = context.solver_output.get("fixed_code", "")
            if new_code and abs(len(new_code) - len(context.buggy_code)) > 0.3 * max(
                len(context.buggy_code), 1
            ):
                return True
        return False

    @staticmethod
    def _summarize_diff(context: SharedContext) -> str:
        """简化的 diff 摘要"""
        if not context.solver_output:
            return ""
        new_code = context.solver_output.get("fixed_code", "")
        old_len = len(context.buggy_code or "")
        new_len = len(new_code)
        return f"old_len={old_len}, new_len={new_len}, delta={new_len - old_len}"

    # ==================== 人工介入 ====================

    def _default_cli_intervention(self, context: SharedContext,
                                   cycle_result: CycleDetectionResult) -> tuple[str, bool]:
        """
        默认 CLI 人工介入：打印当前状态，等待用户粘贴修复代码。

        Returns:
            (fixed_code, success)
            - fixed_code: 用户粘贴的修复代码（空字符串=跳过人工介入）
            - success: True=用户认为修好了，False=放弃
        """
        print("\n" + "=" * 60)
        print("  [HITL] Agent Stuck — 需要人工介入")
        print("=" * 60)
        print(f"  Task: {context.task_id}")
        print(f"  原因: {cycle_result.reason}")
        print(f"  当前轮次: Round {context.current_round}")
        print(f"  建议: {cycle_result.suggestions}")
        print("-" * 60)

        if context.buggy_code:
            print(f"  [原始代码片段]\n{context.buggy_code[:300]}")
        print("-" * 60)

        if context.solver_output:
            latest_code = context.solver_output.get("fixed_code", "")
            print(f"  [最新尝试代码片段]\n{latest_code[:300]}")
        print("-" * 60)

        if cycle_result.suggestions:
            print(f"  [Agent 建议]")
            for i, s in enumerate(cycle_result.suggestions, 1):
                print(f"    {i}. {s}")
        print("=" * 60)
        print("  输入你的修复代码（直接粘贴，按 Ctrl+Z 回车结束输入）")
        print("  或直接回车跳过，由 Agent 回退到上一轮有效结果")
        print("  或输入 'skip' 放弃人工介入")
        print("=" * 60)

        import sys
        try:
            lines = []
            while True:
                line = sys.stdin.readline()
                if not line:
                    break
                lines.append(line)
                if line.startswith('\x1a'):  # Ctrl+Z
                    lines = lines[:-1]
                    break
        except KeyboardInterrupt:
            lines = []

        user_input = "".join(lines).strip()

        if user_input.lower() in ("skip", "s", "q", "exit", ""):
            return "", False

        return user_input, True

    # ==================== 统计 ====================

    def get_stats(self) -> Dict[str, int]:
        return dict(self._stats)

    def record_token_usage(
        self,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        model_name: str = "",
        cost_usd: float = 0.0,
    ) -> None:
        """
        累加 token 消耗统计（改进 B）。

        在 _phase_solve / _phase_review 中调用，记录每个 LLM 调用的用量。
        供任务结束时的 OrchestratorResult 使用，以及 LangfuseTracer 上报。
        """
        self._stats["prompt_tokens"] += prompt_tokens
        self._stats["completion_tokens"] += completion_tokens
        self._stats["total_tokens"] += prompt_tokens + completion_tokens
        self._stats["total_cost_usd"] += cost_usd
        if model_name:
            self._stats["model_name"] = model_name
