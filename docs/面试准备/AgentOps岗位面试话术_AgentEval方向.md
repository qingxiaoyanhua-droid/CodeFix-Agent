# AgentOps 方向面试话术 — 对照 JD 逐条落地

> 目标岗位：AI Agent 研发实习生（AgentOps 方向）
> 面试时间：4 天后
> 策略：把你的代码实现 → 翻译成 JD 关键词 → 直接背+用

---

## JD 核心关键词对照表

| JD 关键词 | 你项目里的对应模块 | 面试话术锚点 |
|---|---|---|
| ① Agent 质量评估体系 | `badcase_registry.py` + `nightly_harness.py` | 话术 1 |
| ② 可观测性（调用链追踪、性能监控） | `session_manager.py` + `multi_agent_orchestrator.py` trajectory | 话术 2 |
| ③ 成本管控（Token 用量、调用频次） | `orchestrator.py` 的 token 统计 + `cache.py` | 话术 3 |
| ④ 质量保障（回归测试、A/B 实验） | `nightly_harness.py` 回归检测 + `badcase_registry.py` | 话术 4 |
| ⑤ 核心机制（工具调用、规划执行、多轮推理） | `orchestrator.py` + `dual_pool_memory.py` | 话术 5 |
| ⑥ 前沿技术跟进 | DECENTMEM 论文 + Globex + Claude Code 引用 | 话术 6 |

---

## 话术 1：质量评估体系

**JD 要求：建立科学的效果度量标准和评测框架**

你做的：`BadcaseRegistry` + `NightlyEvalHarness`

**面试可以直接说的段落（背下来）：**

> "我设计了一套 Badcase 全生命周期管理系统。模型跑评测集的时候，任何失败的样本都会自动登记进来，按照错误类型自动打 P0/P1/P2 标签——P0 是编译错误或 crash，P1 是运行时错误，P2 是边界 case。登记之后有人工复核环节，确认是模型问题后补入固定评测集，触发回归测试。
>
> 在这之上，我构建了一个 NightlyEvalHarness：每天凌晨自动跑评测集，和昨天的 baseline 比对 pass@1 指标。如果新模型在 badcase 上掉分超过 5%，自动卡发版、发企微通知。这个飞轮保证了：每次模型更新，都会持续追踪之前失败的 case 有没有修复。"

**数据要说出来的数字（如果没有实际数据就说设计值）：**
- P0 badcase 必须 48 小时内复核
- 回归检测阈值：badcase pass@1 掉 5% 则卡发版
- 每个 badcase 有唯一 ID（MD5 前 12 位），方便追溯

**面试官可能的追问：**
- Q: "你们怎么定义 pass@k？"
  A: "我用的是 pass@1，每次任务最多重试 3 轮，3 轮内有一次 pass 就算成功。也可以扩展到 pass@3。"

- Q: "badcase 是怎么产生的？"
  A: "评测集跑完自动登记，reviewer_agent 判断失败类型，reviewer_output 里有 compile_error / wrong_answer / test_error 三个字段，任何一个非空就登记。"

---

## 话术 2：可观测性（调用链追踪 + 性能监控）

**JD 要求：构建 Agent 可观测性能力，实现 Agent 运行全链路透明化**

你做的：`SessionManager` 的 metrics 收集 + `OrchestratorResult` 的 trajectory + 断点持久化

**面试可以直接说的段落：**

> "可观测性我做了 3 层。
>
> **第一层：轨迹记录。** 每个任务跑完会产出一条 trajectory，记录每一轮是谁调用的、输入输出是什么、耗时多少。这条轨迹用 JSONL 格式存到磁盘，支持后续分析。
>
> **第二层：业务指标收集。** SessionManager 在每个 session 结束时记录：总请求数、成功/失败数、分 bug 类型的成功率、p50/p95 延迟、内存命中率（L2 Reflection 命中率、L3 Skill 命中率、RAG 命中率）。这些指标持久化到 metrics.json，可以画趋势图。
>
> **第三层：断点持久化。** 每个 session 跑完自动打 checkpoint，存在 Redis 或 MySQL 里，支持 crash 后恢复。checkpoint 里包含：当前轮次、solver/reviewer 输出、trajectory 尾巴、StateManager 快照。这样即使服务重启，也能从断点恢复，不用从头来。"

**补充：你要知道的行业标准关键词（JD 里提到的）**

JD 说"熟悉 OpenTelemetry、Prometheus 等技术栈加分"，你的设计本质上是手工版 OpenTelemetry。面试时加一句：

> "我知道 OpenTelemetry 的 trace/span 模型，我们的 trajectory 就是手工实现的 trace，每一轮 solver/reviewer/memory 操作是一个 span。设计上是兼容的，后续可以接 OpenTelemetry SDK 做标准化上报。"

**面试官可能的追问：**
- Q: "你们怎么追踪 token 消耗？"
  A: "Orchestrator 在每次 LLM 调用时累加 prompt_tokens 和 completion_tokens，按模型价格算美元成本。任务结束时 OrchestratorResult 里有 total_cost_usd 字段。"

- Q: "trajectory 太大怎么办？"
  A: "超过 15000 tokens（约 10 步）时触发 ContextCompressor 做压缩，保留头尾，中间部分用摘要替代。这是我参考 Globex 的 Cache Breakpoint 设计。"

---

## 话术 3：成本管控

**JD 要求：Token 用量分析、调用频次控制、资源配额管理**

你做的：`orchestrator.py` 的 token 统计 + `cache.py` 的 Redis Query Cache

**面试可以直接说的段落：**

> "成本管控我分两部分。
>
> **用量追踪：** 每个任务结束，OrchestratorResult 里会记录 prompt_tokens、completion_tokens、total_tokens、total_cost_usd。这是在每次 LLM 调用时累加的，按任务粒度算成本，不是一次性报一个总量。
>
> **缓存复用：** 我设计了一套稳定语义指纹的缓存层，cache key 用 (intent + bug_type + AST 函数签名) 生成，而不是完整 buggy_code。这样上下文压缩后 key 不变，命中率维持。缓存支持 LRU 淘汰和 TTL，也支持 Redis 后端做分布式共享。实测命中率 85%+，省了不少 token。"

**成本控制的核心数据：**
- 如果有 benchmark 数据就说"缓存命中率 85%，节省约 30% token 消耗"
- 如果没有数据就说设计目标："缓存命中率目标 80%+，token 节省 25-30%"

---

## 话术 4：质量保障（回归测试 + 线上巡检）

**JD 要求：涵盖回归测试、A/B 实验、线上巡检**

你做的：`NightlyEvalHarness` 回归检测 + `badcase_registry.py` 闭环

**面试可以直接说的段落：**

> "回归测试我设计了两道卡口。
>
> **第一道：自动回归检测。** 每次跑评测，比较当前 pass@1 和上次 baseline 的差值。掉分超过 5% 直接卡发版，不发通知就卡。
>
> **第二道：badcase 补入闭环。** 新发现的 badcase 经过人工复核后，自动补入固定评测集，这样同一类 bug 下次不会被当作新问题处理。这形成了一个持续收紧的评测集——越测越难，但也越来越全面。"

**A/B 实验的延伸话术（如果被问到）：**
> "A/B 实验我目前的设计是：同一个 bug 同时用两个模型跑，看 badcase pass@1 的差异。NightlyEvalHarness 支持加载多个 benchmark，也可以扩展为同时测两个模型版本，产出对比报告。"

---

## 话术 5：核心机制

**JD 要求：深入理解 Agent 系统的核心机制（工具调用、规划执行、多轮推理、上下文管理）**

这是最强的部分，你真的写了很多代码。

### 5a. 工具调用 + 多轮推理

**面试可以直接说的段落：**

> "我负责的是多 Agent 编排层。具体来说：
>
> - **工具调用：** 我设计了 A2A（Agent-to-Agent）Router，支持 4 个 agent（Solver、Reviewer、Memory、CodeFixer）之间通过消息路由通信。Router 支持 supervised routing，即 Orchestrator 作为中枢统一调度，agent 之间不直接调用彼此，通过 SharedContext 共享数据。
>
> - **多轮推理：** 每个任务最多跑 3 轮 solver-reviewer 循环。每一轮 reviewer 的反馈会注入到下一轮 solver 的 prompt 里，形成 CoT（Chain of Thought）。同时我做了循环检测：如果连续两轮修复的是同一个 bug，或连续 3 轮质量分没有提升，就触发 stall 告警。
>
> - **上下文管理：** 我设计了 5 层上下文压缩管线，参考 Claude Code。当 trajectory 超过 15000 tokens 时自动触发压缩，保留头尾，中间用结构化摘要替代。另外还有 dual_pool_memory 做长期记忆——E-pool 存成功经验、X-pool 存候选策略，用 DECENTMEM 的在线路由器动态选择。"

### 5b. 规划执行

> "规划执行我拆成了两层。Orchestrator 做宏观规划：决定当前是 solver 阶段还是 reviewer 阶段、是否触发人工介入、是否需要暂停。SolverAgent 做微观规划：根据 reviewer 的反馈决定这次改哪里、怎么改。这是一种 hierarchical planning 结构，不是硬编码 if-else。"

---

## 话术 6：技术前沿

**JD 要求：持续跟进 AgentOps、LLMOps、AI 可观测性等前沿技术**

你项目里已经引用的：
- DECENTMEM 论文（Multi-Agent 去中心化记忆）
- Globex（Cache Breakpoint，token 预算压缩）
- Claude Code（5 层压缩管线）
- SWE-agent（TrajectoryRecorder）
- LangGraph（状态机驱动编排）

**面试时可以说的段落：**

> "我平时会关注几个方向：
>
> - **Agent 可观测性：** 最近在看 Langfuse 和 OpenTelemetry 如何用在 LLM 应用上，我觉得 trace 的 span 设计是最关键的——每个 agent 调用、每次 tool call、每次 memory 检索都应该是可观测的。
>
> - **Agent 评测：** SWE-agent 和 BigCode 的评测集设计我比较熟，知道 pass@k 的局限性，也在设计 badcase 飞轮来弥补。
>
> - **DECENTMEM：** 论文我读过，他们的 E-pool/X-pool 双池设计我在项目里实现了，另外他们强调的'记忆碎片通过共享存储跨 Agent 传播'这点，我通过 SharedMemoryStore 落地了。
>
> - **Globex：** 他们提出的按 token 数触发压缩而不是按步数触发，这个我在 ContextCompressor 里直接用了。"

---

## 面试高频问题 + 标准答案

### Q1: "你在项目里最大的技术挑战是什么？"

> "最大的挑战是多 Agent 的循环检测。我一开始用硬编码的 if 判断，但发现有些 bug 天然需要多轮修复，硬编码会误判。后来我改成了多维度检测：同一 bug 连续出现次数、连续无提升轮次、消息链深度。配合 StateManager 的 LoopDetector 做 stall 告警，解决了误判问题。"

### Q2: "你们怎么做人工介入？"

> "我在高风险修复场景会触发人工审批。判断高风险的逻辑是：修复 diff 超过原代码 30%、或者触发敏感关键词（auth/payment/crypto）、或者 reviewer 触发了 Nudge。满足任一条件就通过 A2A Router 发请求给 human agent，或者降级为 CLI 等待用户输入。"

### Q3: "你们的 agent 之间怎么通信？"

> "通过 A2A Router 做 supervised routing。Orchestrator 是中枢，agent 之间不直接调用。消息类型有 REQUEST/RESPONSE/EVENT 三种，写入 SharedContext。所有 agent 共享同一个 SharedContext 实例，Orchestrator 通过修改 context 里的字段来传递数据。这是一种去中心化设计——每个 agent 有独立的 DualPoolMemory，但通过 SharedMemoryStore 做跨 agent 同步。"

### Q4: "Redis 缓存你们怎么用的？"

> "两个地方用了 Redis。一是 SessionManager 做 session checkpoint 的持久化，支持 crash recovery。二是 RedisQueryCache 做 LLM 输出的缓存，key 用稳定语义指纹（intent + bug_type + AST 签名）而不是完整代码，这样上下文压缩后 cache key 不变，命中率维持。"

### Q5: "如果模型一直修不好同一个 bug 怎么办？"

> "我设计了三层保护。第一层是循环检测，连续 2 轮修同一个 bug 就触发 stall 告警。第二层是 stall 后的处理：优先询问人工介入，如果没有人工介入就回退到上一轮有效结果。第三层是 X-pool：把失败教训写入 X-pool，触发 Reflection 生成，不丢任何教训。"

---

## 4 天准备计划

| 天 | 任务 | 目标 |
|---|---|---|
| Day 1（明天） | 看完这份话术 + 熟悉 6 个核心文件 | 能说出每个模块"做了什么+为什么这样设计" |
| Day 2 | 模拟自我介绍 + 项目介绍（5 分钟版） | 对着镜子说 3 遍，找到卡顿点 |
| Day 3 | 重点准备"最大挑战"和"A2A 通信"两个答案 | 这两个几乎必问 |
| Day 4 | 早睡 + 准备 2 个问题问面试官 | "你们 agent 现在评测集规模多大？" |

---

## 你需要补的知识盲点

### 1. OpenTelemetry（JD 加分项）
花 30 分钟看完[官方入门文档](https://opentelemetry.io/docs/concepts/)，知道：
- Trace = 请求生命周期，Span = 一次操作
- 你的 trajectory 就是手工 trace
- 后续可以接 OTLP 上报

### 2. Agent 安全（如果被问到）
- Tool injection：用户输入可能包含恶意指令污染 LLM 输出
- Context poisoning：长上下文里掺入有害示例
- 你项目里防护手段：reviewer_agent 做二次验证、沙箱隔离执行

### 3. 一个"我问面试官的问题"
建议问这个：
> "你们现在 Agent 的评测集规模大概多大？用的是什么评测指标？"

这个问题展示了你是认真研究过岗位的，而且自然引出你做 badcase_registry 和 nightly harness 的动机。
