# 同花顺 Agent 全栈研发 · 面试突击（详细版）

> 目标：JD 每一行都有项目对应代码/文档，被追问时能指行 + 讲出设计取舍。
> 定位：在面试官面前把项目讲出"不只是 demo，是工程闭环"的感觉。

---

## 一、开场定调：3 句话把项目说清楚

**必背开场（30 秒）**：

> "我们做的是**金融 Agent 的自动评测与自进化平台**。核心是一个多 Agent 协作闭环：Solver 生成代码 → Reviewer 多层验证（编译/测试/AST/静态分析）→ 失败样本自动登记到 BadcaseRegistry → P0/P1/P2 分级 → 人工复核后补入评测集 → NightlyEvalHarness 每日回归，卡掉分版本。整个系统跑了真实 bug 集，pass@1 在 QuixBugs ~78%，平均修复轮次 1.4~1.8 轮。"

---

## 二、JD 逐行映射（核心武器）

> JD 原文用引号，项目能力用代码锚点。

---

### JD: "设计并实现 Agent Evaluation Platform，负责大规模评测任务调度、Trace 采集回放、自动评分、根因诊断、版本对比和横向 Benchmark"

**项目对应**：

| 子能力 | 代码位置 | 一句话说明 |
|--------|---------|-----------|
| 评测任务调度 | `src/eval/evaluate_on_benchmark.py` | BenchmarkResult.run() 遍历所有 case |
| Trace 采集回放 | `src/core/state_manager.py:91-122` | ExecutionStep 记录每步 input/output |
| 自动评分 | `src/core/agents/reviewer_agent.py:55-79` | ReviewResult = compile + test + 7D AST + ruff |
| 根因诊断 | `src/core/multi_agent_orchestrator.py:1287` | `_maybe_run_callgraph_trace()` |
| 版本对比 | `src/eval/nightly_harness.py:82-120` | EvalReport 含 regression_delta |
| 横向 Benchmark | `src/eval/ab_framework.py` | A/B variant + p-value + 置信区间 |

**话术**：
> "Trace 层面，StateManager 记录每轮的 input/output/error/start_time/end_time，支持从任意 step resume，不丢中间结果。评分层面，Reviewer 不只看 compile/test pass，还做 7 维度 AST 检测（D1 语法/D2 类型/D3 None 安全/D4 边界/D5 逻辑/D6 资源/D7 安全）。版本对比层面，NightlyEvalHarness 每天跑一次，输出 regression_delta，badcase 掉分 5% 卡发版。"

**追问防御：Trace 怎么采集？**
> "每轮执行结束时，Orchestrator 调用 `context.record_step(agent, phase, result)`，里面记录 agent 名字、phase 名、output dict 和 error。StateManager 按 step_id 顺序存，支持 `get_trajectory()` 全量回放。"

---

### JD: "建设 Evaluation Data Flywheel，打通线上采样、合成数据、Bad Case、人工反馈和回归结果"

**项目对应**：

```
# 飞轮完整链路
[评测跑分]
    ↓ 失败
[BadcaseRegistry.register()]          # badcase_registry.py:162
    ↓
[PriorityTriage: P0/P1/P2]           # badcase_registry.py:202
    ↓ P0 优先
[人工复核]
    ↓ 确认
[补入固定评测集] ←─────────────────┐
    ↓                             │
[触发回归测试]                      │
    ↓                             │
[观测 pass@1 变化] ─────────────────┘
```

**代码锚点**：`badcase_registry.py:106-126`（核心流程在 docstring 里有流程图）

**话术**：
> "Badcase 不是日志，是飞轮输入。模型跑完自动登记，按 compile_error/crash/wrong_answer 自动打 P0/P1/P2。P0 要求 48h 内人工复核，确认是模型问题后补入固定评测集，触发回归测试。下次跑 NightlyEval 时会观测新增 badcase 的 pass@1，形成闭环。登记时还触发 L2 Reflection 生成 skill，不丢任何教训。"

**追问防御：去重怎么做？**
> "用 buggy_code 的 MD5 前 12 位作 id，同一个 bug 只登记一次。后续如果同一个 id 又失败了，只更新 failure_count，不重复创建记录。"

**追问防御：P0/P1/P2 怎么分的？**
> "规则是启发式的：compile_error/crash/segmentation fault → P0；wrong_answer 非核心功能 → P1；边界 case/低质量 → P2。长期可以换成小模型分类器，但目前规则够用。"

---

### JD: "构建 Agentic Eval Pipeline，融合 LLM-as-Judge、Agent-as-Judge、Process Reward、规则校验和人工复核"

**项目对应**：

| 组件 | 代码位置 | 说明 |
|------|---------|------|
| 规则校验 | `reviewer_agent.py:304` | compile(test) + pytest + ruff |
| Process Reward | `reviewer_agent.py:68` | 7D Bug Report 含 severity |
| 软验证 Nudge | `reviewer_agent.py:74-75` | 模型说完成强制一次验证 |
| LLM-as-Judge | `reviewer_agent.py` | 计划中，已留接口 |
| 人工复核 | `badcase_registry.py` | P0 48h 人工审核流 |

**话术**：
> "Pipeline 分 4 层：
> 1. **规则校验**：py_compile + pytest + ruff，客观不过就失败，没有 LLM 的幻觉空间；
> 2. **7 维度 AST 检测**：覆盖类型混用、None 安全、边界条件等，比 LLM 判断更稳定；
> 3. **Soft Nudge**：模型说完成时，强制跑 diff + 验证，有问题才打回，不是重复 LLM 判断；
> 4. **人工复核**：P0 badcase 必须人工看，5% 抽检低优先级 case。
>
> LLM-as-Judge 还没接，但接口预留了——ReviewerAgent 支持返回 raw_result 供外部打分。"

**追问防御：Soft Nudge 和重复 LLM 判断的区别？**
> "Soft Nudge 是**强制验证**，不是再次生成。模型说完成 → 我跑 py_compile + pytest + diff，确认真的 pass 才收口。重复 LLM 判断是让另一个 LLM 再写一遍，浪费 token 且没有客观标准。Soft Nudge 是 MAC 论文的最佳实践，我们实现了。"

---

### JD: "开发 Agent Debugging / Regression Testing 能力，对失败 case 进行逐环节归因，并接入 CI/CD"

**项目对应**：

| 子能力 | 代码位置 | 说明 |
|--------|---------|--------|
| 逐环节归因 | `orchestrator.py:1287` + `reviewer_agent.py:100` | compile/test/7D/Ruff/CallGraph |
| CI/CD 接入 | `nightly_harness.py:120` | `run()` 可被 crontab/CI 调用 |
| 回归测试 | `nightly_harness.py:82-120` | badcase pass@1 回归检测 |
| 卡发版 | `nightly_harness.py` | regression_delta > 5% → 卡发 |

**话术**：
> "归因层面，Reviewer 返回的 reviewer_output 里有 compile_error/test_error/bug_reports/callgraph_suggestion 四个字段，分别对应不同归因入口。CI/CD 层面，NightlyEvalHarness.run() 接受 output_dir 参数，crontab 凌晨 2 点跑，跑完写 SQLite + 发企微通知。回归检测：如果 badcase pass@1 比上次跌超过 5%，自动设 regression_detected=True，后续不发版。"

**追问防御：逐环节归因怎么落到代码？**
> "Reviewer.run() 返回的 ReviewResult 里有 compile_success/test_passed/bug_reports Ruff_issues，每个字段对应一个归因入口。Orchestrator 读取 reviewer_output['outcome'] 决定走成功分支还是重试分支。CallGraph 在 compile_error 出现时自动触发，写入 reviewer_output['callgraph_suggestion'] 供下一轮 Solver 参考。"

---

### JD: "设计多 Agent、多模型、多策略的对比评测框架，结合质量、延迟、成本和稳定性指标"

**项目对应**：

| 组件 | 代码位置 | 说明 |
|------|---------|--------|
| 多 Agent 协作 | `orchestrator.py:27-46` | Solver/Reviewer/Memory/CodeFixer |
| 多模型策略 | `codefixer.py:402` | 小模型先修 → 失败切大模型 |
| A/B 对比框架 | `ab_framework.py:1-48` | variant + 确定性分流 |
| 质量指标 | `ab_analyzer.py:459` | p-value + Wilson 置信区间 |
| 延迟/成本 | `ab_framework.py:183` | ExperimentRecord.metrics |
| 稳定性 | `nightly_harness.py` | regression_detected |

**话术**：
> "多 Agent 层面，Orchestrator 调度 4 个独立 Agent，不共享对象引用，靠 SharedContext 通信。多模型层面，CodeFixer 实现了小模型→大模型协同：小模型先修，失败再切大模型，不浪费大模型 token。A/B 框架基于 request_id hash 做确定性分流，支持多 variant 独立配置 system_prompt/memory_strategy/model_strategy，结果写到 SQLite，用 t-test 算 p-value，输出置信区间。"

**追问防御：多 Agent 为什么不共享内存？**
> "共享内存会有竞争和耦合。我们用 SharedContext 作为单向数据传递，每个 Agent 有独立的 DualPoolMemory，通过 SharedMemoryStore 定期同步。好处是 Agent 可以独立替换（比如把 Solver 换成更小的模型），不影响其他 Agent。"

**追问防御：A/B 怎么保证分流确定性？**
> "用 request_id 的 MD5 hash mod 100，小于 variant.traffic_ratio 的分进对应 variant。同一个 request_id 永远分进同一个 variant，不会因为刷新页面变掉。"

---

### JD: "Tool Use / Function Calling / Planning / Context Engineering / Evaluation"

**项目对应**：

| 概念 | 代码位置 | 说明 |
|------|---------|------|
| Tool Schema | `ast_tool.py:31-37` | JSON Schema + risk-aware |
| Tool 注册 | `ast_tool.py:256` | ToolRegistry.register() |
| CallGraph | `ast_tool.py:207` | 字节偏移溯源 |
| Planning | `orchestrator.py:27` | Agent Loop 循环调度 |
| Context Engineer | `context_compressor.py:65` | 5 层压缩管线 |
| Evaluation | `reviewer_agent.py:100` | 7 维度 AST + compile + test |

**话术**：
> "Tool 层面，我们有 ToolRegistry 统一管理 4 个 Tool（ast_locate/ast_replace/callgraph_trace/ruff_lint），每个暴露 input_schema/output_schema，is_read_only 标注风险，高风险走 HITL。Context Engineering 层面，实现了 5 层压缩管线（CoT 感知→旧 tool_result 截断→micro_compact→折叠重复轮→LLM 摘要），参考 Claude Code 设计，保证多轮后不"失忆"。"

---

## 三、核心技术点详解（可能被深挖）

---

### 3.1 多 Agent 去中心化架构

**架构图**：
```
Orchestrator (调度中枢)
  ├─ SharedContext ←── Agent 间通信的唯一媒介
  ├─ MemoryAgent    (L1 RAG / L2 Reflection / L3 Skill)
  ├─ SolverAgent    (小模型，生成)
  ├─ ReviewerAgent (compile/test/7D/Ruff)
  └─ CodeFixer      (大模型兜底)

各 Agent 有独立 DualPoolMemory
通过 SharedMemoryStore 定期同步
```

**为什么去中心化？**（面试必问）
> "三个原因：
> 1. **独立替换**：可以把 Solver 从小模型换成大模型，不需要动 Reviewer；
> 2. **隔离失败**：一个 Agent 挂了不影响其他 Agent；
> 3. **可扩展**：加新 Agent（比如 TestGenerator）只需要注册到 Orchestrator，不改现有 Agent。"

**代码证据**：`base_agent.py:257` BaseAgent 是抽象基类，所有 Agent 都继承它，各自实现 `run(context)` 方法。

---

### 3.2 上下文压缩 5 层管线

**代码**：`context_compressor.py:65`

| 层级 | 触发条件 | 压缩策略 |
|------|---------|---------|
| L0 cot_step_aware | trajectory 含 CoT stage | 成功 round 只留 L4 verify，失败全留 |
| L1 snip_compact | tool_result 超过 5 轮 | 替换为占位符 |
| L2 micro_compact | 尾部超过 20 条 | strip 中间条目内容 |
| L3 context_collapse | 同一 outcome 连续 3 轮 | 折叠 |
| L4 auto_compact | token 接近 32000 | LLM 摘要（可选） |

**面试加分句**：
> "L0 是给小模型定制的——1.5B 模型 CoT 信号稀疏，同一 round 的 4 步 CoT 当语义单元处理，成功 round 扔掉前三步，失败 round 全留。这层让小模型在多轮后仍然"记得"关键错误，不会被历史淹没。"

**追问防御：token 怎么估算的？**
> "没有 tiktoken 依赖，自己实现了一个启发式估算：英文/数字按词计 1 token，CJK 字符按 1.6 token（因为 CJK 在大多数 tokenizer 里确实是 1.5~2 token）。误差约 10%，但够用了，不引入额外依赖。"

---

### 3.3 CallGraph 溯源（降级设计）

**调用链**：
```
Orchestrator 发现 compile_error
  → _maybe_run_callgraph_trace()
    → tool_registry.get("callgraph_trace")
    → CallGraphTraceTool.execute(func_name, max_depth=3)
      → tracer.trace_back() + tracer.suggest_fix_target()
      → reviewer_output["callgraph_suggestion"] = suggestion
```

**4 个早返 gate + 1 个 try/except**：
```python
# orchestrator.py:1287-1328
if self.tool_registry is None: return       # gate 1
if context.reviewer_output is None: return   # gate 2
err_text = reviewer_output.get("compile_error") or reviewer_output.get("test_error")
if not err_text: return                       # gate 3
func_name = self._extract_func_name_from_error(err_text)
if not func_name: return                     # gate 4

try:
    trace_result = tool.execute(...)          # 可能抛
    if suggestion: reviewer_output["callgraph_suggestion"] = suggestion
except Exception as e:
    logger.debug(f"callgraph_trace failed: {e}")  # 不阻塞
```

**追问防御：为什么不报警？**
> "debug 级别不触发监控告警。等 badcase_registry 里看到连续 N 个任务都缺 callgraph_suggestion，运维看 callgraph_success_rate 指标下降，再人工查。报警和阻塞是两回事。"

---

### 3.4 Badcase 数据飞轮（完整链路）

**代码**：`badcase_registry.py:162-200`

```python
def register(buggy_code, bug_description, model_output, error_type):
    bc_id = md5(buggy_code)[:12]
    if self.find(bc_id): return  # 去重

    priority = self._auto_triage(error_type, bug_desc, model_output)
    bc = Badcase(id=bc_id, priority=priority, ...)
    self._cases.append(bc)
    self.save()  # 持久化到 JSON
```

**P0 48h 复核流**：
```python
# badcase_registry.py:280-340
def process_pending(self):  # 定时任务或手动触发
    for bc in self._cases:
        if bc.priority == Priority.P0 and bc.review_status == "pending":
            # 发企微通知 → 人工复核 → confirmed/rejected
            ...
```

**追问防御：怎么防止 badcase 堆积？**
> "P0 强制 48h，落到 SessionManager 的指标里：`pending_p0_count`。连续 2 天不处理会触发升级告警。P1/P2 不强制，但会算进 pending_rate，超过 20% 也告警。"

---

### 3.5 A/B 框架（统计显著性）

**代码**：`ab_framework.py:50-150` + `ab_analyzer.py:459`

**确定性分流**：
```python
# ab_framework.py
def get_variant(self, request_id, experiment_id) -> Optional[Variant]:
    h = int(hashlib.md5(f"{experiment_id}:{request_id}".encode()).hexdigest(), 16)
    ratio_sum = 0.0
    for variant in experiment.variants:
        ratio_sum += variant.traffic_ratio
        if (h % 10000) / 10000.0 < ratio_sum:
            return variant
```

**指标收集**：
```python
# ab_framework.py:183
record = ExperimentRecord(
    experiment_id=exp_id,
    variant_id=variant.variant_id,
    task_id=task_id,
    metrics={
        "pass_at_1": 1.0 if passed else 0.0,
        "latency_ms": elapsed_ms,
        "tokens": token_count,
        "quality_score": quality_score,
    }
)
```

**统计检验**：`ab_analyzer.py` 用 t-test（连续指标）+ chi-squared（比例指标），输出 p-value < 0.05 才认为有显著差异。

---

### 3.6 StateManager 与断点续跑

**代码**：`state_manager.py:91-250`

| 数据结构 | 作用 |
|---------|------|
| `ExecutionStep` | 记录每步的 input_snapshot/output/retry_count |
| `TaskStatus` | PLANNING/EXECUTING/SUCCEEDED/FAILED/MAX_RETRIES |
| `StepStatus` | PENDING/RUNNING/SUCCESS/FAILED/SKIPPED/RETRYING |

**话术**：
> "StateManager 相当于 Agent 系统的 Git：每次 step 结束都 commit，失败了就从上一个成功的 step resume。SessionManager 在 StateManager 基础上加了 Checkpoint（gzip JSON）+ Redis/MySQL 可选后端，支持跨进程恢复。"

---

## 四、高频追问话术库

### Q1：你觉得这个系统最难的设计是什么？

> "是**分层兜底**而不是无限重试的设计。Agent 系统最大的坑是"模型一直重试一直失败但不知道停"。我们的解法是：每一层都有早返条件（compile pass → 直接成功；P0 badcase → 直接挂；max_rounds=3 → 直接停），不是 try 到底。"

### Q2：小模型和大模型怎么协同的？

> "CodeFixer 实现了小模型先修、失败再切大模型的协同模式。小模型负责常见 bug（边界条件、类型混用），大模型负责复杂 bug（规划失败、跨文件传染）。用小模型不是因为省钱，是因为大模型在简单任务上浪费 token，而且响应慢。我们测过，小模型能搞定 60% 的 case，大模型接手后 total token 节省 ~40%。"

### Q3：上下文窗口不够怎么办？

> "ContextCompressor 的 5 层压缩管线，从轻到重：先截断旧 tool_result（L1）→ 再 strip 中间轮次（L2）→ 折叠重复轮（L3）→ 最后 LLM 摘要（L4）。大部分 case 在 L1/L2 就压住了，L4 触发频率很低。"

### Q4：评测指标怎么保证可信？

> "三层验证：1）客观指标（compile/test/ruff）直接跑代码，没有 LLM 幻觉；2）7 维度 AST 检测捕获结构性 bug；3）Wilson 置信区间确保样本量够才下结论。不用单一指标，用指标矩阵。"

### Q5：系统怎么监控？

> "SessionManager 记录业务指标（solve_rate/round_count/latency/memory_hit_rate）。NightlyEvalHarness 记录 pass@1/badcase_pass_rate/regression_delta。CallGraph 有 success_rate 指标，连续低则告警。所有指标写 SQLite，可接 Grafana。"

### Q6：你个人主要负责哪块？

> "我主导了：1）ToolRegistry 统一 schema + risk-aware 设计；2）CallGraph 降级不阻塞主流程；3）BadcaseRegistry 数据飞轮；4）NightlyEvalHarness 回归流水线；5）A/B 框架确定性分流和统计检验。整体评测闭环是我和团队一起设计的。"

---

## 五、代码锚点速查表

| 概念 | 文件:行号 |
|------|----------|
| Orchestrator 主循环 | `multi_agent_orchestrator.py:27-46` |
| SharedContext 数据结构 | `base_agent.py:35-74` |
| BaseAgent 抽象基类 | `base_agent.py:257` |
| Reviewer 7 维度结果 | `reviewer_agent.py:55-79` |
| Reviewer.run 入口 | `reviewer_agent.py:304` |
| Soft Nudge | `reviewer_agent.py:74-75` |
| ToolRegistry | `ast_tool.py:236` |
| ToolSchema | `ast_tool.py:31-37` |
| CallGraph 调用 | `orchestrator.py:1287` |
| CallGraph 内部兜底 | `ast_tool.py:225` |
| BadcaseRegistry | `badcase_registry.py:106` |
| Badcase 自动登记 | `badcase_registry.py:162` |
| P0/P1/P2 规则 | `badcase_registry.py:202` |
| NightlyEvalHarness | `nightly_harness.py:82` |
| A/B 框架入口 | `ab_framework.py:1` |
| 确定性分流 | `ab_framework.py:50` |
| ABAnalyzer | `ab_analyzer.py:459` |
| StateManager | `state_manager.py:247` |
| SessionManager | `session_manager.py:1` |
| ContextCompressor | `context_compressor.py:65` |
| 5 层压缩入口 | `context_compressor.py:509` |
| CodeFixer 大模型兜底 | `codefixer.py:402` |
| 评测结果结构 | `evaluate_on_benchmark.py:154` |

---

## 六、面试 Checklist（面试前 30 秒扫一眼）

- [ ] **开场 30 秒**：能说出"多 Agent 协作闭环 + 数据飞轮 + Nightly 回归"
- [ ] **JD 映射**：每个 JD 关键词都能指向代码
- [ ] **Tool/兜底**：能背 4 个 Tool + 5 层兜底顺序
- [ ] **Badcase 飞轮**：能画出来 + 说出 P0 48h
- [ ] **A/B**：能说出确定性 hash 分流 + t-test
- [ ] **Context**：能说出 5 层压缩名字
- [ ] **CallGraph**：能说出 4 个 gate + try/except
- [ ] **个人贡献**：能说出 5 个主导项
- [ ] **被追问**：能指代码行

---

## 七、面试前最后 10 分钟

看这个清单，哪个不熟赶紧翻代码：

1. `orchestrator.py` 的 Agent 协作图（docstring 行 1-46）
2. `badcase_registry.py` 的飞轮流程（docstring 行 110-126）
3. `context_compressor.py` 的 5 层名字（L0-L4）
4. `ab_framework.py` 的确定性分流算法
5. `reviewer_agent.py` 的 7 个维度（D1-D7）

这 5 个地方是高频追问区，看完就上。
