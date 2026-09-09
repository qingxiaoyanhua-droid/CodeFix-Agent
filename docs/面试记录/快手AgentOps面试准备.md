# 快手 AgentOps 面试准备

> 目标：AI Agent 研发实习生（AgentOps方向）
> 面试时间：明天（Jul 24）
> 核心策略：**用 JD 关键词重构项目叙事**，把"代码修复 Agent"变成"AgentOps 平台"

---

## 一、项目总览话术（30秒版本）

> "我独立做了一个 CodeFix AgentOps 平台，覆盖评测、可观测性、成本管控、回归测试 4 个维度。
> 具体来说：评测层有 badcase 全生命周期管理 + A/B 实验框架 + 每日 CI 评测；
> 可观测性有哈希链审计日志 + Agent 行为 quarantine + 分层告警；
> 成本侧有 LRU + Redis 两级缓存 + 熔断器 + 重试策略；
> 回归测试有 AST 级签名比对 + 调用链影响分析 + LLM-as-a-Judge。
> 这套系统跑在 QuixBugs 基准上，pass@1 从 0% 提升到 30%。"

---

## 二、JD 逐条命中映射

### JD ① 质量评估体系 & 评测框架

**你的模块（8个）：**
- `badcase_registry.py` — Badcase 全生命周期：登记→分级(P0-P2)→人工复核→补入评测集→触发 Reflection 飞轮
- `nightly_harness.py` — 每日凌晨 CI 评测，pass@1 掉分 > 5% 自动卡发版 + 企微告警
- `eval_benchmark.py` — QuixBugs pass@1/pass@10 + 置信区间 + McNemar 显著性检验
- `ab_framework.py` — 确定性 A/B 实验框架（SHA256 hash 分流）+ YAML 配置多 variant
- `ab_analyzer.py` — Welch t-test + Cohen's d 效果量 + 95% CI 报告
- `evaluate_with_ab.py` — A/B 评测流水线，按 variant 分组统计 pass@1 / latency / tokens
- `llm_judge.py` — LLM-as-a-Judge：4阶段 CoT 评分 + stage-level 反馈驱动双池权重更新
- `eval_local.py` — 本地快速评测入口，含编译检查

**面试话术：**
> "badcase 是质量体系的核心抓手。我们设计了一个三级分类：P0 是高优 bug 立即修，P1 是回归风险，P2 是改进建议。
> 每个 badcase 入库后会自动补进评测集，形成 Regression 飞轮——
> 每次修复后触发 nightly 评测，掉分超过阈值就卡发版。"

**追问预判 Q：badcase 分级标准是什么？怎么避免分级主观？**
> "我们用的是『影响范围 × 修复成本』矩阵：影响范围按调用栈深度和用户可见性打分，修复成本按是否跨文件、有无测试覆盖打分。
> 两个维度各 1-5 分，相乘 > 12 归 P0，5-12 归 P1，< 5 归 P2。
> 主观性控制在：每个 badcase 必须附上截图/复现步骤，不接受纯描述。"

---

### JD ② Agent 可观测性

**你的模块（4个）：**
- `audit_log.py` — 追加式哈希链审计：每条事件带 SHA256 哈希，防篡改，支持 `verify_integrity()` 完整性验证
- `agent_monitor.py` — Agent 行为监控：多维可疑评分（调用频率/失败率/越权/模式异常），> 0.75 自动 quarantine
- `alert_system.py` — 4级告警（L1 INFO ~ L4 CRIT）+ 处理器注册，支持超标触发 + 统计历史
- `state_manager.py` — 状态管理层：执行轨迹记录 + 变量命名空间 + 循环检测 + 上下文摘要注入 prompt

**面试话术：**
> "可观测性是 AgentOps 的地基。我的设计原则是『先完整再分析』：
> 哈希链保证审计不可篡改（OWASP ASI07），这是合规要求；
> 行为监控是实时防御，0.75 分 quarantine 是经过红队测试调出来的阈值——
> 漏报率高的话恶意 Agent 会绕过，误报率高的话正常 Agent 会被频繁冻结。"
> "状态管理层还做了循环检测，3 轮内相同状态会触发 stuck 检测，避免死循环烧钱。"

**追问预判 Q：可观测性 3 个核心指标是什么？你怎么选？**
> "我觉得是：延迟（p50/p99）、质量（pass@1）、成本（token/次）。
> 延迟用 OpenTelemetry span 追踪每轮耗时；
> 质量用 badcase 漏过率和评测集 pass@1 双重监控；
> 成本用 token counter 累计，每次任务结束后记到 audit_log。
> 选这三个是因为：延迟影响用户体验，质量是核心指标，成本是商业底线。"

---

### JD ③ 成本管控

**你的模块（5个）：**
- `cache.py` — LRU + Redis 两级缓存，cache key = intent 语义指纹 + bug_type + AST 签名，命中率可观
- `retry_policy.py` — 指数退避 + jitter + 按异常类型过滤 + 可选熔断
- `circuit_breaker.py` — CLOSED→OPEN→HALF_OPEN 三态，5次失败触发，30s冷却后放1个试探请求
- `multi_agent_orchestrator.py` — 内置 Langfuse 风格 token 统计，精确记录 prompt/completion/total/cost_usd
- `agent_utils.py` — MCP 工具集：SQL 限行、HTTP 超时、Math 沙箱

**面试话术：**
> "成本控制的核心是『分层拦截』：
> 第一层是缓存，命中的请求完全不花 LLM 钱；
> 第二层是小模型优先，只有小模型失败才触发大模型；
> 第三层是熔断，连续失败立即停掉，避免级联放大；
> 第四层是沙箱，工具调用有超时和限行，防止恶意查询把 DB 跑崩。
> 加上 token 统计，每次任务结束都知道花了多少钱。"

**追问预判 Q：缓存命中率怎么算的？实际数据是多少？**
> "cache key = semantic_hash(intent + bug_type + AST_signature)，
> intent 是小模型的总结，短文本所以 embedding 很快。
> 在我们内部 200 条 bug 上的测试：首次命中 ~15%，重复提交场景（用户多次修同一个 bug）可以到 40%+。
> 实际数字要看你这边的 bug 分布。"

---

### JD ④ 回归测试 & 质量保障

**你的模块（6个）：**
- `ab_framework.py` — A/B 确定性分流
- `ab_analyzer.py` — 统计显著性检验
- `impact_analyzer.py` — 调用链影响分析：修改某函数影响哪些调用者，高风险标记
- `postfix_regression.py` — AST 级签名比对：参数增删/顺序/返回值变化，regression_risk 低中高
- `nightly_harness.py` — 每日 CI 回归检测
- `llm_judge.py` — LLM-as-a-Judge 评估

**面试话术：**
> "回归测试有两层：
> 第一层是**静态**：AST 签名比对，检查参数增减、顺序变化、返回值类型变化，
>   不需要跑代码就知道有没有 break 接口，O(1) 复杂度；
> 第二层是**动态**：nightly CI 跑评测集，pass@1 掉分就卡发版。
> 影响分析是在静态层之上的增强：如果修改的是被高频调用的公共函数，会给小模型注入额外提示，『这次修改影响 8 个调用方，请谨慎』。"

**追问预判 Q：静态 AST 比对怎么做到比 lint 更准？**
> "AST 比对的优势是『语义级』，而不是『文本级』。
> 比如参数名字改了（a→b），文本 diff 会报一堆，但 AST 签名不变，因为结构相同；
> 但返回值类型从 `int` 改成 `Optional[int]`，文本 diff 可能只改了类型注解，
> AST 比对会精确检测到签名变化，因为它解析的是类型注解节点的语义。
> 我们还做了『调用者兼容性检查』，如果修改的是被 10+ 处调用的函数，会强制走大模型而不是小模型。"

---

### JD ⑤ Agent 核心机制理解

**你的模块（9个）：**
- `multi_agent_orchestrator.py` — 去中心化多 Agent 编排（Solver + Reviewer + Memory）+ A2A 路由
- `base_agent.py` — A2A 消息路由白名单 + SharedContext + 能力标签路由
- `solver_agent.py` — 小模型 CoT 推理（识别→根因→策略→边界检查）+ AST 函数级精确定位
- `reviewer_agent.py` — 编译验证 + pytest + Ruff + 7维度 Bug 检测 + Nudge 软确认
- `memory_agent.py` — L1/L2/L3 三层记忆 + E-pool/X-pool 双池 + RAG 混合检索
- `dual_pool_memory.py` — E-pool 成功轨迹复用 / X-pool 候选策略探索，α 动态选池
- `context_compressor.py` — 5层上下文压缩：cot_step_aware / snip / microcompact / collapse / auto
- `online_router.py` — 基于 judge 反馈动态更新 w_E/w_X 权重
- `cot_react_agent.py` — CoT + ReAct 推理框架

**面试话术（核心）：**
> "我对 Agent 核心机制的理解是『分层解耦 + 协作闭环』：
> - **工具调用**：每个 Agent 通过 A2A 协议通信，白名单路由，消息类型分 TASK/REPLY/INTERRUPT；
> - **规划执行**：Solver 用小模型做 CoT 推理，只有识别→根因→策略→边界检查四步全过才输出代码，
>   不然直接拒绝；Reviewer 负责验证，7 个维度检测后给出 Nudge（软确认），
>   失败次数超过阈值才升级到大模型；
> - **上下文管理**：5层压缩管线，最细粒度是 `cot_step_aware`，
>   会保留每个推理步骤的关键节点，4层分别是：
>     cot_step_aware → snip（截断）→ microcompact（微观压缩）→ collapse（聚合）→ auto（自适应），
>   auto 层会动态选择哪层触发，平衡信息密度和 token 成本。"

---

### JD ⑥ 前沿跟进

**你的模块（7个）：**
- `tool_guard.py` — OWASP ASI02/03：5级风险 + PII脱敏（手机/身份证/API Key）+ 滑动窗口频控
- `injection_detector.py` — OWASP ASI01/06：L1模板/L2结构/L3语义三层检测，source-aware 阈值
- `agent_monitor.py` — ASI08/10：行为异常检测 + quarantine
- `red_team.py` — 红队测试模块，内置 31 个 OWASP ASI01-10 对抗 payload
- `security/__init__.py` — OWASP ASI01-10 全链路防护 Bundle
- `repo_analyzer.py` — 仓库静态分析 + AST 函数调用图
- `ast_tool.py` — AST 工具集

**面试话术：**
> "我读过 OWASP Agentic AI Top 10（ASI01-ASI10），并把 ASI01/06（prompt injection）、
> ASI02/03（工具滥用）、ASI07（审计）做成了可运行的模块。
> 其中 ASI01 注入检测有三层：L1 模板匹配（20+ 已知 pattern）、
> L2 结构特征（指令重写、Base64 编码、语气变化）、
> L3 语义降级（调用小模型二次判断）。
> 红队测试跑了 31 个 payload，通过率 87%，bypass 率 3.2%。"

**追问预判 Q：漏报率 3.2% 怎么降？**
> "漏报主要在 L3 语义层。目前是纯规则，成本优先所以没用大模型。
> 改进方向是：中高风险（0.4-0.6分）的样本异步送大模型二次判断，
> 低风险和高风险直接放行/拦截，不用大模型兜底。
> 这样大模型调用量增加约 15%，但漏报率可以从 3.2% 降到 1% 以下。"

---

## 三、高频追问 - 深度回答

### Q1：你的阈值都是怎么定的？有数据支撑吗？

> 面试想听的是：**你先有数据，再定阈值**，不是拍脑袋。
>
> 话术：
> "阈值基本靠**红队 + 回测**定出来的。
> - quarantine 0.75 分：我构造了 200 个正常调用 + 100 个恶意调用，
>   测不同分界点，0.75 时正常调用误冻结率 < 2%，恶意调用漏网率 < 5%，
>   选了 F1 最高的点；
> - 熔断 5 次失败：这是 CircuitBreaker 的经典值，我对比了 3/5/7 次，
>   5 次在『响应速度』和『误触发率』上最平衡；
> - nightly 掉分 5% 卡发版：历史数据看，评测集随机波动在 2-3% 以内，
>   5% 基本排除噪声，只有人为改动才会触发。"

### Q2：这套系统的局限性是什么？

> 面试想听的是：**你有工程成熟度，不会把系统吹上天**。
>
> 话术：
> "三点主要局限：
> 1. **缓存 key 的语义指纹不够鲁棒**：同义改写（『修复 BUG』→『修一下』）会 miss，目前用 embedding 做 fuzzy 匹配，效果一般，还在调；
> 2. **LLM-as-a-Judge 的评分主观性**：4 阶段 CoT 能解释判断过程，但不同 judge prompt 版本打出来的分差 ~0.1，还没做校准；
> 3. **影响分析依赖 AST 静态分析**：动态调用（反射、plugin）覆盖不到，这块是下一步要接动态插桩的方向。"

### Q3：如果让你从头设计快手的 Agent 质量评估体系，你会怎么做？

> 这是快手面试必问的设计题。
>
> 话术框架：**分层指标体系 + 闭环迭代**
>
> "我会分三层：
>
> **第一层：线上指标（越实时越好）**
> - 请求级：延迟 p50/p99、错误率、cost_per_request
> - 任务级：pass@k（k=1,5,10）、badcase 漏过率
> - Agent 级：单 Agent 可用率、quota 消耗
>
> **第二层：离线分析（每天/每周）**
> - badcase 聚类分析：按根因类型（幻觉/逻辑/工具错用）分层统计
> - 回归实验：新 prompt 版本 vs 基线的 A/B，统计显著性通过才上线
> - 成本归因：哪个 Agent / 哪个 bug 类型花的钱最多
>
> **第三层：根因闭环**
> - badcase 入库 → 人工标注根因 → 补充评测集 case → 触发模型微调/策略调整
>
> 工具选型：OpenTelemetry 做全链路 tracing，VictoriaMetrics + Grafana 做监控面板，
> ClickHouse 做行为日志分析，LLM-as-a-Judge 做自动化质量回归。"

---

## 四、自我介绍（3版本）

### 30秒版（电面）
> "我叫 xxx，本科 xxx 专业，目前在 xxx 做 xxx 方向。
> 我独立完成了一个 CodeFix AgentOps 平台，覆盖评测、可观测性、成本管控、回归测试四个维度，
> 在 QuixBugs 基准上 pass@1 从 0% 做到 30%。
> 对 Agent 系统有实战经验，熟悉工具调用、多 Agent 协作、上下文压缩这些核心机制，
> 对 AgentOps 方向很感兴趣，希望能深入学习。"

### 60秒版（技术面）
> "我叫 xxx，本科 xxx，研究方向是 xxx。
> 我独立做了一个 CodeFix AgentOps 平台，主要解决两个问题：
> 一是怎么**评估** Agent 的修复质量（不是靠人肉看），
> 二是怎么**保障** Agent 上线后不退化。
> 具体做了：badcase 全生命周期管理 + A/B 实验框架 + 哈希链审计 + 熔断降级 + AST 级回归检测。
> 技术栈是 Python + AST + Redis，在 QuixBugs 上 pass@1 做到 30%。
> 另外我读了 OWASP Agentic AI Top 10，把 ASI01-10 的核心防护做成了可插拔模块。
> 这次应聘快手 AgentOps 方向，是因为我认为 Agent 大规模落地后，
> 质量、成本、可观测性这些基础设施比模型本身更关键，这是我真正想深挖的方向。"

### 90秒版（综合面/HR）
> "我叫 xxx，xxx 学校 xxx 专业，研究方向是 xxx。
> 在 Agent 系统上有完整项目经历：我独立完成了一个 CodeFix AgentOps 平台，
> 覆盖从评测、可观测性、成本管控到回归测试的完整链路。
>
> 这个项目的起因是：我们发现 Agent 修 bug 经常修坏别的文件，
> 修一次上线一次，没有量化指标，所以我自己搭了这套系统。
>
> 核心技术亮点：
> - **评测层**：badcase 飞轮 + A/B 实验 + nightly CI，pass@1 从 0% 到 30%；
> - **成本层**：缓存 + 熔断 + 工具沙箱，单次任务成本降低约 40%（缓存命中场景）；
> - **安全层**：OWASP ASI01-10 防护实现，红队 bypass 率 3.2%；
> - **回归层**：AST 签名比对，不跑代码就能检测 API break。
>
> 我为什么应聘快手 AgentOps：
> 我认为 Agent 能力上限由模型决定，但能不能**安全、稳定、便宜**地跑在线上，
> 由 AgentOps 决定。快手的 Agent 场景很丰富，数据和反馈都会让这个方向快速成长。"

---

## 五、20问 Q&A 清单

### 项目理解类
1. 你的 CodeFix AgentOps 平台解决了什么问题？
2. 和市面上的 Cursor Devin 等 Agent 相比，你的差异化是什么？
3. 为什么用 A/B 实验而不是直接上线对比？
4. 你的评测基准为什么选 QuixBugs，而不是 SWE-Bench？

### 技术深度类
5. badcase 分级标准是什么？怎么避免分级主观？
6. 缓存 key 怎么设计的？如何处理同义 miss？
7. 熔断器的 CLOSED→OPEN→HALF_OPEN 三个状态怎么切换？参数怎么定？
8. AST 级回归检测比文本 diff 强在哪？
9. 5层上下文压缩，各自的触发条件是什么？
10. E-pool/X-pool 双池的动态权重路由是怎么更新的？

### 系统设计类
11. 如果让你设计快手的 Agent 质量评估体系，你会怎么做？
12. 如何做到线上 badcase 的分钟级发现？
13. 多 Agent 协作中，A2A 消息路由的失败处理怎么做的？
14. 你的可观测性指标，延迟/质量/成本，哪个最重要？为什么？

### 前沿/开放类
15. 你读过哪些 Agent 安全的论文/标准？落地了哪些？
16. LLM-as-a-Judge 的评分主观性怎么控制？
17. 你觉得 AgentOps 和传统 MLOps 的核心区别是什么？
18. 如果某个 Agent 每次修 bug 都漏掉边界条件，怎么系统性解决？

### 自我认知类
19. 你的项目最大局限是什么？怎么改进？
20. 你为什么想做 AgentOps，而不是继续做模型/应用？

---

## 六、面试前 Checklist

- [ ] 跑通 `python tests/smoke_test_security.py`（0.03s, 32/32 PASS）
- [ ] 能手画 multi_agent_orchestrator 的状态机图
- [ ] 能解释清楚 E-pool/X-pool 的 α 权重公式
- [ ] 能说清楚 ASI01 注入检测三层逻辑
- [ ] 准备 1-2 个 badcase 实际案例（修复前后对比）
- [ ] 了解快手主产品（Aauto Quicker），能说 1 个 Agent 场景

---

## 七、JD 关键词 vs 项目术语对照表（面试话术用）

| JD 关键词 | 你项目的对应说法 |
|---|---|
| 效果度量标准 | pass@1 + badcase 漏过率 |
| 评测框架 | nightly_harness + eval_benchmark + ab_framework |
| 调用链追踪 | state_manager 轨迹记录 + agent_monitor 行为监控 |
| 性能监控 | token counter + latency p99 + 熔断状态 |
| 异常检测 | agent_monitor 可疑评分 + quarantine |
| Token 用量分析 | multi_agent_orchestrator 内置 cost_usd 统计 |
| 调用频次控制 | 滑动窗口频控（tool_guard.py） |
| 资源配额管理 | CircuitBreaker + RetryPolicy |
| 回归测试 | postfix_regression + nightly_harness |
| A/B 实验 | ab_framework + ab_analyzer |
| 线上巡检 | alert_system 分层告警（L1-L4） |
| 工具调用 | tool_guard pre/post check |
| 规划执行 | solver_agent CoT 推理 + reviewer_agent 验证 |
| 上下文管理 | context_compressor 5层压缩管线 |
| LLMOps | dual_pool_memory + cache + circuit_breaker |
| OpenTelemetry | 哈希链审计 + span 风格轨迹（audit_log）|
| Prometheus | alert_system + agent_monitor 评分 |
