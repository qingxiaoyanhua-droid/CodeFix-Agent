# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

## [Unreleased]

### Added

- **`src/core/resilience.py`** - P0-03 新增统一容错降级层（新建，2026-07-22）
  - `safe_call()`：封装 RetryPolicy + CircuitBreaker + fallback 链，返回结构化 `SafeCallResult`
  - `SafeCallResult.to_agent_dict()`：兼容 SharedContext 消费方的 dict 格式
  - `OllamaUnavailableError` / `EmptyGenerationError`：Ollama 层结构化异常
  - `get_solver_circuit_breaker()`：按模型名隔离的全局熔断器实例
  - `make_solver_retry_policy()` / `make_reviewer_retry_policy()`：开箱即用的重试策略
  - 支持 `extra_retryable` / `extra_non_retryable` 动态注册异常类型
  - `RetryPolicy` 默认异常类型从 `(Exception,)` 改为 `(ConnectionError, TimeoutError, OSError)`

- **`tests/smoke_test_fault_injection.py`** - P0-03 故障注入测试（新建，2026-07-22）
  - 10 个测试场景覆盖：重试生效、CircuitBreaker 状态机、OllamaUnavailableError 可重试、EmptyGenerationError 可重试、fallback 链、非可重试异常、熔断触发 fallback、SafeCallResult to_dict、并发安全、端到端 Ollama 场景

### Fixed

- **`src/core/multi_agent_orchestrator.py`** - P0-01 接入重试+熔断（修改，2026-07-22）
  - `_phase_solve` / `_phase_review` 接入 `safe_call()`：solver 和 reviewer 各有独立熔断器
  - 熔断器实例在 `__init__` 创建：`self._solver_circuit_breaker` / `self._reviewer_circuit_breaker`
  - `_OLLAMA_ERRORS` 注册 `OllamaUnavailableError` / `EmptyGenerationError` 为可重试异常
  - 熔断 OPEN 时日志警告，但不阻断流程（主循环继续处理）

- **`src/core/multi_agent_orchestrator.py`** - P0-02 修复 stall 回退假成功（修改，2026-07-22）
  - stall 回退后不再直接标记 `status="done"`
  - 改为 `status="stall_fallback"` → 强制追加一次 Reviewer 验证轮次
  - Reviewer 验证通过才标记 done；拒绝则回退为 failed
  - 消除「上一轮失败结果被当作成功」的静默错误

- **`src/api/api_server.py`** - P0-03 修复 Ollama 空字符串静默降级（修改，2026-07-22）
  - `OllamaModel.__call__` 区分「服务不可用」与「生成为空」两种失败模式
  - 服务不可用 → 抛出 `OllamaUnavailableError`，由 orchestrator 重试+熔断
  - 生成为空 → 内部重试 1-2 次后抛出 `EmptyGenerationError`
  - 不再静默返回空字符串（`fixed_code=""`）导致下游产生无意义工作

- **`src/api/api_server.py`** - 修复 3 处 Python global 声明语法错误（修改，2026-07-22）
  - 删除 `if __name__ == "__main__"` 块内多余的 `global` 声明（rate_limiter / require_api_key / audit_logger）
  - 删除 `async def lifespan` 内的 `global _otel_tracer` 声明

### Changed

- **`docs/notes/系统稳定性_降级保底审计_2026-07-22.md`** - P0 完成状态更新（修改，2026-07-22）
  - P0-01（P0-03）RetryPolicy+CircuitBreaker 接入：**完成**（resilience.py + orchestrator 改造）
  - P0-02 Stall 回退假成功：**完成**（追加 Reviewer 验证轮次）
  - P0-03 Ollama 空字符串：**完成**（区分异常类型 + orchestrator 注册可重试异常）
  - 接入度评估从 **~32% → ~80%**，测试覆盖从 **~32% → ~60%**

- **`docs/notes/CHANGELOG.md`** - 新增架构对比章节（新增，2026-07-19）
  - 新增 `## 架构对比：CrewAI vs 本项目` 章节
  - 明确本项目**不是 CrewAI**，而是借鉴其思想后针对代码修复场景深度定制的专用系统
  - 四维对比：Flow/Orchestrator、Crew/无等效、Agent/工具驱动、Memory/专用记忆池
  - 三个本质差异：声明式 vs 命令式、角色驱动 vs 工具驱动、agent 自治 vs 确定性状态机
  - 面试话术：如何回答"你的系统和 CrewAI 有什么区别"

- **`src/core/memory/context_compressor.py`** - 新增 `trajectory_tokens()` 函数（新建，2026-07-18）
  - 不依赖 tiktoken，用 CJK 1.6× + 非 CJK 按字符估算，向上取整到 10 的倍数
  - 给 Globex-inspired Cache Breakpoint 提供 token 数基准

- **`src/core/multi_agent_orchestrator.py`** - 3 项 Globex-inspired 改进（修改，2026-07-18）
  - **改进 A - Cache Breakpoint 按 token 触发**（第 1157-1191 行）：把压缩触发条件从 `len(trajectory) > 15` 改为 `trajectory_tokens(trajectory) > token_budget * 0.47`（默认 32000 budget → 约 15000 阈值），配合 compress_stats 记录压缩前后 token/step 数
  - **改进 B - 量化指标统计层**（第 391-397、1682-1700 行）：OrchestratorResult 新增 5 字段（prompt_tokens/completion_tokens/total_tokens/total_cost_usd/model_name），新增 `record_token_usage()` 方法在 `_phase_solve` 中汇总每个 agent 的 token 消耗
  - **改进 C - OrchestratorResult 构造对接 token 统计**（第 752-756 行）：任务结束时把 `_stats` 中的 token 字段填入 OrchestratorResult，供 LangfuseTracer 上报和 API 返回

- **`src/core/agents/solver_agent.py`** - token 统计提取接入（修改，2026-07-18）
  - 新增 `_extract_token_stats()` 方法（第 620 行+）：优先解析 API 响应中的 usage 字段，降级用字符数估算（中文×1.6，英文×0.25，向上取整到 10 的倍数）
  - 在首轮 solve 和重试轮的结果中注入 `token_stats`，供 Orchestrator 汇总

- **`src/core/agents/memory_agent.py`** - 2 项修复（修改，2026-07-18）
  - **改进 A 同步**：MemoryAgent 中的压缩触发也升级为按 token 数触发（第 155-169 行）
  - **改进 C - MemoryPiece 接口修复**（第 412-426 行）：`_handle_a2a_write_lesson` 中 MemoryPiece 构造错误字段（trajectory→cot_steps、error_pattern→fix_status、timestamp→last_used），修后 X-pool A2A 写入不再运行时崩溃

### Fixed

- **`src/core/memory/context_compressor.py`** - 5 层上下文压缩管线（新建，2026-07-12）
  - 参考 Claude Code 设计，5 层渐进压缩：snip_compact（超 threshold 轮替换占位符）/ micro_compact（strip 中间条目）/ context_collapse（连续相同 outcome 折叠）/ auto_compact（token 超 budget 调用 LLM 摘要）/ reactive_compact（compile_error 出现时压缩成功轮次）
  - 集成到 `MemoryAgent.run()`（len(trajectory) > 15 触发）和 `MultiAgentOrchestrator._phase_memory_retrieve()`（写入 `compressed_trajectory`）
  - 兜底 token 估算（不依赖 tiktoken），snip 冒烟测试：30 步/635 token → 3 步/78 token

- **`src/core/agents/memory_agent.py`** - RAG 注入位置优化 + FeedbackRAG（修改，2026-07-12）
  - 新增 `_build_prompt_v2()`：6 段拼接 `[bug+code] → [L2] → [L3] → [E-pool] → [RAG 紧贴 buggy_code 末尾] → [系统指令]`（首尾记忆核心，RAG 放在 buggy_code 之后、用户指令之前）
  - 新增 `trigger_feedback_rag(error_message, compile_error)`：审查失败后用失败信息作为更精准 query 重新检索 RAG，结果缓存到 `_last_feedback_rag`，下轮 prompt 自动注入
  - `__init__` 新增 `self.compressor = ContextCompressor()`，运行时自动压缩

- **`src/core/agents/reviewer_feedback.py`** - 结构化审查反馈类型（新建，2026-07-12）
  - `ReviewStatus`（CORRECT/OPTIMIZATION_ONLY/BUG_DETECTED/UNKNOWN）、`ActionType`（DONE/RETRY/ESCALATE/CONTINUE）、`BugReport`、`ReviewerFeedback` dataclass
  - action 映射：success→DONE / partial+0.85→DONE / partial→RETRY / failed→RETRY
  - `to_dict()` 兼容旧 `reviewer_output` 字段，下游无需改动

- **`src/tools/ast_tool.py`** - 统一 Tool 接口封装（新建，2026-07-12）
  - `BaseTool` / `ToolSchema` / `ToolRegistry` 抽象层，类似 OpenAI function calling schema
  - `ASTLocateTool`：字节偏移精确定位函数（复用 `ASTCodeProcessor`）
  - `ASTReplaceTool`：高风险操作（`is_read_only=False`），需 Human Gate 确认
  - `CallGraphTraceTool`：pytest 报错溯源，反向追踪传染链

- **`src/core/agents/reviewer_agent.py`** - 结构化反馈集成（修改，2026-07-12）
  - `run()` 现在构建并返回 `ReviewerFeedback` 对象
  - 新增 `_map_outcome_to_status` / `_derive_action_required` / `_extract_top_hint` 三个辅助方法
  - `context.reviewer_output` 仍写入字典（`to_dict()`），向后兼容

- **`src/core/multi_agent_orchestrator.py`** - AST Tool + 上下文压缩集成（修改，2026-07-12）
  - 软导入 `ToolRegistry`（`ast_tool` 不存在时 `tool_registry=None`）
  - `_phase_review()` 末尾调用 `_maybe_run_callgraph_trace()`：从 `compile_error` 正则提取函数名 → `CallGraphTraceTool` 溯源 → 写入 `context.reviewer_output["callgraph_suggestion"]`
  - `_phase_solve()` 重试 prompt 末尾追加 `--- CALLGRAPH ANALYSIS ---\n{callgraph_suggestion}`
  - `__init__` 新增 `self.context_compressor = ContextCompressor()`，`_phase_memory_retrieve()` 在 len(trajectory) > 15 时触发压缩

- **`src/core/agents/solver_agent.py`** - 重试 prompt 集成 callgraph（修改，2026-07-12）
  - `_build_retry_prompt()` 末尾追加 callgraph suggestion

- **`frontend/index.html`** - Frontend UX & security improvements (2026-07-11)
  - **XSS 防护重构**：用 DOM API（`document.createElement` / `textContent`）替代 `innerHTML` 拼接，用户输入永不作为 HTML 解析。`formatContentSafe()` 函数先用 `escapeHtml` 转义，再用 `DocumentFragment` 安全构建富文本（代码块用 `pre/code`、行内代码用 `code`）。
  - **API 调用重试机制**：`apiPost()` 增加指数退避重试（最多 3 次，1s→2s→4s），4xx 状态码不重试，网络错误（`TypeError`）才触发重试。
  - **记忆面板完整对接**：新增 `updateMemoryPanelFromDetail()`，从 `/sessions/{id}/memory` 接口拉取 L2/L3/RAG 详细数据并渲染，不再永远显示"暂无"。
  - **会话列表状态图标**：每个会话左侧新增彩色圆点（绿色=成功、红色=失败、黄色=进行中），按更新时间倒序，最多显示 30 条。
  - **错误分类友好提示**：根据 HTTP 状态码区分 401（弹窗重设 API Key）、429（请求频繁）、500+（服务端错误，显示重试按钮）、网络错误（服务未启动），每类给出明确提示。
  - **重试按钮**：请求失败时在错误消息旁显示"重试"按钮，调用 `retryLastMessage()` 用指数退避重发上一次请求。
  - **用户滚动保护**：`userScrolledUp` 标志位检测用户是否主动向上滚动查看历史，自动发送消息后恢复到底部，不打断用户阅读。
  - **连接状态检测缩短**：心跳从 10 秒缩短到 3 秒，且增加 `AbortSignal.timeout(3000)` 避免长时间挂起。
  - **API URL 配置化**：`API_BASE` 优先从 URL 参数 `?api_url=` 读取，fallback 到 `localStorage` 或 `localhost:8000`。
  - **会话 ID UUID 生成**：用 `crypto.randomUUID()` 替代 `Math.random()`，避免碰撞风险。
  - **系统主题适配**：检测 `prefers-color-scheme` 偏好（预留，`data-theme` 属性已设置）。
  - **代码块保留 `data-lang` 属性**：方便后续接入 highlight.js 做语法高亮（当前为纯文本代码块）。

- **`api_server.py`** - New endpoint `GET /sessions/{session_id}/memory`
  - 返回指定会话的详细记忆数据：L2 反思（从 `reflection_memory._storage` 读取）、L3 技能（从 `skill_manager._skills` 读取）、RAG 检索结果（从会话历史提取）、最近修复记录。
  - 用于前端记忆面板（L2/L3/RAG 分栏）的完整数据渲染，与前端 `updateMemoryPanelFromDetail()` 配套。

- **`config.py`** - Unified configuration management.
  - All settings loaded from environment variables with `.env` file support.
  - Priority: env var > `.env` > default value.
  - Six sub-configs: `model`, `server`, `memory`, `training`, `agent`, `rag`.
  - `CFG.to_dict()` for API responses and debugging.
  - `write_env_example()` generates `.env.example`.
  - `GRPO_CODEFIX_TRAIN_COT_PRM.py` now uses `CFG` instead of hardcoded values.

- **`session_manager.py`** - Session lifecycle, persistence, and metrics.
  - `start_session()` / `end_session()` with session tracking.
  - `save_checkpoint()` / `load_checkpoint()` for crash recovery.
  - `list_incomplete_sessions()` to find orphaned checkpoints.
  - Periodic memory snapshots (L2/L3/e-pool/x-pool) every 5 minutes.
  - `BusinessMetrics` dataclass: request counts, pass rate, latency percentiles (p50/p95), bug-type breakdown, memory hit rates.
  - Metrics persisted to `runs/checkpoints/metrics.json`.
  - Last 10 memory snapshots retained, older ones pruned.
  - Thread-safe with `Lock`.

- **`tests/test_infrastructure.py`** - Unit tests covering:
  - `config.py`: env override, `.env` override, CFG singleton, `to_dict()`.
  - `session_manager.py`: lifecycle, checkpoint save/load, incomplete detection, metrics accumulation, metrics persistence, concurrent sessions.
  - `state_manager.py`: step tracking, retry logic, variable lifecycle, loop detection, JSON serialization, context compression.
  - Audit log: write/read, line rotation, size rotation, `summary_all()` aggregation.
  - `APIKeyStore`: add/verify, quota enforcement, revocation, persistence.
  - `SlidingWindowRateLimiter`: under-limit allowance, over-limit blocking, retry-after.

- **`api_server.py`** - Updated with persistence and observability:
  - `APIKeyStore` now backed by `runs/api_keys.json` (persistent across restarts).
  - `AuditLogger` with file rotation: triggered by size (`--audit-max-bytes`) or line count (`--audit-max-lines`), keeps 5 backups.
  - `summary_all()` aggregates across all audit log files.
  - `SessionManager` initialized on startup; stale sessions from previous runs marked as incomplete.
  - `/fix` endpoint now records session start/end and metrics via `SessionManager`.
  - New endpoints: `GET /sessions` (list incomplete sessions), `GET /sessions/{id}` (full detail), `GET /sessions/{id}/resume` (checkpoint recovery), `GET /metrics` (business metrics), `GET /config` (server config).
  - CLI args now read from `CFG` defaults; new flags: `--audit-max-bytes`, `--audit-max-lines`.
  - `lifespan` hook saves metrics on shutdown.

### Changed

- `grpo_codefix_train_cot_prm.py`: Hardcoded `POLICY_MODEL`, `REWARD_MODEL`, `SFT_LORA_PATH`, `OUTPUT_DIR` replaced with `CFG.model.*` and `CFG.training.*`.
- `README.md`: Added "完整持久化与可观测性" feature, updated architecture diagram, added configuration section with `.env` usage, added pytest installation instructions.

### Fixed

- `api_server.py`: `session_store` is now properly initialized and passed to `CoTReActAgent` (was previously `None`).

---

## [1.0.0] - 2026-05-20

### Added

- `cot_react_agent.py`: CoT + ReAct agent with three-layer memory (L1/L2/L3)
- `ast_code_processor.py`: Byte-offset AST-based code replacement
- `process_reward_model.py`: 6-dimensional reward system with PRM
- `enterprise_rag_pipeline.py`: BM25 + vector hybrid search with RRF
- `dual_pool_memory.py`: DECENTMEM E-pool / X-pool implementation
- `online_router.py`: Dynamic pool selection router
- `llm_judge.py`: LLM-as-a-Judge stage evaluation
- `grpo_codefix_train_cot_prm.py`: GRPO training with DAPO-lite improvements
- `api_server.py`: FastAPI server with auth, rate limiting, audit logging
- `eval_benchmark.py`: QuixBugs pass@k evaluation
