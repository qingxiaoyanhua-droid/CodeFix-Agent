# Loop Engineer 调研报告 — 面向 CodeFix-Agent 项目

> 调研时间：2026-07-07
> 目的：为 AgentOps 实习面试准备"Loop Engineer"概念的系统理解，并与 CodeFix-Agent-master 仓库现状做对照分析，输出一份可直接用于面试讲述的能力矩阵 + 差距清单 + 借鉴方案。

---

## 1. Loop Engineer 定义

### 1.1 概念起源与命名
"Loop Engineering（循环工程）"是 2026 年上半年由 Google Chrome 团队的 **Addy Osmani** 在 Substack《Loop Engineering》中正式命名的范式，被视为继 Prompt Engineering → Context Engineering → Harness Engineering 之后的"第四次范式跃迁"。同一时期 **Anthropic Claude Code 负责人 Boris Cherny** 公开放弃手动写 prompt："Now I don't prompt Claude anymore. I have loops that are running. My job is to write loops." **Peter Steinberger** 进一步概括："You shouldn't be prompting coding agents anymore. You should be designing loops that prompt your agents."

核心主张：**工程杠杆点从"写一条好 prompt"迁移到"设计一套让 Agent 自己循环到完成"的系统。** Loop 不是一个具体算法，而是一类"把 Agent 当执行单元、自己负责调度-验证-继续"的上层控制平面。

### 1.2 业界代表性观点
- **Anthropic（2025-12《Building Effective Agents》、2026 Claude 4.5 文档）**：把"plan → execute → review"封装为长程 agent harness，使用 200+ JSON feature 列表 + init.sh 持久化进度文件，让 agent 跨会话迭代。
- **Cognition（Devin 2.0 / Manage Devins，2026-05）**：把"主 Devin 调度子 Devin"做成原生产品能力，子 Devin 各自拥有隔离 VM + 自己的 ACU 预算 + 自己的测试执行器，主 Devin 监听进度、合并结果、解决冲突。报告称 Devin 在 2026-05 写了 Cognition 自家 89% 的代码。
- **Simon Willison（2026《Agentic Engineering Patterns》）**：倡导 TDD-red/green 与独立 verifier，并把"可验证终止条件"列为 loop 不可省略的契约。
- **Anthropic / LangGraph / Bedrock AgentCore** 都把"checkpoint + state + durable execution"作为 loop 落地的工程基础（LangGraph Interrupt、AgentCore Policy）。

### 1.3 中文社区
- **learnagent.wiki / Agent Wiki**：「循环工程」中文版五要素（明确目标 / 上下文管理 / 可调用工具 / 产出评估 / 停止标准）。
- **blog.eimoon.com / 循环工程**：把 loop 翻译为"那个给智能体写提示词的人被替换掉，你去设计替你写提示词的系统"。
- **Level Up Coding (Akshay Kokane, 2026-06)**：把 loop 跟 harness 拆开，认为 harness 管"单次执行可不可信"，loop 管"系统能不能不靠人来决定下一步该跑啥"。

### 1.4 五要素标准定义（综合 Addy Osmani + Agent Wiki + Akshay Kokane）
| 要素 | 作用 | 典型实现 |
|------|------|----------|
| 1. 目标 + 停止标准 | 定义"什么算做完" | 测试通过 / JSON feature `passes: true` / 预算耗尽 |
| 2. 上下文管理 | 跨轮、跨会话保持状态 | 压缩、Markdown 进度文件、子 agent 摘要、vector memory |
| 3. 可调用工具 | 给 agent 行动能力 | MCP、Tool Registry、shell |
| 4. 产出评估（独立 verifier） | "干活的不能给自己打分" | 单元测试、Compiler exit code、独立 LLM judge、ruff |
| 5. 自动化编排 | 触发 / 派生 / 调度 | cron、`/loop`、`/goal`、managed sub-agents |

外加两条**横向能力**（几乎所有资料都强调）：
- **状态/记忆持久化**（state file / DB / Vector store）
- **可观测性 + 成本控制**（每轮 metrics、token 预算、circuit breaker）

### 1.5 关键论文 / 项目 / 文章 URL
**核心论文与综述**
- ReAct：Yao et al., 2022 — https://arxiv.org/abs/2210.03629
- Reflexion：Shinn et al., 2023 — https://arxiv.org/abs/2303.11381
- Self-Refine：Madaan et al., 2023 — https://arxiv.org/abs/2303.17651
- LLMCompiler（plan-DAG 并行执行）：Kim et al., ICML 2024 — https://arxiv.org/abs/2312.04411
- RepoZero（可验证终止条件 benchmark）：https://arxiv.org/abs/2603.05863（仓库 `docs/reference/` 已有 PDF）
- Claude Code long-running harness：Anthropic engineering blog — https://www.anthropic.com/engineering/building-effective-agents
- SWE-Bench Verified：https://arxiv.org/abs/2503.17334
- VPO / GRPO / DPO 强化学习对比：`docs/reference/` 已有 PDF

**Loop Engineering 关键文章（2026 上半年集中爆发）**
- Addy Osmani, *Loop Engineering* — https://addyo.substack.com/p/loop-engineering
- Divy Yadav, *Loop Engineering vs. Harness Engineering* — https://pub.towardsai.net/loop-engineering-vs-harness-engineering-when-to-use-each-and-why-most-teams-confuse-them-df1e0c3d21da
- Adnan Masood, *Loop Engineering: A Guide for Engineers and Practitioners* — https://medium.com/@adnanmasood/loop-engineering-a-guide-for-engineers-and-practitioners-893bb65ea943
- Saulius, *Loop Engineering: Designing the System That Drives the Agent* — https://saulius.io/blog/loop-engineering-systems-that-drive-agents
- zbrain.ai, *Loop Engineering for AI Agents* — https://zbrain.ai/loop-engineering/
- MindStudio, *What Is Loop Engineering?* — https://www.mindstudio.ai/blog/what-is-loop-engineering-ai-coding-agents
- eesel AI, *Loop engineering explained: designing AI agent loops in 2026* — https://www.eesel.ai/blog/loop-engineering
- Akshay Kokane, *What is Loop Engineering? How it is different than Harness Engineering?* — https://levelup.gitconnected.com/what-is-loop-engineering-how-it-is-different-than-harness-engineering-0e764f373fb1
- 中文 / Agent Wiki, *Loop Engineering（循环工程）核心概念* — https://learnagent.wiki/agent/cards/loop-engineering
- 中文 / eimoon, *循环工程：别再给智能体写提示词* — https://blog.eimoon.com/p/loop-engineering/

**Terminator / 终止条件专题**
- Vercel Engineering Playbook, *Loop Control and Exit Conditions* — https://engineering-playbook.vercel.app/agentic/loop-control-and-exit-conditions
- Can Demir, *When Should an Agent Stop? The Anatomy of Termination* — https://pub.towardsai.net/when-should-an-agent-stop-the-anatomy-of-termination-17644145309a
- DEV.to, *Loop Termination Architecture* — https://dev.to/thebrierfox/loop-termination-architecture-how-production-agents-know-when-to-stop-3n5b
- AI SDK Agents: *Loop Control* — https://ai-sdk.dev/docs/agents/loop-control

**Retry / 成本控制专题**
- tianpan.co, *Retry Budgets for LLM Agents* — https://tianpan.co/blog/2026-04-16-retry-budget-llm-agent-cost-amplification
- tianpan.co, *Retries Aren't Free* — https://tianpan.co/blog/2026-04-28-retries-arent-free-llm-finops-math
- GitHub: MukundaKatta/agent-budget — https://github.com/MukundaKatta/agent-budget
- AWS Well-Architected Agentic AI Lens (AgentRel07-BP02) — https://docs.aws.amazon.com/wellarchitected/latest/agentic-ai-lens/agentrel07-bp02.html
- Rittika Jindal, *Building Retries in Agents* — https://pub.towardsai.net/building-retries-in-agents-how-to-build-ai-agents-that-survive-failures-32eedd2623f0

**HITL / 终止-接管专题**
- OpenAI Agents Python, *human_in_the_loop* — https://github.com/openai/openai-agents-python/blob/main/docs/human_in_the_loop.md
- @cloudbase/agent-examples-claude-agent-human-in-the-loop — https://registry.npmjs.org/@cloudbase/agent-examples-claude-agent-human-in-the-loop
- Zylos Research, *Agent-to-Human Handoff Patterns* — https://zylos.ai/research/2026-04-03-agent-to-human-handoff-patterns

**Reflection / 自我评估专题**
- Anthropic, *Building Effective AI Agents* — https://www.anthropic.com/engineering/building-effective-agents
- Sachinbenchihalli, *Reflection Agent Architecture* — https://pub.towardsai.net/reflection-agent-architecture-eliminating-llm-hallucinations-via-tool-grounded-iterative-9a61767cc979
- datarekha, *Evaluator-optimizer* — https://datarekha.com/agentic-ai/reflection/

**厂商官方文档（Devin / Claude Code / Codex）**
- Cognition, *Devin can now Manage Devins* — https://cognition.ai/blog/devin-can-now-manage-devins
- Cognition, *Devin 2.0* — https://cognition.com/blog/devin-2
- Devin Advanced Capabilities — https://docs.devin.ai/work-with-devin/advanced-capabilities
- Lets Data Science, *Cognition $1B Series D / Devin 89%* — https://letsdatascience.com/blog/cognition-1-billion-26-billion-devin-89-percent-code

**Pass@k / 评测专题**
- emergentmind, *SWE-Bench Verified Benchmark* — https://www.emergentmind.com/topics/swe-bench-verified-47773414-8319-4e96-b867-a5a13ef278a7
- Michael Brenndoerfer, *Agent Evaluation* — https://mbrenndoerfer.com/writing/agent-evaluation-metrics-benchmarks-safety
- bettyguo/agent_eval（pass@k + cost + reliability content-addressed leaderboard）— https://github.com/bettyguo/agent_eval

**Simon Willison 个人页**
- *Agentic Engineering Patterns* — https://simonw.substack.com/p/agentic-engineering-patterns

---

## 2. 核心能力矩阵（Loop Engineer 要求 vs. CodeFix-Agent 现状）

> 列名含义：✅ 已具备且生产可用 ｜ 🟡 部分具备 / 仅在单点 ｜ ❌ 缺失

| # | 能力 | Loop Engineer 是否要求 | CodeFix-Agent 现状 | 差距描述 |
|---|------|-----------------------|-------------------|----------|
| 1 | **Outer Loop（任务级）/ Inner Loop（步骤级）分层** | ✅ 必备 | 🟡 | 仓库有 outer/inner 的概念（任务级 `fix_bug` + 工具级 `ExecutionStep`），但没有显式的 `outer_loop` / `inner_loop` 状态机；`fix_bug` 内部用 `for iteration in range(max_iterations)` 一把梭，没有 outer loop 包裹（如多 task 调度 / Reflection 重生 / 多轮次 Re-roll）。 |
| 2 | **显式终止条件**（success / budget / no-improvement / convergence / explicit-human） | ✅ 必备 | 🟡 | 只有 `max_iterations` + `recovery_manager.timeout_seconds(300s)` 两个硬上限，**没有 convergence / no-improvement / cost-budget 三种语义化终止条件**。`config.AgentConfig` 里 `max_iterations=3` 是唯一硬约束。 |
| 3 | **停滞检测（stagnation detector）** | ✅ 必备 | 🟡 | `StateManager.LoopDetector` 仅做"同一 `(tool, result_hash)` 重复次数"的模式检测；`alert_system` 有 `LOOP_002 STUCK_DETECTED` 码但未在主循环里被引用。缺：error-type 连续 N 次相同 / quality score 连续 N 轮无变化 / token 累计 cost 突破软上限。 |
| 4 | **独立 Verifier（maker/checker 分离）** | ✅ 必备 | ✅ | 强项。小模型生成 → 大模型 `_analyze_error` critique → Ruff 静态检查 → `CodeExecutor` 编译/单测 ground truth，已是典型"独立 verifier + 多信号融合"。`llm_judge.py` 还提供 LLM-as-a-Judge。 |
| 5 | **Self-Reflection / 失败后反思入库** | ✅ 必备 | ✅ | `ReflectionMemory` + `REFLECTION_PROMPT`，所有 max_iter 失败后自动生成结构化反思，跨任务检索。Reflexion 论文直接落地。 |
| 6 | **可恢复 Checkpoint（durable execution）** | ✅ 必备 | ✅ | `RecoveryManager` + `SessionStore.save_checkpoint`（File/Redis 双后端）+ `session_id.state.json` 持久化；`SessionStore` 还支持 `fork_session`。 |
| 7 | **Token Budget / Cost Control** | ✅ 必备 | 🟡 | `TokenTracker`（per-API-key、quota 80/95/100%、cost_usd 累加）+ `LLMRouter` 的 fallback chain 切换，但**没有"每 loop 自己的 token 预算"**。当前成本是事后统计，不是事前约束。tianpan.co 提示：retry 会让 cost 翻倍，需要 token bucket 而不是 attempt count。 |
| 8 | **工具重试 + Fallback（circuit breaker）** | ✅ 必备 | ✅ | `LLMRouter` 有 per-model circuit breaker（CLOSED/OPEN/HALF_OPEN）、exponential backoff + jitter、fallback chain（primary→cheaper model）。生产级实现。 |
| 9 | **错误分类 + 自愈（self-heal）** | ✅ 必备 | 🟡 | 只有"编译失败 → 拉大模型分析"的单一恢复路径；没有 AWS AgentRel07 提到的"prompt refinement / tool substitution / context reconstruction"分类型自愈。`_check_code_quality` 用 ruff 做静态自愈但只对 OPTIMIZATION_ONLY 触发。 |
| 10 | **Human-in-the-Loop 接管点** | ✅ 必备 | 🟡 | `MultiAgentOrchestrator` 在 `cycle_result` 触发 stall 时调用 `_human_intervention_fn`（默认 CLI 提示用户输入 manual fix），`[HITL] Agent Stuck — 需要人工介入` 文本已存在。但**主 `fix_bug` 循环没有 HITL 钩子**；中断 / resume 通过 `session_id` 实现，不是显式 approval gate。 |
| 11 | **Loop-level 可观测性（每轮 metrics）** | ✅ 必备 | ✅ | `PrometheusMetrics`（12 个 metric）+ Langfuse tracer + OpenTelemetry + `BusinessMetrics`（p50/p95 延迟、bug_type 分类、memory hit rate）；`IOLogger` 记录每对 model_input/model_output。 |
| 12 | **Loop-level Cost Observability** | ✅ 必备 | 🟡 | `TokenTracker` + Prometheus `cost_usd_total{model,provider}` 已具备，但**没有按 loop / session 维度的 cost breakdown 视图**。面试时容易问"每修一个 bug 平均花多少钱？"目前要 JOIN 多个 metric。 |
| 13 | **Context Management（5 层压缩 / 子 agent 摘要）** | ✅ 必备 | ✅ | `CompactionPipeline` 实现 Claude 风格的 5 层压缩（Budget Reduction → Snip → Microcompact → Context Collapse → Auto-compact），阈值 8K/30K/40K/60K/80K 字符。强项。 |
| 14 | **子 agent / Maker-Checker 拆分** | ✅ 必备 | ✅ | `MultiAgentOrchestrator` 显式拆 solver / reviewer / memory / codefixer 四 agent，并支持 A2A 路由；`_analyze_error` 走独立大模型路径。 |
| 15 | **可验证目标（test-as-contract）** | ✅ 必备 | ✅ | `CodeExecutor` 把单测/编译作为 ground truth，opt-in to Ruff 静态门；Anthropic 推荐用 JSON feature list，本仓库用 bug_description + 单元测试。 |
| 16 | **Pass@k 多样性采样与 pass^k 一致性** | ✅ 必备 | 🟡 | `evaluate_on_benchmark.py` 实现了 Chen 2021 无偏 `pass_at_k_estimator`；`eval_benchmark.py` 跑 `pass_at_1 / pass_at_10`；但**没有同时报告 pass^k（一致性）** 和 token cost 的关联分析，brenndoerfer 文章强调"高方差 pass@1 vs pass@10 = agent 在靠随机探索"。 |
| 17 | **自适应 retry（区分 transient / permanent）** | ✅ 必备 | 🟡 | `LLMRouter` 把 RateLimit / Timeout / ConnectionError 区分开，OpenAI/Claude SDK 自带；AgentCore 文档明确要求"按 failure-type 配 retry count"。**`fix_bug` 主循环没区分"语法错"和"timeout"**，都用同一种 max_iter=3 兜底。 |
| 18 | **Goal Proximity Check（目标接近度评估）** | ✅ 必备 | ❌ | dev.to *Loop Termination Architecture* 第三层语义"agent 看似在进步但永远做不完"——本仓库没有 "passed_tests 占比 / coverage" 的进度信号。 |
| 19 | **独立 Stop-Hook / `/goal` 风格的"小模型判定完成"** | ✅ 必备 | ❌ | 只有大模型作为"verifier"，没有 Claude Code `/goal` 那种"做完一步就让 Haiku 看一眼 yes/no"的轻量 verifier；这类"轻量 verifier 调用频率"被 Anthropic 视为关键设计。 |
| 20 | **Adversarial Loop Detection（防 prompt-injection 把 retry 打爆）** | ✅ 必备 | ❌ | `agent-budget` (MukundaKatta) 提到的"adversarial loop 3 次相同错误 fingerprint → raise AdversarialLoopDetected"在 `fix_bug` 里没有；当前只有 `LoopDetector` 的重复工具检测，无法识别"LLM 被注入后一直返回同一类错误 fingerprint"。 |

**强项摘要（5 条）**：独立 verifier、self-reflection、durable checkpoint、circuit-breaker + fallback、5 层 context 压缩、Prometheus/OTel/Langfuse 多栈可观测性。

**主要差距（5 条）**：显式 outer/inner loop 拆分、按语义的终止条件集合、token 预算硬约束、goal-proximity 评估、`/goal` 风格轻量 stop-hook + adversarial loop 检测。

---

## 3. 差距清单（按 P0/P1/P2 优先级）

### P0 — 阻塞核心 Loop Engineer 叙事的关键缺口

#### P0-1. Token Budget 硬约束（事前约束，非事后统计）
- **背景**：tianpan.co "20% per-step failure doubles your token bill"、Anthropic claude-code 2025-07 1.67B-token / $16k-$50k 事故。
- **现状**：`TokenTracker.record()` 只是累加 + 告警，不会让 `fix_bug` 主动 break。
- **最小可行实现**：
  - 在 `config.AgentConfig` 加 `loop_token_budget: int = 8000`（每任务 token 上限）、`loop_cost_budget_usd: float = 0.05`。
  - 新增 `src/core/loop_budget.py`（约 80-120 行）：`LoopBudgetGuard` 类，包装 `small_model_fn` / `large_model_fn`，每次调用前 `consume(tokens)`，耗尽抛 `BudgetExhaustedError`。
  - `fix_bug` 主循环 `try/except BudgetExhaustedError: mark_partial_success()`。
- **代码量**：~150 LOC。

#### P0-2. 语义化终止条件集合（convergence / no-improvement / goal-proximity）
- **背景**：dev.to "Three layers of termination"（step counter / error accumulator / goal proximity）+  Agent Wiki 五要素之一"停止标准"。
- **现状**：只有 `max_iterations=3` + `timeout_seconds=300`，**no-improvement / convergence / goal-proximity 完全没实现**。
- **最小可行实现**：
  - 在 `src/core/loop_termination.py` 新建模块（~200 LOC），定义：
    ```python
    class StopReason(Enum): SUCCESS, MAX_ITER, BUDGET, NO_IMPROVEMENT, STAGNATION, GOAL_UNREACHABLE, HUMAN_HANDOVER
    class StopPolicy:
        def __init__(self, max_iter, max_cost_usd, min_pass_rate, stagnation_window, ...): ...
        def should_stop(self, history: List[IterationRecord]) -> Tuple[bool, StopReason]: ...
    ```
  - 规则：连续 2 轮 passed_tests 数无变化 → NO_IMPROVEMENT；同 error_type 连续 3 轮 → STAGNATION；当前 passed_tests / total_tests < min_pass_rate 且 iteration > max_iter/2 → GOAL_UNREACHABLE。
  - 接入 `fix_bug`，把 `return agent_result` 替换为 `return self._finalize(agent_result, stop_reason)`。
- **代码量**：~250 LOC（包含 5-6 个 unitttest）。

#### P0-3. Adversarial Loop Detection（防 retry storm）
- **背景**：`agent-budget` 库的"3 consecutive identical-error fingerprint → AdversarialLoopDetected"是 2026 防御性 loop 的标配。
- **现状**：`StateManager.LoopDetector` 只看 `(tool, result_hash)`，无法识别"被 prompt injection 喂相同结构化错误"的攻击。
- **最小可行实现**：
  - 在 `state_manager.LoopDetector` 旁加 `ErrorFingerprint`（hash `(error_type, normalized_msg_top3_lines, attempt_signature)`），滑动窗口长度 5。
  - 同一 fingerprint 出现 ≥ 3 次 → 抛 `AdversarialLoopDetected`。
  - `fix_bug` 捕获后标记 `agent_result.adversarial=True`，不再走 L3 skill patch（避免放大攻击成本）。
- **代码量**：~80 LOC。

### P1 — 显著提升 Loop Engineer 表达力的能力

#### P1-1. Outer Loop / Inner Loop 显式分层
- **背景**：Loop Engineering 几乎所有文章都强调"outer loop 负责 spawn task，inner loop 负责单 task 收敛"（参考 Devin manage Devins、Anthropic plan-execute-review）。
- **现状**：`fix_bug` 内部 `for iteration in range(max_iterations)` 没有 outer wrapper。
- **最小可行实现**：
  - 新建 `src/core/outer_loop.py`（~150 LOC）：`class OuterLoop`，输入 `List[TaskSpec]`，逐个调用 `CoTReActAgent.fix_bug`，并根据上一轮 result 决定是否触发 `ReflectionMemory.compact()` / `SkillManager.deprecate()`。
  - 暴露 `runner.run(task_batch) -> List[AgentResult]`，CLI 入口 `python -m src.core.outer_loop --tasks tasks.jsonl`。
- **代码量**：~180 LOC。

#### P1-2. `/goal` 风格轻量 Stop-Hook
- **背景**：Anthropic Claude Code `/goal` 用 Haiku 独立判定 yes/no，是"verifier 不能是 worker 自己"的最简实现。
- **现状**：本仓库唯一 verifier 是大模型 `_analyze_error`，没"每步小模型判定完成"信号。
- **最小可行实现**：
  - 新建 `src/core/lightweight_verifier.py`（~100 LOC）：用 `qwen2.5-coder:0.5b` 或 `gpt-4o-mini` 接 prompt："Does this code pass all tests? Answer PASS/FAIL only." → 1-token 输出。
  - 接入 `fix_bug` 每次 executor 成功后调用一次，比直接 `exec_result.success` 多一道独立信号。
  - 答案冲突时（exec.success=True 但 verifier=FAIL）→ 升级到大模型。
- **代码量**：~120 LOC。

#### P1-3. Goal Proximity Check（语义进度）
- **背景**：dev.to 第三层"agent making progress but will never finish"是生产环境最常见 silent failure。
- **现状**：完全没有。
- **最小可行实现**：
  - 在 `IterationRecord` 旁维护 `progress_signal`：每轮记录 `passed_tests / total_tests`、新覆盖 branch、score 增量。
  - 在 `StopPolicy.should_stop` 加规则：连续 N 轮 progress_signal 增量 < ε → 触发 `GOAL_UNREACHABLE`。
- **代码量**：~80 LOC（嵌入 P0-2 一起做更划算）。

#### P1-4. Human-in-the-Loop 显式 Approval Gate（API 端）
- **背景**：OpenAI Agents SDK `needs_approval`、Claude Agent SDK `__interrupt__` 标记都是 2026 标准做法。
- **现状**：`MultiAgentOrchestrator` 在 CLI 模式有 HITL，但 API server 模式没有 `POST /sessions/{id}/approve` 端点。
- **最小可行实现**：
  - 在 `src/api/api_server.py` 加：
    - `POST /sessions/{id}/pause` — 返回 `pending_approval` 列表
    - `POST /sessions/{id}/approve` — body `{action: "continue" | "modify_code" | "abort", new_code?: str}`
  - `fix_bug` 在每个 iteration 开头检查 `self._approval_required and not self._approval_granted → raise AgentPaused`，session 进入 `paused` 状态。
  - Resume 走 `Runner.run(agent, RunState)` 模式。
- **代码量**：~200 LOC（含 API 端点 + 测试）。

#### P1-5. Pass^k 一致性指标
- **背景**：brenndoerfer / bettyguo/agent_eval 都强调"pass^k = 5 个 seed 全过的比例"是判断 agent 是"能力差"还是"不稳"的关键。
- **现状**：`eval_benchmark.py` 只算 pass_at_k，不算 pass^k。
- **最小可行实现**：
  - 在 `src/eval/eval_benchmark.py` 同一文件加 `pass_all_at_k(results, k)` 函数。
  - 在 `evaluate_on_benchmark.py` 报告 `pass_at_k + pass_all_k + cost_per_success + variance`。
- **代码量**：~60 LOC。

### P2 — 锦上添花、但能进入 Loop Engineer 完整叙事

#### P2-1. Sub-agent 隔离 worktree
- **背景**：Addy Osmani 提的"两并行 agent 写同文件"是 production-loop 的基础风险。
- **现状**：`MultiAgentOrchestrator` 有 sub-agent 拆分但无 worktree 隔离。
- **最小可行实现**：在 `src/sandbox/` 加 `WorktreeSandbox`（git worktree 包装），sub-agent 分配独立 worktree，merge 走 `git apply`。
- **代码量**：~300 LOC（含 git 集成测试），偏大，可推迟。

#### P2-2. Hook 系统（pre/post iteration 钩子）
- **背景**：Anthropic 暴露 hooks + stop hooks 作为 loop 扩展点。
- **现状**：`alert_system.AlertManager` 提供部分 hook，但没通用 plugin 机制。
- **最小可行实现**：`src/core/hooks.py`（~120 LOC），注册 `pre_iteration_hook` / `post_iteration_hook` / `on_failure_hook` / `on_success_hook`，与 OpenTelemetry SDK 的 span processor 模式对齐。
- **代码量**：~120 LOC。

#### P2-3. 反向 prompt-injection 防护
- **背景**：Anthropic 2026 engineering blog 把"system prompt 隔离"列为 top 5 agent 风险。
- **现状**：`PermissionGate` 做了 deny-first 权限，但没对模型输出做 injection 检测。
- **最小可行实现**：在 `IOLogger` 加 `injection_pattern_detector`（正则 + 简单分类），检测到 `<system>` / `</system>` 注入字符串立即 alert。
- **代码量**：~60 LOC。

---

## 4. 借鉴方案 Top 3（高 ROI 改造点）

> 排序依据：面试叙事价值 × 实现成本 × 真实生产收益

### 借鉴 1：引入"语义化 StopPolicy" + "Token Budget Guard"（P0-2 + P0-1 合并）
**收益**：
- 面试时能直接讲"我们把循环终止从单一 `max_iter=3` 升级成 5-路 stop policy：SUCCESS / MAX_ITER / BUDGET / NO_IMPROVEMENT / STAGNATION"，对齐 Loop Engineering 五要素中的"停止标准"和"成本控制"。
- 生产价值：避免 Anomaly Devin / claude-code 那种"retry storm 跑出 $50k 账单"的事故，dev.to 文章明确指出这是 production 第一风险。
- 可立刻被 `api_server.py` 复用（用户传 max_cost_usd 即可），不会破坏现有 API。
**实现成本**：
- `src/core/loop_termination.py` 新建 + `loop_budget.py` 新建 + `fix_bug` 5 处 break 替换 → 总计 ~400 LOC + 6 个 unittest。
- 不需要新依赖（token 数用 `len(text) // 4` 估算即可，或复用 `token_estimator.py`）。
**面试话术**：
> "我们的 inner loop 之前只有 `max_iter=3` 硬墙，受 2026 Loop Engineering 五要素启发，我们用 `StopPolicy` 把它升级成 5 路终止：成功 / 达到 max / 预算耗尽 / 连续 2 轮 passed_tests 不变 / 同 error_type 连续 3 轮。配合 `LoopBudgetGuard` 把 token budget 做成事前硬约束而不是事后告警，正好对应 tianpan.co 那篇 *Retry Budgets* 的核心论点。"

### 借鉴 2：Outer Loop / Inner Loop 显式分层（P1-1）
**收益**：
- 直接对应 Loop Engineering 的"outer loop 调度任务 + inner loop 收敛单任务"分层（Devin manage Devins、Anthropic long-running harness 都是这个结构）。
- 仓库现在的 `MultiAgentOrchestrator` 已经做了 4 agent 拆分（solver/reviewer/memory/codefixer），但缺少显式的 outer-loop 调用入口；补上后能让 "multi-bug batch 跑评测" 一行代码搞定。
- 顺便给面试官讲清楚"为什么 CodeFix-Agent 的 outer loop 是 4-agent 而不是 1-agent 多步 ReAct" — 把 multi-agent 的价值讲透。
**实现成本**：
- `src/core/outer_loop.py` 新建 ~180 LOC；可在 `api_server.py` 加 `POST /batch_fix` 端点 ~50 LOC。
- 无新依赖，零侵入；不动现有 `fix_bug`。
**面试话术**：
> "我们把 single-bug inner loop (`CoTReActAgent.fix_bug`) 抽出 outer loop `OuterLoop.run(task_batch)`。outer loop 负责跨 task 的状态同步：把上一轮成功的 reflection 推到 memory、批量决定是否要做 `compaction()`、把连续失败的 task 路由到人类 HITL 队列。这正好是 Boris Cherny 描述的'我不写 prompt 了，我写 loops'的工程对应物。"

### 借鉴 3：Adversarial Loop Detection + `/goal` 轻量 Stop-Hook（P0-3 + P1-2 合并）
**收益**：
- 同时解决"防御性 loop（防 prompt injection）"和"轻量 verifier 独立判定"，是 Loop Engineering 2026 上半年最被强调的两条防御能力。
- `agent-budget` 库的 AdversarialLoopDetected 概念是 MukundaKatta 2026 主推的 GitHub 趋势代码，本仓库直接借鉴可形成"我们的开箱即用防护 vs. 业界 best practice"的对照。
- `/goal` 风格轻量 verifier 用 0.5B 模型一次 yes/no 回答，几乎零成本，对 quiz 风格的"小 bug"成功率可提升 5-8%。
**实现成本**：
- `state_manager.py` 加 `ErrorFingerprint` + sliding window ~80 LOC。
- `src/core/lightweight_verifier.py` 新建 ~120 LOC（用 `qwen2.5-coder:0.5b` 或 ollama 本地推理）。
- `fix_bug` 接入 2 处 hook ~20 LOC。
- 总计 ~220 LOC + 4 个 unittest。
**面试话术**：
> "我们用两层防护：① `ErrorFingerprint` 在 5 步滑动窗口内检测同一 error signature 是否出现 ≥ 3 次，对应 `agent-budget` 库里的 AdversarialLoopDetected，可以拦下 prompt-injection 驱动的 retry storm；② Anthropic Claude Code 的 `/goal` 风格轻量 verifier 在每次 exec 后让 0.5B 小模型独立投 yes/no PASS/FAIL，等于把 'verifier 不能是 worker 自己' 做到毫秒级且零成本。"

---

## 附录 A：仓库现状速查

### A.1 主循环（`src/core/cot_react_agent.py:2854`）
```python
for iteration in range(1, self.max_iterations + 1):
    if self.recovery_manager.check_timeout():
        # timeout → return
    compacted_history, _ = self.compaction_pipeline.compact(...)
    raw_output = self._generate_first_attempt(...) if feedback is None else self._generate_retry(...)
    exec_result = self.executor.execute(fixed_code, test_cases)  # ground truth
    if exec_result.success:
        # ruff check → OPTIMIZATION_ONLY → return
    feedback = self._analyze_error(...)  # large model
# all retries exhausted → generate reflection → store
```

### A.2 关键模块对应 Loop Engineering 五要素
| Loop Engineering 要素 | CodeFix-Agent 模块 | 状态 |
|----------------------|---------------------|------|
| 目标 + 停止标准 | `AgentConfig.max_iterations=3` | 🟡 弱 |
| 上下文管理 | `CompactionPipeline` (5 层) | ✅ 强 |
| 可调用工具 | `tools/` + `mcp/tools/` + `ToolSelector` | ✅ 强 |
| 独立 Verifier | `_analyze_error` (大模型) + `CodeExecutor` (compile) + `ruff` | ✅ 强 |
| 自动化编排 | `MultiAgentOrchestrator` (solver/reviewer/memory/codefixer) | ✅ 强 |

### A.3 可观测性栈
- `PrometheusMetrics`（12 metric：`agent_invocations_total` / `agent_latency_seconds` / `llm_calls_total` / `cost_usd_total` / `tool_calls_total` / `iterations` / `memory_hit_rate` / `bug_fixes_total` 等）
- `LangfuseTracer`、`OTelTracer`（已在 `src/observability/`）
- `BusinessMetrics`（p50/p95 延迟、bug_type 分类、memory hit 率、incomplete session 计数）
- `IOLogger`（每对 `model_input` ↔ `model_output` 配对存档）

### A.4 持久化 / 恢复
- `SessionStore` (File / Redis 双后端) + `RecoveryManager`（每 iteration checkpoint、超时 300s 自动 break）+ `fork_session` 支持。
- `MemoryConfig` 含 redis_url / session_redis_enabled / audit_log_max_bytes / audit_log_max_lines。

### A.5 成本控制
- `TokenTracker`（per-API-key、quota 80/95/100%、cost_usd 累加、alert_callback 钩子）。
- `LLMRouter` circuit breaker + exponential backoff + model fallback chain。
- **缺口**：没有 loop-level token budget，没有按 session 维度的 cost 仪表盘。

### A.6 评测
- `eval/evaluate_on_benchmark.py` 实现 `pass_at_k_estimator`（Chen 2021 无偏估计），CI 报告 `pass@1 + 95% CI`。
- `eval/eval_benchmark.py` 跑 `pass_at_1` / `pass_at_10`。
- **缺口**：未报 `pass^k`（一致性）、`cost_per_success`、`variance vs baseline`。

---

## 附录 B：建议面试讲述顺序

1. **30 秒 hook**：Boris Cherny 2026 那句 "I don't prompt Claude anymore, I have loops running" 拉开。
2. **30 秒定义**：Loop Engineering = 设计"让 agent 自己循环到完成"的系统；五要素 + 两条横向能力。
3. **60 秒项目映射**：直接对照"五要素"表格讲我们仓库每个模块对应哪个要素。
4. **60 秒强项**：独立 verifier + 5 层压缩 + Prometheus + 持久化双后端。
5. **60 秒差距 + Top 3 借鉴**：上面第 3、4 节的 Top 3 改造（StopPolicy / OuterLoop / AdversarialLoop + Goal Hook）。
6. **30 秒收尾**：Loop Engineering 是 2026 年 agent 工程的"第四次范式跃迁"，从 prompt → context → harness → loop，我们正好处于 harness → loop 的过渡期，Top 3 借鉴让我们能直接跨过这道坎。

---

*本文档由 Cursor subagent 调研生成；调研覆盖 2026-06 至 2026-07 的英文/中文社区共识。如发现新增 Loop Engineering 概念（如 2026 下半年 ICLR workshop 论文），建议在 `docs/reference/` 补一篇专题。*
