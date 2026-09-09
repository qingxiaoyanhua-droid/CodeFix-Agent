# 主流 CodeAgent A2A 通信模式调研 & 本地改造建议

> 调研日期：2026-07-19 ｜ 出处：本仓库 `src/core/` 系列文件 + 5 个外部项目
> 输出原则：每条建议必须可定位到本地文件 + 行号 + 借鉴来源

---

## 1. TL;DR

- **当前本地 A2A 设计整体合理，部分合理**：`src/core/multi_agent_orchestrator.py` 已经实现了 supervisor 模式 + 有限去中心化（`A2ARouter` + `A2A_ALLOWED_ROUTES` 白名单），主要问题集中在**可观测性弱（trajectory 是 dict 列表而非结构化事件流）**和**消息协议缺少 schema 校验**。
- **最值得借鉴的 3 个具体改造点**：
  1. 学 **Aider** 把"推理"和"执行"解耦的 Architect/Editor 协议——我们已经有 small/large 两阶段，但缺少独立的"推理 Arch result"作为 reviewer feedback 的 hint 来源。
  2. 学 **wuu/codex `app-server`** 的 JSON-RPC + JSONL events，把 `context.trajectory` 从 dict-list 升级为**强类型事件流**（含 `turn_started` / `item_completed` / `usage_updated` / `subagent_completed` 等稳定 schema）。
  3. 学 **SWE-agent** 把 (thought, action, observation, state) 四元组作为 `.traj` JSON 落盘到每任务，独立于 `message_history`，便于重放、训练、bad case 检索——与本地 `BadcaseRegistry` (`src/eval/badcase_registry.py`) 直接对接。
- **最大风险 1 项**：本地 `_execute_task` 用 `while context.current_round < max_rounds` 是**阻塞循环 + 阻塞 LLM 调用**，没有真正的 `turn/interrupt` 语义；学 wuu 改造时不能直接照搬异步消息协议，必须保留 `pause_event` 的同步阻塞保护，否则人工审批场景会破坏原有的 SUSPENDED 状态机。

---

## 2. 5 个项目的 A2A 设计摘要

| 项目 | agent 数量 | 通信协议 | 消息载体 | 状态管理 | 关键借鉴点 |
|---|---|---|---|---|---|
| **Aider Architect** | 2 (Architect + Editor) | 内部方法调用（`ArchitectCoder.reply_completed`） | 文本 response（含 `editor-diff`/`editor-whole` 格式字符串） | 单次任务无持久状态；`total_cost` / `aider_commit_hashes` 累加 | 推理 / 编辑分离、独立 system prompt、模型可异构 |
| **SWE-agent** | 1 (ReAct loop) | 无 A2A（单 agent） | `(thought, action, observation, state, query)` 五元 JSON，写入 `<instance_id>.traj` | `trajectory[]` JSON 文件 + `query[]` chat history；可 `traj-to-demo` 转 YAML | 结构化轨迹落盘、可重放为 demo、与训练管线天然耦合 |
| **Devin** | N（Planner + Executor + 可选 Managed Devins） | parent→child 由 coordinator LLM 通过结构化 plan JSON 委派；child→parent 通过 tool-result + 状态事件 | plan-as-state（`ordered steps[]` JSON）；subagents 各自独立的 VM session；trajectory 全部可读 | 隔离 VM per managed Devin；coordinator 持有 plan + 状态机；abort 是"冻结整棵树"而非"杀 worker" | 计划-执行分离、plan 持久化为 JSON、subagent tree-freeze 中断模型 |
| **LangGraph** | supervisor: 中央 + N worker；swarm: N-N handoff | `Command(goto=, update=)` 对象 + edges；handoff 通过 `create_handoff_tool` 暴露为 LLM tool | `Command` + `Send`（并行 fan-out）；状态用 `OverwriteState/UpdateState` reducer | typed `StateGraph`；checkpoint thread；subgraph parent state 传播 | supervisor（routing LLM）/ swarm（peer handoff tools）双模式、`Send` 并行 |
| **wuu (blueberrycongee)** | main + subagents（fork / spawn / worktree） | JSON-RPC 2.0 over stdio（`wuu app-server`），方法如 `thread/start`、`turn/start`、`turn/steer`、`send_message_to_agent` | JSON-RPC request/response + notification（无 `jsonrpc:2.0` 头）；tool name 字符串（`spawn_agent` / `fork_agent` 等） | 每 turn snapshot `(provider,model,variant,effort,permission)`；worker snapshot parent 的 selection；`waiting_children`/ `queued` 非终态 | stdio JSON-RPC 解耦 shell 与 core、tool-权限分层（subagent 无 orch 工具）、turn-boundary 不可变 |

### 2.1 各项目细节

**Aider Architect（`aider/coders/architect_coder.py`）**：单进程两阶段——`ArchitectCoder` 继承 `AskCoder`，在 `reply_completed` 中读取 `main_model.editor_model` 配置，调用 `Coder.create(edit_format=editor_edit_format)` 拿到第二个 `Coder` 实例，再用 `editor_coder.run(with_message=content, preproc=False)` 把 architect 的自然语言方案作为 `with_message` 原文传给 editor；两阶段后 `total_cost`/`aider_commit_hashes` 合并。无独立消息队列，共享同一聊天会话上下文；公开见 `aider/website/_data/architect.yml`。

**SWE-agent（`docs/usage/trajectories.md`）**：单 agent ReAct 循环，每步是 `(response, thought, action, observation, state, query[])`——其中 `query[]` 是当时喂给 LM 的完整 messages，`trajectory[]` 是 steps 数组，`history`/`demonstration` 字段可被 `sweagent traj-to-demo` 转 YAML 后用 `sweagent run-replay` 重放。注意：`history` 既包含 messages 也和 trajectory 有结构重叠，社区曾建议改名 `demonstration`（issue #747，未合并）。无 A2A 协议，因为只有 1 个 agent。

**Devin（"Devin's architecture, anatomised" / Cognition 官方博客）**：核心结论：planner 是"重且稀"，executor 是"轻且频"，**两者用不同 prompt、不同 context 预算、不同模型**。Plan 是持久化 JSON（不是 freeform text），由 planner 周期性修订；executor 只能选 tool 或报 `step_done/failed`；test runner 在相关代码改动后才被调；user-prompt 本身是 tool（planner 决定何时问人）。Managed Devins 走 "coordinator → 独立 VM 子会话" 模式，subagent 是 fresh context、worktree-isolated，coordinator 可 `stop` / `send_message` / `wait_parallel`。**注**：未获取到内部源码细节，仅基于 cognition.ai 博客 + datarekha 第三方分析。

**LangGraph（`langgraph_supervisor/handoff.py` + DeepWiki "Handoff Mechanism"）**：`create_handoff_tool()` 返回的 tool 调用被 runtime 解释为 `Command(goto="agent_name", update={...}, graph=Command.PARENT)`；并发委托用 `Send` 而非简单 list——`PARENT` 模式下需注意 state 不会自动向 supervisor 上浮，要靠 `tool_messages` + reducer 实现。**Supervisor 模式**优势是"中央可看全局、易调试、output 校验集中"；**Swarm 模式**优势是"无单点瓶颈、低延迟、易加节点"，但"infinite loop"风险高、debug 难。生产默认推荐 supervisor 起步。

**wuu（`docs/app-server-protocol.md` + `docs/jsonl-events.md`）**：Go core 通过 `wuu app-server` 暴露 JSON-RPC 2.0 over stdio（`{"id":..,"method":..,"params":..}\n`），版本号 `wuu-app-server/v0.1`。核心方法：`initialize` / `thread/start` / `thread/resume` / `thread/fork` / `turn/start` / `turn/steer` / `turn/interrupt` / `turn/queue` / `config/model/update` / `mcp/*` / `process/stop` 等。外壳仅通过协议驱动；同协议支持 desktop Electron + `wuu exec` CLI + CI。"Turn 不可变"是核心：admit turn 时 snapshot 父 selection，Ultra / model 改为 readback-additive，不 hot-swap。Subagent 工具白名单：main 有 `spawn_agent/fork_agent/send_message_to_agent/stop_agent/list_agents/ask_user/load_skill`；sub-agent 没有 `ask_user` 也没有 orchestrate 工具——天然沙箱。Worker 状态有非终态：`queued`（未占 `max_parallel` 槽）/ `waiting_children`（已 final 但在收直系子结果）。

---

## 3. 本地 A2A 现状拆解

依据 `multi_agent_orchestrator.py`（协作循环）+ `base_agent.py`（消息协议）+ `solver_agent.py` / `reviewer_agent.py` / `memory_agent.py`（三个 agent 角色）+ `session_manager.py`（状态）。

### 3.1 消息协议（base_agent.py:23-72 + A2A_ALLOWED_ROUTES:161-183）

- **载体**：`AgentMessage` dataclass，含 `msg_id / msg_type (Enum) / sender / recipient / content (Dict) / timestamp / related_task_id / in_reply_to / status / result / error`。`content` 字段是 `Dict[str,Any]`——**无 schema**，由发送方与接收方按需塞 key（例：solver 发 `{"task_id","round","current_code_len","asked_hint"}`，reviewer 返 `{"hint","a2a_hint"}`）。
- **路由**：`A2ARouter.route()` 检查 `A2A_ALLOWED_ROUTES`（白名单 9 条）→ 调目标 agent 的 `handle_message` → 写入 `context.message_history`。
- **同步性**：`route()` 是同步函数，直接返回 `Optional[AgentMessage]`；没有事件流、没有异步队列、没有回执超时。
- **判断**：**部分合理**——已有 Enum 消息类型 + 白名单 + in_reply_to 追溯，但**Dict content 是最大短板**（无 Pydantic/dataclass schema、违反 LangGraph / wuu 的 "wire-format 必须 typed" 原则）。
- **改进方向**：把 `content` 拆成 Pydantic `BaseModel`（如 `ReviewerHintContent` / `MemoryWriteLessonContent` / `ApprovalRequestContent`），参考 wuu `wuu-app-server/v0.1` 的 typed protocol。工时 ~4h。

### 3.2 编排模式（multi_agent_orchestrator.py:853-1005）

- **模式**：经典 supervisor 轮询循环——`_execute_task` 是 `while context.current_round < self.max_rounds`，固定顺序 `_phase_solve → _phase_review → 循环检测 → _phase_memory_write`。
- **A2A 接入点**：在严格循环之外，已经埋了三个**去中心化触点**：
  - `solver_agent._maybe_a2a_ask_reviewer_for_hint` (solver_agent.py:220-264) 在 round>0 且 reviewer 拒了时主动问 reviewer 要 hint；
  - `reviewer_agent._maybe_a2a_notify_memory_for_lesson` (reviewer_agent.py:405-433) reviewer 拒时主动通知 memory 写 X-pool；
  - `orchestrator._maybe_request_human_approval` (multi_agent_orchestrator.py:1648-1691) 高风险修复走 A2A 找 human。
- **中断模型**：`pause_event` + `SUSPENDED` phase + `checkpoint_id`（multi_agent_orchestrator.py:1007-1064）— 同步阻塞等 resume。
- **判断**：**基本合理**——supervisor 主体 + 局部 peer-to-peer 的 hybrid 模式恰恰是 LangGraph 推荐的"生产默认 supervisor 起步"思路。但缺少"plan-as-state"（Devin 式）：plan 当前只是 `current_round` 这一标量，没有结构化 step[]。也无 `Send`-style 并行。
- **改进方向**：把 `SharedContext.trajectory` 旁挂一个 `Plan` 对象（`steps: List[PlanStep]`，每 step 含 `goal/success_criterion/status`），planner 角色由 orchestrator 兼任。参考 Devin planner-executor split。工时 ~1d。

### 3.3 状态管理（session_manager.py + SharedContext 117-140）

- **跨 Agent 状态**：所有 agent 共享 `SharedContext`（**God Object** 风险：当前 25+ 字段，包括 `solver_output`/`reviewer_output`/`memory_output`/`trajectory`/`message_history`/`state_manager`/`suspended_reason`/`checkpoint_id`/`special_hints`/`impact_analysis`/`compressed_trajectory`/...）。
- **持久化**：`SessionManager` 后端支持 3 种：`FileSessionBackend`（默认 gz+JSON）/ `RedisSessionBackend`（继承 `BaseRedisSessionBackend`，key 前缀 `codefix:session:{id}`）/ `MySQLSessionBackend`（建表 `sessions`）。Checkpoint interval 默认 60s，memory snapshot 每 300s。
- **去中心化记忆**：`SharedMemoryStore`（multi_agent_orchestrator.py:222-363）走文件锁 + JSONL，提供 `publish`/`pull_new`/`pull_new_for_agent`——`pull_new_for_agent` (P1-1 修复) 为每个 agent_id 维护独立 `_read_positions`，避免重复拉取。
- **判断**：**合理**——后端抽象 + 多进程文件锁 + per-agent 读位置 + 检查点压缩都体现了工程成熟度；但 SharedContext 字段过多，**P0-1 已经把循环检测剥离到 `StateManager.loop_detector`**，是好的开端；下一步应把 `solver_output/reviewer_output/memory_output` 也下放到各自的 store（reducer 模式，LangGraph 同款）。
- **改进方向**：引入 `TypedState`（TypedDict + Annotated reducer），按 LR/SR pattern 分桶状态，与 LangGraph `StateGraph` 兼容。工时 ~3d。

### 3.4 可观测性

- **trajectory**：`SharedContext.record_step` 写入 `trajectory: List[Dict]`，每条 `{"agent","action","result":str[:200],"round","timestamp"}`——**结构弱、字段值被截断到 200 字符**。
- **统计层**：`OrchestratorResult` 含 `solver_calls/reviewer_calls/memory_retrievals/memory_writes/a2a_routes/state_steps/prompt_tokens/completion_tokens/total_cost_usd...`，在 `_stats` dict 中累加——但**只汇总到 OrchestratorResult，不流出到 trace 系统**。
- **独立 trace 文件**：每轮 `record_step` 走 SharedContext，不直接落盘；session_manager `_snapshot_memory` 每 300s 快照 4 个 JSON 文件，但**事件流级别 trace 缺失**。
- **判断**：**不合理**——这是当前最大缺口。SWE-agent 一个 `<id>.traj` 就能重放 + 转 demo + 直接进训练；我们把 trajectory 藏在 `SharedContext.to_dict()` 里，无文件系统级别的事件流。
- **改进方向**：见改造 2（`TrajectoryRecorder` typed JSONL）。工时 4h，ROI 高。

---

## 4. 5 项具体改造建议（按优先级排序）

### 改造 1：把 `OrchestratorResult` 拆为"结构化 Plan JSON"（最高 ROI）

- **改造点**：把隐含在 `current_round + trajectory` 里的"任务计划"显式建模为 `Plan{steps: List[PlanStep]}`，每 step 含 `goal / success_criterion / status / assigned_agent`。
- **借鉴来源**：Devin——计划持久化为 JSON 而非 freeform text（出处：datarekha "Devin's architecture, anatomised"）。
- **本地差距**：`multi_agent_orchestrator.py` 第 853-1005 行 `_execute_task` 把"做什么"编码成硬编码的 phase 顺序（`_phase_memory_retrieve → _phase_solve → _phase_review`），既不能动态调整，也不能向 human review 展示"下一步要做什么"。
- **改造方案**（伪代码）：

```python
@dataclass
class PlanStep:
    step_id: str
    goal: str
    success_criterion: str   # "outcome == success && quality >= 0.85"
    assigned_agent: str      # "solver" | "reviewer" | "memory"
    status: str              # "pending|running|done|failed|skipped"
    depends_on: List[str] = field(default_factory=list)

class SharedContext:
    plan: Plan = field(default_factory=Plan)  # 新字段
```

- **工时**：1d（含 PlanStep 序列化 + 与 StateManager 集成）。
- **风险**：`plan` 与现有 `trajectory`/`message_history` 三者易出现 single-source-of-truth 不一致；必须明确：trajectory 是 event log、plan 是 desired state、message_history 是 A2A 即时通信，统一改造期会出现回归。

### 改造 2：trajectory 升级为 typed JSONL events 文件（强结构化落盘）

- **改造点**：新增 `TrajectoryRecorder`，每 round/phase/emission 写一行 JSONL 到 `runs/traces/<task_id>.jsonl`，schema 对齐 wuu 的 `jsonl-events.md` 稳定接口。
- **借鉴来源**：SWE-agent `<instance_id>.traj`（docs/usage/trajectories.md）+ wuu `jsonl-events.md` 事件族 + Codex `item/*` notifications。
- **本地差距**：`SharedContext.trajectory` 是 `List[Dict]`，字段值截 200 字符，**不是文件级 trace**；`BadcaseRegistry` (`src/eval/badcase_registry.py`) 想做 bad case 检索时要反向从 `OrchestratorResult` 重建，耗时且丢上下文。
- **改造方案**：

```python
# src/core/trajectory_recorder.py
class TrajectoryRecorder:
    def __init__(self, task_id: str, path: Path):
        self.f = open(path / f"{task_id}.jsonl", "a", encoding="utf-8")
    def emit(self, event_type: str, **fields):
        evt = {"type": event_type, "ts": time.time(), **fields}
        self.f.write(json.dumps(evt, ensure_ascii=False) + "\n")
        self.f.flush()
    # 必发事件族：
    #   turn_started, round_started, solver_invoked, solver_completed,
    #   reviewer_invoked, reviewer_completed, memory_retrieved,
    #   memory_written, a2a_routed, plan_step_completed,
    #   error, budget_exceeded
```

`SharedContext.trajectory` 保留为热路径内存缓存（用于循环检测），`TrajectoryRecorder` 同时落盘。两者用 event_id 关联。

- **工时**：4h（纯加法，不破坏现有 API）。
- **风险**：JSONL 与 `SessionStore` (cot_react_agent.py:1496) 现存的 `session_id.jsonl` 会**双轨**，需要明确分层——`TrajectoryRecorder` 写策略/执行 trace，`SessionStore` 写会话历史，避免重复 IO 和审计混乱。

### 改造 3：把 `A2ARouter.content` 升级为 typed schemas（Pydantic）

- **改造点**：把 `AgentMessage.content: Dict[str, Any]` 拆成 `Content: BaseModel` 子类，每个 allowed route 对应一个 schema。
- **借鉴来源**：wuu `app-server-protocol.md` 强调"`Method*` 块中是 valid JSON-RPC method，每 params 是 typed（来源：`internal/appserver/protocol.go` top constants）"；LangGraph `Command` 是 typed 强约束。
- **本地差距**：`base_agent.py:35-71` 的 `content` 是裸 Dict，已发现 3 处 implicit contract：`solver → reviewer` 要有 `{"asked_hint"}`、`reviewer → memory` 要有 `{"request":"write_x_pool_lesson"}`、`orchestrator → human` 要有 `{"action":"approval_request","diff_summary",...}`——任何一处改 key 都靠 grep。
- **改造方案**：

```python
from pydantic import BaseModel, Field

class SolverAskHintContent(BaseModel):
    task_id: str
    round: int
    current_code_len: int
    asked_hint: str

class ReviewerHintResponse(BaseModel):
    hint: str
    confidence: float = 0.5

# A2ARouter 加泛型
def route(self, msg: AgentMessage[T]) -> T.Response: ...
```

- **工时**：4h（含 schema 写 + 现有 4 个调用方迁移）。
- **风险**：引入 pydantic 依赖；老日志/老 replay 与新 schema 兼容性（如 `BadcaseRegistry` 读历史 trajectory）。

### 改造 4：supervisor 内引入"planner review checkpoint"

- **改造点**：在 `_execute_task` 循环中，每 round 之后插入"mini-plan review"——如果当前 round 已 2 轮未达成 success，planner（orchestrator 内的辅助 LLM 调用或规则）评估"是否换策略"并可改 plan（例如把第 3 轮切到"大模型接管"或"人工介入"）。
- **借鉴来源**：Devin planner-executor separation + Aider Architect/Editor 解耦；本地已有 CodeFixer 模式 (`use_codefixer_mode`) 做小大模型协同，但仅作为二元开关。
- **本地差距**：`multi_agent_orchestrator.py:1000-1003` 当前是"max_rounds 到了就 failed"，没有任何策略切换；`CodeFixer.large_model_took_over` 是事后指标，无法前置决策。
- **改造方案**（diff 描述）：

```python
# _execute_task 循环内，在 continue 之前：
if context.current_round >= 2 and cycle_result.is_stuck:
    plan_revision = self._maybe_revise_plan(context, cycle_result)
    if plan_revision == "switch_to_large":
        return self._execute_codefixer_mode(context)  # 切到大模型
    elif plan_revision == "human_required":
        return self.suspend_task(context, "planner escalated")
```

- **工时**：1d（含 planner prompt + 路由切换）。
- **风险**：planner LLM 调用会**增加延迟与 token 成本**——必须控制"仅在 cycle_detector 触发后调用"，避免每 round 多花一次 LLM 调用。

### 改造 5：`pause()` 改造为"tree-freeze turn interrupt"

- **改造点**：把 `_handle_suspended` 的"暂停后阻塞 wait `pause_event`"（multi_agent_orchestrator.py:1063）改为"返回 SUSPENDED、当前轮 LLM 调用也尝试撤销"，外层 caller 再决定是否 resume；让 SUSPENDED 与 `turn/interrupt` 语义统一。
- **借鉴来源**：wuu `app-server-protocol.md` "Turn Interrupt and Tree Freeze"——"`turn/interrupt` 不是'杀掉后台 worker'，而是'冻结这一工作'，取消 active root turn 与整个 anonymous-worker tree"。
- **本地差距**：当前 `pause_event.wait()`（line 1064）阻塞的是 main thread，而 LLM 调用本身没取消；如果用户在 press Ctrl+C 前已经发出的 LLM 请求会跑完；如果想支持多 Worker 并发（tree），现有 mutex 不够用。
- **改造方案**（伪代码，不超过 20 行）：

```python
def pause(self) -> None:
    self._is_paused = True
    self._pause_event.clear()
    self._interrupt_token.set()   # 新增 threading.Event
    logger.info(f"[Orchestrator] pause() requested (frozen=true)")

def _phase_solve(self, ctx):
    # 调 LLM 前检查 _interrupt_token，触发即抛 CancelledError
    if self._interrupt_token.is_set():
        ctx.status = "interrupted"  # 不同于 suspended
        raise CancelledError
    return self.solver_agent.run(ctx)
```

`resume()` 不重置 `_interrupt_token`（这是与原 pause() 最大的语义差）。

- **工时**：1d（涉及 LLM 客户端与 sandbox 中断语义）。
- **风险**：与现有人工审批 CLI (`_default_cli_intervention`，line 1725) 的同步阻塞行为不兼容；要做 AB 测试，确认面试场景不破坏 demo。

---

## 5. 不推荐改造的 2-3 项

### ❌ 不学：把 `MultiAgentOrchestrator` 重写成 LangGraph StateGraph

- **理由**：LangGraph 的 `StateGraph` 要求所有 reducer 都是纯函数 + Annotated 而本地 `BaseAgent.run()` 是带副作用的方法调用（含小大模型调用、文件 IO、沙箱执行）；强行移植需要先在 `StateGraph` 边界引入 `RunnableLambda` 适配器，工作量大且额外套一层不如直接用 LangGraph 原生。LangGraph supervisor 模式更适合"轻量、纯 LLM 链、tool 调用"场景，本地是"重型、多阶段、含编译沙箱"场景，**LCA 不匹配**。

### ❌ 不学：wuu 的 subagent "无 orch 工具"沙箱隔离

- **理由**：本仓库 4 个 agent 全在同进程内、共享 `SharedContext`、`StateManager` 与 file lock；引入 wuu 的"subagent 工具白名单（main vs sub-agent）"需要先把 agents 拆进程——而拆进程意味着 LLM context 跨 IPC 重建、文件锁冲突、checkpoint 失效。**当前项目阶段是 demo/评测，重进程边界属于过度工程**。等真要支持并发评审（>=10 个并行 agent）再说。

### ❌ 不学：Aider 的 Architect/Editor 双模型 + 单一聊天会话

- **理由**：Aider 双 LLM 共用 `with_message` 文本通道，原因是其 editor 必须用 aider 的 `editor-diff` format 才能回写文件（同一会话文件 handle）；本地 `SolverAgent → ReviewerAgent` 已经是不同 process-of-thought 的两条 prompt 链路（`COT_SYSTEM_PROMPT` vs `_soft_verify_nudge`），且 Reviewer 不写文件只判分，没有"Aider editor 必须接住 architect 文本编辑指令"这一约束。**Aider 双模型是 patch application 的约束；本地不需要这种解耦**。

---

## 参考来源（抓取日期：2026-07-19）

1. Aider — `Aider-AI/aider` README + Architect Mode 设计：
   - <https://github.com/Aider-AI/aider>
   - <https://deepwiki.com/Aider-AI/aider/5.5-architect-mode>
   - <https://aider.chat/2024/09/26/architect.html>
   - <https://github.com/Aider-AI/aider/blob/5dc9490b/aider/website/docs/usage/modes.md>
   - `aider/coders/architect_coder.py` `reply_completed`（DeepWiki 间接引用，原文件 raw bytes 抓不到）

2. SWE-agent — 轨迹协议：
   - <https://github.com/SWE-agent/SWE-agent>
   - <https://github.com/SWE-agent/SWE-agent/blob/main/docs/usage/trajectories.md>
   - <https://swe-agent.com/latest/usage/trajectories/>
   - <https://swe-agent.com/latest/config/demonstrations/>
   - `sweagent/agent/agents.py` `HistoryItem` 字段（indirect via docs）

3. Devin (Cognition AI) — 多 agent 委派（**未获取到内部源码细节，仅基于公开博客/README 推测**）：
   - <https://cognition.ai/blog/devin-can-now-manage-devins>
   - <https://datarekha.com/blog/devin-architecture-anatomy/>
   - <https://docs.devin.ai/cli/subagents>
   - <https://cognitionai-enterprise.mintlify.app/work-with-devin/advanced-capabilities>

4. LangGraph — supervisor / swarm：
   - <https://github.com/langchain-ai/langgraph>
   - <https://deepwiki.com/langchain-ai/langgraph-101/6.1-supervisor-vs-swarm-architecture>
   - <https://deepwiki.com/langchain-ai/langgraph-supervisor-py/2.2-handoff-mechanism>
   - <https://machinelearningplus.com/gen-ai/langgraph-multi-agent-systems-supervisor-swarm-network/>
   - <https://www.augmentcode.com/guides/swarm-vs-supervisor>
   - `langgraph_supervisor/handoff.py:100-126` `create_handoff_tool` & `Send` fan-out（DeepWiki 间接引用）

5. **wuu**（用户提供的参考项目，必读）：
   - <https://github.com/blueberrycongee/wuu>
   - <https://raw.githubusercontent.com/blueberrycongee/wuu/main/README.md>
   - <https://raw.githubusercontent.com/blueberrycongee/wuu/main/docs/app-server-protocol.md>
   - <https://raw.githubusercontent.com/blueberrycongee/wuu/main/docs/jsonl-events.md>
   - `internal/appserver/protocol.go` 顶层 `Method*` 常量（README 间接引用）

6. 本地文件（项目上下文，已完整读取）：
   - `src/core/multi_agent_orchestrator.py`（1808 行）
   - `src/core/agents/base_agent.py`（363 行）
   - `src/core/agents/solver_agent.py`（671 行）
   - `src/core/agents/reviewer_agent.py`（717 行）
   - `src/core/agents/memory_agent.py`（707 行）
   - `src/core/session_manager.py`（876 行）
   - `src/core/cache.py`、`circuit_breaker.py`、`retry_policy.py`、`memory/context_compressor.py`（已分段读取）
   - `src/eval/badcase_registry.py`（git status 显示存在，但本次报告未深入读，仅引用文件名）
