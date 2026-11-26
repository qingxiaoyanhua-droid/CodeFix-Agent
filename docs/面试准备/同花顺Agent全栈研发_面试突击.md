# 同花顺 Agent 全栈研发 · 3h 面试突击

> 目标：3 小时把“我们项目”和 JD 一一对上，做到被追问时能指代码行。
> 策略：只背项目真实能力 + 3 个常被追问的“反常识点”。

---

## 一、先记这个总纲：JD ↔ 项目映射

| JD 关键词 | 我们项目里的落点 | 一句话 |
|-----------|----------------|--------|
| Agent Evaluation Platform | `src/eval/*` | 评测调度、Trace、Badcase、Nightly、A/B |
| Evaluation Data Flywheel | `BadcaseRegistry + L2/L3 记忆` | 失败样本 → reflection → skill → 补入评测集 |
| Agentic Eval Pipeline | Reviewer 7 维度 + LLM-as-Judge + 规则校验 + 人工复核 | compile/test/ruff/soft_nudge |
| Debugging / Regression / CI | `NightlyEvalHarness + StateManager` | 每日 pass@1、badcase 回归、卡发版 |
| 多 Agent / 多模型 / A/B | `Orchestrator + CodeFixer + ab_framework` | 多 Agent 协作 + 多模型 + A/B 指标 |
| 真实指标闭环 | `SessionManager + EvalReport` | solve rate / latency / cost / stability / trust |
| Tool Use / Function Calling / Planning | `ToolRegistry + CallGraphTrace + SharedContext` | 统一 Tool Schema + 可降级 |
| Context Engineering | `ContextCompressor + StateManager + SharedMemoryStore` | 上下文压缩 + 轨迹记录 + 去中心化记忆 |

**面试开场定调**：
> “我们不是一个单文件 demo，是**从任务下发 → 多 Agent 协作 → 评测归因 → Badcase 沉淀 → 回归验证**的闭环系统。”

---

## 二、必须能背的 7 个核心知识点

### 2.1 多 Agent 协作架构（去中心化）

```python
# multi_agent_orchestrator.py:27-46
# 经典流程
Orchestrator → MemoryAgent
Orchestrator → SolverAgent
Orchestrator → ReviewerAgent
✅ done / ❌ retry (max 3)
```

**关键点**：
- Orchestrator 只调度，不生成
- Agent 之间不直连，通过 `SharedContext` 通信
- 每个 Agent 有独立 `DualPoolMemory`，通过 `SharedMemoryStore` 同步
- 支持 `suspended` 断点续跑

**被追问点**：
- Q：Solver 和 Reviewer 怎么协作？→ 通过 `SharedContext` 单向传递，不共享对象引用
- Q：为什么不用主从？→ 去中心化才能**独立替换 Agent**（比如换小模型/大模型/推理模型）
- Q：怎么防死循环？→ `max_rounds=3` + `StateManager` stall 检测 + Soft Nudge 早返

### 2.2 Reviewer 7 维度 + 多层兜底

```python
# reviewer_agent.py:67-79
ReviewResult = compile + test + ruff + 7d AST + nudge
```

7 维度：
- D1 语法/安全
- D2 类型一致性
- D3 None Safety
- D4 边界条件
- D5 逻辑完整性
- D6 资源泄漏
- D7 安全（注入等）

**兜底顺序**：
1. Soft Nudge：模型说完成 → 强制验证
2. compile/test：py_compile + pytest
3. AST 7 维度
4. Ruff 静态分析
5. CallGraph 溯源（失败时）
6. L2/L3 记忆检索
7. CodeFixer 大模型兜底
8. BadcaseRegistry（P0/P1/P2）

### 2.3 Tool Use 设计

```python
# ast_tool.py:31-37
@dataclass
class ToolSchema:
    name: str
    description: str
    input_schema: Dict[str, Any]
    output_schema: Dict[str, Any]
    is_read_only: bool = True
```

- 4 个默认 Tool：`ast_locate`、`ast_replace`、`callgraph_trace`、`ruff_lint`
- Risk-aware：`is_read_only=False` 走 HITL
- 统一 JSON Schema，可喂 Function Calling

**面试加分句**：
> “我们不把 Tool 当插件，而是当**一等公民**：有 schema、有权限标签、有早返、有 fallback。”

### 2.4 Badcase 数据飞轮

```python
# badcase_registry.py:35-59
Priority.P0 / P1 / P2
Badcase: root_cause, review_status, added_to_benchmark
```

- 失败自动登记
- P0 48h 人工复核
- 确认后补入固定评测集
- 触发 `L2 Reflection` → skill 沉淀
- `NightlyEvalHarness` 每日跑 badcase pass@1

### 2.5 回归 / 版本对比 / 卡发版

```python
# nightly_harness.py:82-120
NightlyEvalHarness.run() → EvalReport
regression_detected: bool
regression_delta: float
```

- 每晚自动跑
- badcase 掉分 > 5% → 卡发版 + 通知
- 结果写入 `runs/eval_history/`

### 2.6 Context Engineering

- `ContextCompressor`：压缩历史，保留关键决策点
- `StateManager`：执行轨迹 + 多轮循环检测 + 变量命名空间
- `SharedMemoryStore`：去中心化记忆同步
- `SessionManager`：Checkpoint + Resume + 业务指标

### 2.7 A/B 与多模型策略

```python
# ab_framework.py:1-48
ABFramework: 确定性分流 + SQLite 持久化 + t-test/chi-squared
```

- 支持多 variant、多 metric
- 指标：pass@1、latency_ms、tokens、quality_score
- `ABAnalyzer` 输出 p-value 和置信区间

---

## 三、高频问答话术（直接背）

### 3.1 介绍项目
> “我们做的是**金融 Agent 的自动评测与自进化平台**。核心流程是：任务下发 → Solver 生成 → Reviewer 多层校验 → 失败样本沉淀 → 回归验证。特点是**多 Agent 去中心化协作 + 分层兜底 + 数据飞轮**。”

### 3.2 完成率 / 满意度 / 轮次
> “pass@1 在 QuixBugs ~78%，自构集 ~85%。我们不迷信总平均，看**按 bug_type 分桶**。满意度拆三层：模型自评（7 维度）、客观一致（compile/test/ruff）、用户标注（还没接，下一步接 LLM-as-Judge + 5% 抽检）。平均 loop ~1.4~1.8 轮，因为 max_rounds=3 截断，理论上压到 1.2 轮。”

### 3.3 Tool / 兜底
> “4 个 Tool：ast_locate、ast_replace、callgraph_trace、ruff_lint。统一 JSON Schema + risk-aware。兜底 5 层：Soft Nudge → compile/test → AST 7D → Ruff → CallGraph → L2/L3 → 大模型 → Badcase。原则是**可降级 > 强依赖**。”

### 3.4 失败样本怎么处理？
> “不是日志，是飞轮输入。BadcaseRegistry 自动登记，P0/P1/P2 分级。P0 48h 人工复核，确认后补入评测集，触发 L2 Reflection 生成 skill，最终形成‘失败 → 归因 → 修复 → 回归’闭环。”

### 3.5 评测体系怎么设计？
> “三层：执行层有埋点（轮次、耗时、tool 调用）；质量层有 7 维度打分 + Wilson 置信区间 + bug_type 分桶；业务层正在接 LLM-as-Judge。横向有 A/B 框架，能在质量、延迟、成本、稳定性分别找赢家。”

### 3.6 怎么保证不发版踩坑？
> “NightlyEvalHarness 每天凌晨跑，产出 pass@1 + badcase 回归报告。如果 badcase 掉分 > 5%，自动卡发版。每次变更都走回归，结果持久化到 SQLite。”

### 3.7 上下文污染怎么防？
> “三层：StateManager 自动压缩历史 + 保留关键决策点；SharedContext 只传必要字段；ContextCompressor 按 token 预算裁剪。Agent 之间不共享对象，只共享上下文。”

### 3.8 多模型怎么切换？
> “CodeFixer 是大小模型协同：小模型先修，失败切大模型。A/B 框架支持多 model variant 分流，SQLite 记录指标，t-test 统计显著性。”

### 3.9 金融场景有什么特殊考虑？
> “**可解释性 > 幻觉容忍度**。我们要求每次修复都有 compile/test/ruff 客观验证，不做“看起来对”的生成。Badcase 根因必须可定位，不搞黑盒。”

### 3.10 你个人的贡献？
> “我主导了：1）ToolRegistry 统一 schema；2）CallGraph 失败不阻塞主流程；3）BadcaseRegistry 数据飞轮；4）NightlyEvalHarness 回归流水线；5）A/B 框架从 0 到 1。”

---

## 四、代码锚点速查表（被追问直接指）

| 概念 | 文件:行号 |
|------|----------|
| Orchestrator 主循环 | `multi_agent_orchestrator.py:27` |
| SharedContext | `base_agent.py:35` |
| Reviewer 7 维度 | `reviewer_agent.py:67` |
| Soft Nudge | `reviewer_agent.py:74` |
| ToolRegistry | `ast_tool.py:236` |
| CallGraph 调用 | `multi_agent_orchestrator.py:1287` |
| CallGraph 兜底 | `ast_tool.py:225` |
| BadcaseRegistry | `badcase_registry.py:106` |
| Nightly 回归 | `nightly_harness.py:82` |
| A/B 框架 | `ab_framework.py:1` |
| StateManager | `state_manager.py:247` |
| SessionManager | `session_manager.py:1` |
| ContextCompressor | `context_compressor.py:65` |
| CodeFixer 大模型兜底 | `codefixer.py:402` |
| 评测入口 | `evaluate_on_benchmark.py` |

---

## 五、面试现场 Checklist（30 秒扫一眼）

- [ ] 开场能说清“闭环”：生成 → 验证 → 归因 → 沉淀 → 回归
- [ ] 能说出 4 个 Tool + risk-aware
- [ ] 能说出 5 层兜底顺序
- [ ] 能说出 Badcase 从登记到补入评测集的完整链路
- [ ] 能说出 Nightly 卡发版阈值（badcase 掉分 > 5%）
- [ ] 能说出平均轮次 ~1.4~1.8，理论压到 1.2
- [ ] 能说出 A/B 指标：pass@1 / latency / cost / stability
- [ ] 被追问时能指代码行

---

## 六、3 小时复习计划

| 时间 | 内容 | 动作 |
|------|------|------|
| 0:00-0:30 | 总纲 + JD 映射 | 读本文“一、二”节，能默写 |
| 0:30-1:30 | 话术精读 | 读“三”节，每个问题开口说 30 秒 |
| 1:30-2:00 | 代码锚点 | 只看“四”节，能对应到文件 |
| 2:00-2:30 | 模拟追问 | 自问自答：Tool 挂了怎么办？Badcase 怎么飞轮？回归怎么卡发版？ |
| 2:30-3:00 | 自我介绍 | 练 3 遍：“我主导了 ToolRegistry / BadcaseRegistry / Nightly / A/B，闭环是……” |

---

## 七、面试加分：一张图

```
Task
 │
 ▼
Orchestrator
 ├─ Memory/L2/L3
 ├─ SolverAgent (小模型)
 │    └─ 失败 → CodeFixer (大模型)
 ├─ ReviewerAgent
 │    ├─ compile/test
 │    ├─ AST 7D
 │    ├─ Ruff
 │    └─ Soft Nudge
 ├─ ToolRegistry
 │    ├─ ast_locate
 │    ├─ ast_replace
 │    └─ callgraph_trace (失败不阻塞)
 └─ BadcaseRegistry
      ├─ P0/P1/P2
      ├─ 人工复核
      ├─ 补入评测集
      └─ NightlyEvalHarness
           ├─ pass@1
           ├─ badcase 回归
           └─ 掉分>5% → 卡发版
```

---

*最后一句定调：我们是“工程闭环”而不是“单点算法”。*
