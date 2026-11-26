# Agent 全栈研发工程师 · 精准面试准备

> **目标岗位**：Agent 全栈研发工程师（金融 Agent 评测平台）
> **面试时间**：3 天后
> **核心策略**：把 CodeFix-Agent 项目重新包装为"小规模评测平台原型"，用现有代码证明你具备搭建完整评测体系的能力
> **生成时间**：2026-07-11

---

## 一、JD 深度拆解：他们到底在招什么人

### 1.1 岗位核心关键词（按权重排序）

| 权重 | 关键词 | 你项目的对应 |
|------|--------|-------------|
| **P0** | Agent Evaluation / Trace 采集回放 / 自动评分 | AB 框架、Prometheus 指标、Harness 评分 |
| **P0** | LLM-as-Judge / Agent-as-Judge / Process Reward | `llm_judge.py` Stage-Level 评估 |
| **P0** | CI/CD 回归验证 / Prompt/模型变更的自动回归 | A/B 实验框架 + 灰度发布 + 统计检验 |
| **P0** | 多 Agent / 多模型 / 多策略对比评测 | 双模型协作 + 路由器 + 评分体系 |
| **P1** | Data Flywheel / Bad Case Mining / 人工反馈 | ReflectionMemory 失败经验提取 + 质量门槛 |
| **P1** | Debugging / 逐环节归因 / 根因诊断 | OTel 链路追踪 + 告警系统 |
| **P1** | Tool Use / Function Calling / Planning | MCP 工具链 + 安全沙箱 |
| **P2** | 个人开源 / Agent 相关项目贡献 | CodeFix-Agent 就是 |
| **P2** | ACM / Kaggle | 这块你自己评估 |

### 1.2 他们最怕招到什么人

1. **只会调 API 的":-(":** JD 明确要求"扎实的全栈研发能力"+"能独立完成复杂系统设计"，所以你不能只讲"我接了 GPT-4o"，要讲你搭了哪些基础设施。
2. **不懂评测的人**: 评测不是"跑个 pass@1 就完了"，他们要的是 Trace 回放、根因诊断、回归验证。你项目里缺的恰恰是这些，需要重点补充。
3. **没有工程化意识的人**: "接入 CI/CD"、"支持 Prompt/模型变更的自动回归"——这些都是 DevOps/MLOps 思维。

---

## 二、项目重定位：从小模型代码修复 → 评测平台原型

### 2.1 核心重定位话术（面试第一句话）

> "我做了 CodeFix-Agent，这是一个**代码修复 Agent 评测平台原型**。
> 核心能力包括：Trace 采集（每轮修复的 CoT 推理链路）、自动评分（LLM-as-Judge + 编译/测试验证）、根因诊断（OTel 全链路追踪）、A/B 实验框架（支持 Prompt/模型/路由策略的统计回归验证）。
> 这个项目的评测链路设计，和你们构建金融 Agent 评测平台的思路是一致的。"

### 2.2 你的项目恰好覆盖的 JD 要点

```
JD 要点                              你项目对应
─────────────────────────────────────────────────────────────
"大规模评测任务调度"                   → FastAPI + 滑动窗口限流 + Session 管理
"Trace 采集回放"                      → OTel span 链路追踪 + JSONL 审计
"自动评分"                            → LLM-as-Judge（Stage-Level）+ Compile-First
"根因诊断"                            → OTel span → 逐环节定位慢在哪一步
"版本对比和横向 Benchmark"            → AB 框架（SQLite 持久化 + Welch's t-test）
"LLM-as-Judge / Agent-as-Judge"       → llm_judge.py（CoT 四步独立评分）
"Process Reward / 规则校验"           → GRPO 六维 Reward + Ruff 静态分析
"Prompt/模型变更的自动回归"            → AB 框架 + traffic_ratio 灰度 + 统计检验
"多 Agent / 多模型 / 多策略对比"       → 双模型协作 + OnlineRouter + AB 框架
"Data Flywheel（采样→合成→反馈）"     → ReflectionMemory + E-pool/X-pool 循环
"Tool Use / Function Calling"         → MCP 工具链（filesystem + git）
"上下文工程"                           → CompactionPipeline 5 层渐进压缩
```

---

## 三、差距分析：你还缺什么

### 3.1 缺口优先级矩阵

| 优先级 | 缺口 | 严重程度 | 补救方案（3天内可行） |
|--------|------|----------|---------------------|
| **P0** | 真实业务场景评测数据 | 高 | 用 QuixBugs + MBPP + 自己注入的 bug 作为"金融代码评测"替代，强调"评测方法论通用" |
| **P0** | 没有 CI/CD 接入 | 高 | 讲清楚"如何设计 CI/CD 回归流程"，用 docker-compose 演示本地可跑即可 |
| **P1** | Trace 回放能力 | 中 | 强调 OTel span 的 trace 数据已经可以导出，天然支持回放 |
| **P1** | Bad Case 人工审核流 | 中 | 讲 ReflectionMemory 的质量门槛机制，映射为"人工反馈 → Bad Case 入库" |
| **P1** | 评分指标体系不完整 | 中 | 补充讲 Pass@K、Wilson CI、Cohen's d 的设计思路 |
| **P2** | 模型/工具链版本管理 | 低 | 提到"可通过 AB 框架的 variant.params 做版本标记" |
| **P2** | 多 Agent 评测（MCP 集成） | 低 | MCP 工具链已实现，讲清"外部工具如何通过 MCP 接入评测" |

### 3.2 最关键的弥补话术

**如果被问到"你觉得你的项目离生产级评测平台差什么"：**

> "主要是两件事：
> 1. **评测规模**：我目前跑的是 QuixBugs 教学集（几十道题），生产环境需要真实金融代码的评测数据。我设计了 Bad Case 挖掘 + 人工反馈的闭环，但还没有上线真实流量来验证。
> 2. **版本管理**：我目前的评测是一次性的，生产环境需要支持 Prompt/模型版本的 A/B 对比和历史回归。我已经有 AB 框架支持这个，但还没有接入真实 CI/CD。
> 这两个方向我也在探索——比如用 GitHub Actions 做自动化评测触发，用 QuixBugs + 自己注入的 bug 作为评测集。"

---

## 四、核心知识点（按 JD 分类，3天速记）

### 4.1 Agent 评测体系（JD P0，必须能讲清楚）

#### Q: 你怎么评估一个 Agent 系统？

**三句话版本**：
> "评估 Agent 不能只看最终结果，要看过程。我用三层评估：
> 1. **任务级**（Pass@1）：代码能不能修好，编译 + 测试过了就算成功
> 2. **过程级**（每步正确率）：用 LLM-as-Judge 对 CoT 推理的 4 步独立评分——Bug 识别 / 根因分析 / 修复策略 / 边界检查
> 3. **成本级**（延迟 + Token）：端到端 P50 延迟、Token 消耗
> 这样做的好处是能定位到'推理哪一步出了问题'，而不只是'修没修好'。"

**追问：为什么需要 LLM-as-Judge？**

> "因为代码修复有 ground truth（编译 + 测试），但推理过程没有。
> 比如两个方案都修好了，但一个用了 5 步、一个用了 2 步；
> 或者两个都没修好，但一个根因分析对了、只是修复方案错了，另一个整个推理方向就错了。
> 这两种'失败'的原因完全不同，LLM-as-Judge 能把它们区分开。"

#### Q: Pass@1 和 Pass@K 是什么区别？

> "Pass@1 就是给一次机会，通过就是通过，不通过就是不通过。
> Pass@K 是给 K 次机会，K 次里只要有一次通过就算成功。
> 公式是 Pass@K = 1 - (1 - pass_rate)^K。
> 用法上，Pass@1 是'这个模型这次能不能搞定'，Pass@K 是'我允许多次重试的话能搞定多少'。
> 面试时注意：如果面试官问你 Wilson CI，问的是'这个小样本下 pass@1 的置信区间是多少'，不是让你手算。"

#### Q: 你怎么做回归测试？

> "核心是 A/B 实验框架：
> 1. 流量按 request_id hash 确定性分流，同一个请求永远走同一个 variant
> 2. 对照组走旧策略，实验组走新策略（比如换 prompt / 换模型 / 改路由规则）
> 3. 每个 case 记录 Pass@1 / 延迟 / Token 消耗
> 4. 跑够 30 个样本后，用 Welch's t-test 做统计检验
> 5. 只有 p < 0.05 才推广，否则回滚
> 这个框架的好处是'不需要改代码'，配置 YAML 就能定义新实验。"

### 4.2 Trace 与根因诊断（JD P0）

#### Q: 你的系统出问题了你怎么排查？

> "我有完整的 OTel 链路追踪。根 span 是 'CodeFixTask'，子 span 往下分：
> - Phase.bug_analysis（主模型分析 bug）
> - Phase.root_cause（主模型定位根因）
> - Phase.fix（小模型生成代码）
> - Phase.review（编译 + 测试验证）
> - LLM.call（具体的模型调用，含 token.total 属性）
> 
> 出问题时，我查 Prometheus 的 histogram_quantile(0.99) 看哪个 span 慢了，
> 再点进 OTel trace 看具体是哪一步卡住了。"

#### Q: 你怎么做告警？

> "三层告警：
> 1. **成本告警**：TokenTracker 按 key 记录用量，80% WARNING / 95% CRITICAL / 100% EXCEEDED，升级时触发回调
> 2. **延迟告警**：Prometheus P99 > 30s 触发
> 3. **队列健康告警**：SSE 流式队列有 _dropped_total 计数器，丢 1/10/50/100 个分档回调
> 
> 告警原则是'降级'——先 Slack、再严重告警、最后叫醒值班，避免告警风暴。"

### 4.3 多模型/多策略对比（JD P0）

#### Q: 你怎么决定用哪个模型？

> "我有一个 OnlineRouter 做动态路由。核心是一个概率公式：
> 当 E-pool（高质量记忆池）有相关经验（相关性 ≥ 0.6）时，强制走 E；
> 否则按概率选 E 或 X（探索池）。
> 
> judge 评分提升时 E 权重 +0.5，下降时 ×0.5；
> X-pool 成功时 E 权重 -0.5，失败时 E 权重 +0.5。
> 
> 这是 DECENTMEM 论文的在线学习思路，理论上能保证 O(log T) 累积遗憾。"

#### Q: 多模型路由的工程实现？

> "我有一个 LLM Router（`src/api/llm_router.py`）：
> - 小模型（Qwen2.5-Coder-1.5B）：¥0.001/次，50ms，负责生成
> - 大模型（GPT-4o）：¥0.03/次，2s，负责验证 + 反馈
> 
> Compile-First 是关键：60% 的 case 编译通过就直接返回，**根本不走大模型**。
> 只有编译失败才升级到大模型，最坏情况 3 轮，合计 ≤ ¥0.09/case。"

### 4.4 Tool Use / Function Calling（JD P1）

#### Q: 你怎么做工具调用？

> "我实现了 MCP（Model Context Protocol）工具链：
> - 文件系统工具：读文件、搜文件、查代码结构
> - Git 工具：查 blame、查历史、查 diff
> 
> MCP 协议的好处是'工具可以被外部系统（Cursor、Claude Desktop）调用'，
> 同时也可以被内部的 Agent 调用。我用 stdio 模式做进程间通信，
> 不依赖外部服务。"

### 4.5 上下文工程（JD P1）

#### Q: 你怎么处理长上下文问题？

> "5 层渐进压缩：
> 1. Budget Reduction（> 8000 字符）：截断开头+末尾各 2000
> 2. Snip（累计历史 > 30000）：裁剪低价值片段
> 3. Microcompact（token > 40000）：合并重复结果
> 4. Context Collapse（token > 60000）：时间投影摘要
> 5. Auto-compact（token > 80000）：LLM 语义摘要
> 
> 原则是'前面层能搞定就不触发后面层'，每层都有日志可回溯。"

---

## 五、训推不一致问题（你特别关心的）

### 5.1 问题本质

> "你说得对，这是一个真实存在的问题。
> 训练时小模型处理的是**单个函数的 bug 修复**（QuixBugs 数据集），
> 但推理时可能要处理**仓库级别的 bug 定位 + 修复**。
> 这里有三个层面的 gap：
> 1. **粒度 gap**：训练是'给一个 buggy 函数让你修'，推理是'从 1000 个文件中找到哪个函数有 bug'
> 2. **上下文 gap**：训练时 bug 函数直接给你，推理时需要先定位
> 3. **依赖 gap**：训练时 bug 函数是孤立的，推理时 bug 可能跨文件依赖

### 5.2 你已经在做的缓解措施

> "我已经在几个层面缓解这个问题：
> 1. **AST 遍历**：`CoTReActAgent` 用 AST 解析代码结构，不是全量扫描文件，先缩小到函数级别
> 2. **仓库分析器**：`src/tools/repo_analyzer.py` 实现了依赖分析 + AST 遍历，可以做跨文件定位
> 3. **MCP 工具链**：通过 git blame 和文件 history 辅助定位'谁改坏了'
> 4. **Compile-First 短路**：不管仓库多大，最终验证还是靠编译 + 测试，这是通用的
> 5. **分层策略**：先用 grep/AST 定位候选函数 → 小模型修 → 编译测试验证。不要求小模型'理解整个仓库'

### 5.3 还差什么（诚实回答）

> "坦诚讲，仓库级定位策略还不够成熟。
> 我的 AST 定位模块和仓库分析器都写了，但还没有在真实多文件项目上做过端到端验证。
> 这也是我接下来要做的事情：
> 1. 在 Django/Flask 这种有完整测试套件的真实仓库上做端到端评测
> 2. 用 GitHub fix commit（'fix: ...' 的历史）作为 ground truth 数据集
> 3. 把仓库定位策略（AST + 错误堆栈 + git blame）接进主流程
> 
> 我觉得这个 gap 不是'架构错了'，而是'评测数据集还没覆盖到复杂场景'。
> 架构上我已经有分层处理的思路了，缺的是在真实场景下验证和迭代。"

---

## 六、面试当天话术模板

### 6.1 自我介绍（90 秒）

> "我叫 XXX，计算机专业，主要做 AI Agent 应用开发。
> 
> 我做了 **CodeFix-Agent**，一个代码修复 Agent 评测平台。核心解决的问题是：
> 直接用 GPT-4o 修代码贵（¥0.3/次）且不稳定，所以我设计了一个**小模型先试、大模型兜底**的漏斗——60% 的 case 编译通过就直接返回，不需要大模型。
> 
> 我做的工作可以分成三块：
> 1. **评测链路**：实现了 LLM-as-Judge（Stage-Level CoT 评分）、A/B 实验框架（Welch's t-test 统计检验）、Prometheus + OTel 全链路追踪
> 2. **Agent 协作**：双模型分工（1.5B 生成 + GPT-4o 验证）+ DECENTMEM 双池记忆（E-pool/X-pool 动态路由）
> 3. **工程化**：6 层安全沙箱、MCP 工具链（filesystem + git）、FastAPI + JSONL 审计 + 滑动窗口限流
> 
> 效果是 Pass@1 从 54% 提到 87%，大模型调用减少 60%，端到端延迟降低 44%。
> 这个项目让我深度理解了 Agent 评测的方法论，包括如何设计评分体系、做统计回归、做根因诊断。
> 这也是我投这个岗位的原因——你们要建的金融 Agent 评测平台，和我的思路是一致的。"

### 6.2 面试官追问：这个岗位要建金融 Agent 评测平台，你怎么看？

> "我认为金融 Agent 评测有三个特殊挑战，也是你们的 JD 提到的：
> 1. **事实正确性**：金融场景里'代码能跑'不够，必须保证计算结果正确，所以需要 LLM-as-Judge + 规则校验双重验证。我的 Compile-First 思路是类似的。
> 2. **工具调用可靠性**：金融 Agent 会调用交易 API/数据库，工具调用错误代价很高。我的 6 层安全沙箱 + MCP 工具链就是为了解决这个问题。
> 3. **回归验证**：金融合规要求每次变更（prompt/模型/工具链）都必须有量化依据。我的 A/B 框架 + 统计检验就是为了这个场景设计的。

> 我理解这个岗位的核心能力要求是：**评测方法论 + 全栈工程能力 + 数据闭环意识**。
> 我的 CodeFix-Agent 项目虽然不是金融场景，但评测方法论是通用的——评分体系、A/B 实验、根因诊断、Bad Case 挖掘，这些我都落地实践过了。"

### 6.3 面试官追问：你觉得你的项目最大不足是什么？

> "两个方向：
> 1. **评测规模**：我的评测目前只在 QuixBugs 教学集上跑（几十道题），没有真实仓库级别的端到端验证。仓库定位策略（AST + git blame）写好了但还没接进主流程，这是后续要做的事。
> 2. **数据闭环**：我设计了 ReflectionMemory + E-pool/X-pool 的数据循环，但还没有真实用户在生产环境里跑，产生真实的 Bad Case 来迭代评测体系。
> 
> 这两个不足恰好是你们岗位要做的事情——真实场景的评测 + 数据飞轮。所以我觉得这个岗位和我的项目是非常 match 的。"

---

## 七、3 天冲刺计划

| 天 | 任务 | 产出 |
|----|------|------|
| **Day 1** | 读 `src/eval/ab_framework.py` 前 200 行 + `src/observability/otel_tracer.py` 核心逻辑 | 能现场画架构图 + 讲清楚统计检验原理 |
| **Day 2** | 读 `docs/interview-qa-agentops-easy.md` 全部 + `docs/token-management-design.md` 速查表 | 能用大白话讲清楚 A/B 框架 + Token 管理 |
| **Day 3** | 读 `docs/interview/AB实验框架指南.md` 面试话术部分 + MCP README | 能讲清楚"hash 分流 vs 随机分流"+"MCP 如何让工具可扩展" |

### 每天必须背熟的数字

**Day 1 必背**：
- Pass@1: 54% → 87%（+33pp）
- 60% 大模型调用减少
- 44% 延迟降低
- AB 框架：min_sample_size = 30，p < 0.05 才推广

**Day 2 必背**：
- 三层防御：Pre-call 预估 + Post-call 配额 + 滑动窗口（30 req/60s/key）
- 80/95/100% 三档告警
- ¥0.001（小模型）vs ¥0.03（大模型），最多 ≤ ¥0.09/case

**Day 3 必背**：
- MCP 三件工具：read_file / search / get_code_structure
- OTel span 结构：CodeFixTask → Phase.bug_analysis → LLM.call
- LLM-as-Judge 四步：Bug 识别 / 根因分析 / 修复策略 / 边界检查

---

## 八、面试文档速查索引

| 你需要的内容 | 去哪里找 |
|-------------|---------|
| A/B 实验框架面试话术（最全） | `docs/interview/AB实验框架指南.md` |
| Token 管理速查表（数字全） | `docs/token-management-design.md` |
| AgentOps 大白话版（通俗易懂） | `docs/interview-qa-agentops-easy.md` |
| 技术深挖版（代码行号引用） | `docs/interview-qa-agentops.md` |
| 技术复盘（工程决策权衡） | `docs/technical-deep-dive.md` |
| MCP 工具链 | `src/mcp/README.md` |
| AB 框架核心代码 | `src/eval/ab_framework.py` |

---

*文档生成：2026-07-11 · 针对 Agent 全栈研发工程师 JD 精准定制*
*核心策略：项目重定位为"评测平台原型"，用方法论证明潜力而非用规模证明能力*
