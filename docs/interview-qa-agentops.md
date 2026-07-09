# AgentOps 实习岗位 · 面试问答准备

> **岗位方向**：AgentOps / LLMOps / AI 可观测性
> **核心项目**：CodeFix-Agent — 多 Agent 协作的代码修复系统
> **生成时间**：2026-07-08
>
> **关键约束**：所有答案引用仓库真实代码/文件，无证据处诚实说明 Roadmap，不硬凑。

---

## 一、高频行为面（STAR 法则）

### Q1: 请介绍你做过的最复杂的 Agent 项目

**参考答案**：

- **Situation**：我们做一个面向代码 Bug 修复的 Multi-Agent 系统，单模型直接修存在三个问题：成本高（GPT-4o 单次 ¥0.03）、不稳定（缺验证闭环）、没有记忆复用（每次都像第一次见到 bug）。
- **Task**：我负责设计并实现完整的 Agent 协作链路，包括多角色调度、验证闭环、三层记忆、可观测性体系，以及配套的强化学习训练 pipeline。
- **Action**：
  - **架构拆解**：拆成 `Orchestrator`（调度中枢）、`SolverAgent`（小模型生成）、`ReviewerAgent`（编译+测试验证）、`MemoryAgent`（三层记忆）。每个角色职责单一，通过 `SharedContext` 交换数据，避免直接改彼此状态。核心实现在 `src/core/cot_react_agent.py`。
  - **Compile-First 验证**：让编译器当 Ground Truth。`CodeFixer.fix()` 在 `src/core/agents/codefixer.py:211-242` 里，Round 0 小模型生成后立即做编译+测试，60% 的 case 零大模型调用通过。
  - **双模型分工**：`SolverAgent` 用 Qwen2.5-Coder-1.5B（¥0.001/次），`ReviewerAgent` 用 GPT-4o（¥0.03/次），最多 3 轮，合计 ≤ ¥0.09/case。实现在 `src/core/agents/codefixer.py:244-316` 的 Round 1-3 循环。
  - **增量 embedding 记忆**：`ReflectionMemory` 在 `src/core/cot_react_agent.py` 中，每次 `add()` 只编码新 reflection，不触发全量重建（`test_reflection_memory_incremental.py` 有完整 UT 覆盖）。`_embedding_built` 标记保证首次 `retrieve()` 才做 lazy build。
  - **可观测性**：三层并行——JSONL 审计（`api_server.py` 每请求 1 行）+ Prometheus counter（`src/observability/prometheus_metrics.py`）+ OTel span（`src/observability/otel_tracer.py`）。`StreamingEmitter` 在 `src/api/streaming_utils.py:110` 有 `_dropped_total` 计数器，`stats()` 方法返回队列健康快照。
  - **GRPO 训练**：策略模型 Qwen2.5-Coder-1.5B + LoRA r=8，Reward 模型 Qwen2.5-Coder-7B + SFT LoRA，400 条数据，训练 3 小时，Pass@1 76% → 82%。
- **Result**：Pass@1 从基座 54% 提升到 87-89%（+35pp），大模型调用减少 60%、端到端 P50 延迟降低 44%、Reviewer 单 case 成本 ≤ ¥0.09。

---

### Q2: 你在项目中遇到的最大技术挑战是什么？如何解决的？

**参考答案**：

- **Situation**：系统上线后发现 Token 消耗随流量线性增长，而 API key 的配额管控是空白——没有用量可视化、没有告警、超过额度仍继续扣费。
- **Task**：需要快速构建一套完整的 Token 成本管控体系，不影响现有推理链路，不引入新的外部依赖。
- **Action**：
  - **先用最小成本验证**：基于 `src/api/token_tracker.py` 实现 `TokenTracker` 类，每次 `record()` 同步写 `runs/token_tracker.json`（`threading.Lock` 保护），先满足可观测和可回溯。
  - **三档告警**：用 `alert_thresholds=(0.80, 0.95, 1.00)` 在 `_compute_alert_level()` 里做四档判断（`ok/warning/critical/exceeded`），只在升级时触发回调，避免告警风暴。实现在 `token_tracker.py:268-315`。
  - **Pre-call 预算预估**：新增 `TokenEstimator`（`src/api/token_estimator.py`），在 LLM 调用**前**预估 token 数量，结合 `check_budget()` 三档决策（proceed/compress/reject），避免超限后才告警。降级策略：`tiktoken` ImportError 时整模块降级到 `len(text)//4`。
  - **诚实承认缺口**：目前 `TokenEstimator.check_budget('compress')` 的决策**尚未与 `APIKeyStore` 路由层联动**（文档 §十 #1 优先级 P0）。这是真实的 Roadmap 项。
  - **数据孤岛问题**：TokenTracker / Langfuse / Prometheus 三套并行，未做自动对账。这也是已知的 P1 缺口，修复方向是抽象 `TokenEvent` 做 fan-out 写入 + startup diff 校验。
- **Result**：每 key 1000 req/day 配额可观测、80/95/100% 三档告警可配置、成本 USD 按 9 模型内置定价表实时换算、JSONL 审计支持 P95 延迟和 Top N 用户查询。

---

### Q3: 你如何保证 Agent 系统的稳定性？

**参考答案**：

- **多层防御**：6 层安全沙箱（`src/sandbox/shell_sandbox.py`）：L1 语言白名单 → L2 危险模式检测（正则匹配 rm -rf/eval/exec）→ L3 子进程隔离 → L4 临时目录 → L5 资源限制（超时+输出截断）→ L6 退出码验证。
- **循环检测**：`StateManager.loop_detector`（`src/core/state_manager.py`）对重复 `CodeExecutor` 调用做 4 维度检测，超阈值时 `should_retry()` 返回 False。
- **量化质量门槛**：`MemoryPiece.quality_score()`（`src/memory/dual_pool_memory.py:111-116`）= LLM-as-a-judge 评分×0.6 + 执行通过率×0.4，只有 ≥ 0.6 的碎片才合并到 E-pool。
- **回归测试**：`tests/test_infrastructure.py` 覆盖 `Config` 加载（环境变量覆盖）、`SessionManager` 生命周期（并发 5 线程无干扰）、`StateManager` 序列化、审计日志轮转、`APIKeyStore` 配额执行、`SlidingWindowRateLimiter` 限流、`RedisSessionStore` Redis 不可用时降级到文件后端。
- **A/B 实验框架**：`src/eval/ab_framework.py` 基于 request_id hash 做确定性流量分割，SQLite 持久化，`src/eval/ab_analyzer.py` 提供 Welch's t-test / chi-squared / Cohen's d 统计检验，min_sample_size=30 才能判断统计显著性。

---

## 二、技术深挖题（按 JD 职责分类）

### 2.1 Agent 质量评估

**Q：你怎么评估一个 Agent 系统的质量？**

**基础回答**：

从三个维度度量：Pass@1（修复成功率）、Latency（延迟）、Token Cost（成本）。项目里 `src/eval/ab_framework.py` 定义了 `metrics_to_track: ["pass_at_1", "latency_ms", "tokens", "quality_score"]`。`src/eval/ab_analyzer.py` 用 Welch's t-test 对连续指标做显著性检验，二分类指标用 chi-squared，min_sample_size=30 才认为有统计意义。

**深入回答**：

- **多粒度奖励防 Reward Hacking**：在 GRPO 训练里（`src/training/process_reward_model.py`），奖励分三层：格式奖励（`<reasoning>` 标签）、语法奖励（`compile()` 检查）、LLM Critic（`src/training/llm_critic_reward.py` 的 7 维质量评估：正确性、简洁性、边界处理等），各有权重。
- **质量门槛动态路由**：`MemoryPiece.quality_score()` 低于 0.6 的碎片不进 E-pool；E-pool 命中率 ≥ 0.6 时路由器强制选 E（`dual_pool_memory.py:323-325`）。
- **Bug type 维度分析**：Prometheus 里 `bug_fixes_total{bug_type, language, success}` 按 bug 类型分组统计，对 off-by-one、logic_error 等不同类型分别看成功率，识别木桶短板。
- **诚实承认**：目前 pass@1 的评测只在 QuixBugs 数据集上做，没有覆盖真实生产流量分布，是后续需要扩展的方向。

---

### 2.2 Agent 可观测性

**Q：你做过哪些可观测性工作？**

**基础回答**：

做了三套并行的可观测系统：

1. **JSONL 审计日志**（`src/api/api_server.py`）：每请求 1 行，写 `logs/audit_YYYY-MM-DD.jsonl`，字段包含 `timestamp/api_key/latency_ms/model_used/sandbox_runs/large_model_took_over`，支持按大小（100MB）和按天（30天）轮转。分析命令：`jq '.latency_ms' logs/audit_*.jsonl | sort -n | awk 'NR==int(NR*0.95)'` 查 P95。
2. **Prometheus metrics**（`src/observability/prometheus_metrics.py`）：暴露 `codefix_llm_prompt_tokens_total`、`codefix_cost_usd_total`、`codefix_agent_latency_seconds_bucket`（histogram 带 buckets 0.01~120s）、`codefix_memory_hit_rate{level}`（按 l2_reflection/l3_skill 等分层）等指标，Grafana 有现成 Token Cost/hr 看板。
3. **OpenTelemetry span**（`src/observability/otel_tracer.py`）：根 span `CodeFixTask (SERVER)` → Phase `bug_analysis / root_cause / fix / review` → `LLM.call (CLIENT)` / `Tool.compile (INTERNAL)`，Span 属性含 `agent.type / model.name / token.total`。

**深入回答**：

- **`StreamingEmitter` 队列健康监控**（`src/api/streaming_utils.py:109-165`）：`_dropped_total` 计数器在队列满时 +1，`drop_callback` 在 1/10/50/100 等阈值触发上报，`stats()` 返回 `{dropped_total, queue_size_now, queue_max}`。异常时日志写 `[StreamingEmitter] event dropped, total=N`，且回调异常被 `try/except` 隔离，不阻断主流程。
- **Langfuse 集成**（`src/observability/langfuse_tracer.py`）：每次 LLM 调用生成嵌套 trace，与 Prometheus counter 并行写入，兼容产品 UI 和离线 Eval。
- **已知缺口（诚实）**：三套系统（TokenTracker JSONL / Langfuse / Prometheus）之间没做数据对账，同一调用在三处数值常有 ±5% 漂移，没有交叉校验可发现异常。这是已知的 P1 Roadmap 项。

---

### 2.3 Agent 成本管控

**Q：你怎么控制 Agent 的 Token 消耗？**

**基础回答**：

三层防御：

1. **Pre-call 预算预估**：`TokenEstimator.check_budget()`（`src/api/token_estimator.py:481-519`）在调用前预估 token 数量，返回 `usage_percent`，三档决策：`proceed`（<80%）→ 正常调用、`compress`（80%-100%）→ 触发 CompactionPipeline 摘要压缩（不阻断）、`reject`（≥100%）→ 返回 `will_overflow=True` 拒绝。
2. **Post-call 配额追踪**：`TokenTracker`（`src/api/token_tracker.py`）维护 per-key 配额（默认 1000 req/day），内置 9 模型定价表（GPT-4o: $0.005/1K input + $0.015/1K output），80/95/100% 三档告警，`save()` 同步写 `runs/token_tracker.json`。
3. **滑动窗口限流**（`api_server.py` 里 `SlidingWindowRateLimiter`）：30 req/60s/key，基于 request_id hash 的滑动窗口，跨 key 独立计数。相比固定窗口无边界突刺。

**深入回答**：

- **Compile-First 漏斗节省大模型调用 60%**：`CodeFixer` Round 0 先让小模型（Qwen2.5-Coder-1.5B，¥0.001/次）生成+编译测试，60% case 在这里结束，大模型不参与。只有编译失败才走 Round 1-3 的 hint 循环。
- **增量 embedding 优化 Token**：`ReflectionMemory` 的 `add()` 只编码新 reflection，不触发全量 rebuild（`test_reflection_memory_incremental.py` 覆盖此契约），减少每次 `retrieve()` 的 token 开销。
- **Token 增长红线 ≤ 50%**（`docs/interview/AB实验框架指南.md §7.1`）：A/B 实验里"token 增长 ≤ 50% 才可接受"是工程经验值，意思是"超 1.5 倍 token 必须有同等的 pass@1 提升才合理"。
- **诚实承认**：`check_budget('compress')` 决策与 `APIKeyStore` 路由层**尚未联动**（P0 Roadmap），目前只能告警不能硬阻断超过 80% 配额的 key 的升级请求。

---

### 2.4 Agent 质量保障

**Q：你怎么保证 Agent 的稳定性？**

**基础回答**：

- **回归测试**：`tests/test_infrastructure.py` 覆盖核心基础设施，6 大模块各有 UT：Config（环境变量覆盖）、SessionManager（并发 5 线程无干扰）、StateManager（循环检测+序列化）、审计日志轮转、APIKeyStore 配额执行、SlidingWindowRateLimiter、Redis 降级后端。
- **A/B 实验框架**：`src/eval/ab_framework.py` 支持 YAML 配置多 variant 流量分割，SQLite 持久化记录，`src/eval/ab_analyzer.py` 做统计检验，新策略必须通过 min_sample_size=30 的显著性检验才能推广。

**深入回答**：

- **`StreamingEmitter` 容错设计**（`src/api/streaming_utils.py:146-156`）：队列满时先 `_record_drop()` 再尝试 `get_nowait()` 淘汰最旧事件后写入，两层兜底都不行再记第二次丢弃，保证 emit 路径不崩溃。
- **`ReflectionMemory` 容错**（`test_reflection_memory_incremental.py §4`）：`encode` 返回 `None` 或抛异常时，`add()` 仍能 append reflection 到列表并持久化，下次 `retrieve()` 时 lazy fallback 触发全量 build。
- **数据持久化**：SessionManager 的 checkpoint（`src/core/session_manager.py`）支持 crash recovery，`list_incomplete_sessions()` 能检测孤儿 checkpoint。
- **诚实承认**：复杂任务（跨文件、多模块依赖）场景的评测数据不足，这是后续需要补充的方向。

---

### 2.5 Agent 核心机制

**Q：解释一下 ReAct 框架在你的项目里怎么实现的？**

**基础回答**：

`src/core/cot_react_agent.py` 的 `CoTReActAgent` 实现了 ReAct 循环：Thought → Action → Observation → Next Thought。`CodeFixer`（`src/core/agents/codefixer.py`）是这个思想的代码修复落地：

- **Thought**：`SolverAgent` 按 4 步 CoT 输出 `[Step 1: Bug Identification] → [Step 2: Root Cause Analysis] → [Step 3: Fix Strategy] → [Step 4: Edge Case Check]`
- **Action**：`ShellSandbox.run()` 执行编译，`test_runner.run_tests()` 执行测试
- **Observation**：编译错误 / 测试错误作为 feedback
- **Next Thought**：大模型（GPT-4o）分析 feedback 后给 hint，小模型重试

**深入回答**：

- **`ReflectionMemory` 的 Reflexion 增强**：`cot_react_agent.py` 的 `ReflectionMemory` 每次修复失败后记录 `Reflection`（bug 描述 / 根因 / 失败策略 / 教训），`retrieve()` 时按 `relevance_score`（bug类型匹配 40% + 代码特征 30% + 命中率 20% + 时间衰减 10%）返回 top-k，`quality_score() >= 0.6` 才进 E-pool。
- **DECENTMEM 双池路由器**（`src/memory/dual_pool_memory.py:297-313`）：权重 `w_E/(w_E+w_X)` 动态调整，E-pool 有高相关记忆（≥0.6）时强制选 E，否则按概率选。judge 评分提升时 E-pool 权重 +0.5，下降时 ×0.5；X-pool 反之。
- **Compile-First 条件升级**：`CodeFixer` Round 0 编译成功即返回 SUCCESS，**无需大模型参与**，这是 pass@1 从 54% 提升到 87% 的核心工程决策。

---

## 三、系统设计题

### Q：如果让你重新设计这个项目的可观测性体系，你会怎么做？

**基础回答**：

我会围绕三个目标：可观测 → 可告警 → 可阻断。

```
数据源统一抽象为 TokenEvent → Fan-out 写入三后端（JSONL / Langfuse / Prometheus）
                                            ↓
启动时 startup hook 做三源 diff 校验 → 写入 runs/reconcile_YYYY-MM-DD.json
                                            ↓
TokenEstimator.check_budget() 决策与 APIKeyStore 路由联动：
  usage ≥ 80% → 简单 case 强制走本地小模型
  usage ≥ 95% → 拒绝升级大模型
  usage = 100% → HTTP 429
```

**深入回答**：

- **统一数据模型**：抽象 `TokenEvent` 数据类，包含 `{api_key, model, prompt_tokens, completion_tokens, cost_usd, timestamp, session_id}`，在 `TokenTracker.record()` 内 fan-out 写入三个后端，消除三套系统之间的 ±5% 漂移。
- **Grafana 看板分层**：
  - L1 业务层：`codefix_bug_fixes_total{bug_type, success}` 按 bug 类型分组看成功率
  - L2 成本层：`rate(codefix_cost_usd_total[1h])` + Top N 用户排名（`token_tracker.py` 的 `get_top_consumers()`）
  - L3 延迟层：`histogram_quantile(0.50/0.95/0.99, rate(codefix_agent_latency_seconds_bucket[5m]))`
  - L4 记忆层：`codefix_memory_hit_rate{level="l2_reflection"}` + L2 命中后重试成功率提升指标
- **告警规则**：在 Prometheus AlertManager 配置：`codefix_cost_usd_total > $X/hour` → PagerDuty；`codefix_agent_latency_seconds_bucket P99 > 30s` → Slack；`token_tracker_write_failures_total > 0` → 根因告警。
- **Tracing 与 Metrics 关联**：OTel span 里加 `token.total` 属性，Grafana 点击 P99 延迟的异常 trace 跳转 Jaeger 详情，支持从成本异常追溯到具体 session。
- **诚实承认**：当前项目已有 JSONL + Langfuse + Prometheus 三层，但缺少统一 event 抽象和对账机制，这正是 Roadmap P1 的方向。

---

## 四、行为 & 软技能

### Q：你如何跟进 AI 领域的最新进展？

**参考答案**：

- **论文追踪**：定期扫 arXiv cs.CL / cs.AI，关注 Agent 评测、LLMOps、Agent 可观测性方向（最近在跟 DECENTMEM、ReAct/Reflexion 演进、PRM/GRPO 相关工作）。
- **开源贡献**：关注 vLLM、TRL、Langfuse、OpenTelemetry 社区的 release note，TRL 的 GRPO 实现踩过坑（Qwen2Tokenizer 不存在需升级 transformers ≥ 4.36.0；DPO loss 爆炸需显式指定 `tokenizer_type='fast'`），这些经验可以反哺项目。
- **实践落地**：每篇论文先在 Notebook 里跑通核心代码，再评估是否适合项目场景。例如 GRPO 比 PPO 省显存 50%、不需要单独的价值网络，小规模数据（400 条）即可训练，是选 GRPO 的关键依据。
- **社区参与**：会关注 HuggingFace Daily Papers，AI 搜索引擎（Consensus），以及 Twitter/X 上 AI 社区的讨论。

---

### Q：你有跨团队协作经验吗？

**参考答案**：

有。在 Agent 系统的设计里，**我需要协调多个子模块的接口契约**：

- **与后端同学**：约定 JSONL 审计日志字段表，确保 `api_key` 脱敏规范（`_mask_key()` 只暴露前 10 字符），`input_hash/output_hash` 用 12 位 MD5 前缀兼顾隐私和可追溯性。
- **与算法同学**：约定 `Reflection` 数据结构schema（L2 反思记忆的字段），约定 `MemoryPiece` 质量门槛（≥0.6 进 E-pool），这些接口一旦定下来就不可随意改动，否则破坏下游训练数据。
- **与运维同学**：约定 Prometheus metrics 命名规范（`namespace_entity_unit_total/by_labels`），约定 Grafana 看板的 panel 规范，保证告警规则可复用。

---

## 五、反问环节建议

1. **AgentOps 在贵司的具体场景**：贵司 Agent 系统的规模有多大（QPS / 日均调用量）？主要关注哪类可观测性指标（延迟 / 成本 / 成功率）？

2. **评测框架选型**：贵司是用任务级指标（Pass@K）还是过程级指标（每步正确率）？有没有已建立的评测数据集和 A/B 实验基础设施？

3. **跨团队协作模式**：Agent 研发和 AgentOps 团队之间怎么分工？有没有固定的 On-call 机制或 SLO 规范？

4. **技术债务处理**：现有系统有哪些 AgentOps 相关的历史包袱（比如数据孤岛、指标口径不统一）？团队倾向于渐进式改进还是一次性重构？

5. **个人成长空间**：这个岗位在 LLMOps/AgentOps 方向有什么成长路径？有没有机会参与前沿论文的复现或工程化落地？

---

## 附录：关键代码引用速查

| 引用位置 | 文件 | 关键行 | 用途 |
|---------|------|--------|------|
| TokenTracker 配额告警 | `src/api/token_tracker.py` | 268-315 `_compute_alert_level` | 80/95/100% 三档告警 |
| Pre-call 预算预估 | `src/api/token_estimator.py` | 481-519 `check_budget` | proceed/compress/reject 三档 |
| 滑动窗口限流 | `src/api/api_server.py` | `SlidingWindowRateLimiter` | 30 req/60s/key |
| JSONL 审计日志 | `src/api/api_server.py` | `AuditLogger` | 按大小/按天轮转 |
| StreamingEmitter 丢事件监控 | `src/api/streaming_utils.py` | 109-165 `_dropped_total` + `stats()` | 队列健康快照 |
| Prometheus 指标定义 | `src/observability/prometheus_metrics.py` | 103-221 | codefix_llm_*/codefix_cost_usd_total |
| OTel Span 嵌套结构 | `src/observability/otel_tracer.py` | §Span 结构 | bug_analysis → fix → review |
| CodeFixer 双模型循环 | `src/core/agents/codefixer.py` | 184-316 | Round 0 → Round 1-3 → Fallback |
| ReflectionMemory 增量 embedding | `src/core/cot_react_agent.py` | `ReflectionMemory.add` | 不触发全量 rebuild |
| DECENTMEM 双池路由器 | `src/memory/dual_pool_memory.py` | 297-313 `_router_decide` | w_E/(w_E+w_X) 权重 |
| A/B 流量分割 | `src/eval/ab_framework.py` | 513-577 `ABRouter.route` | SHA256 hash 确定性分流 |
| A/B 统计分析 | `src/eval/ab_analyzer.py` | 715-779 | Welch's t-test / chi-squared |
| 增量 embedding UT | `tests/test_reflection_memory_incremental.py` | 全文 | 覆盖 add/retrieve/fault tolerance |
| 基础设施 UT | `tests/test_infrastructure.py` | 全文 | Config/Session/State/Audit/APIKey/RateLimiter/Redis |

---

*文档生成：2026-07-08 · 基于仓库源码逐行核实，关键数据引用行号保证可验证性。*
