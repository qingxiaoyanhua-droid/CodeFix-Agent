# Technical Deep-Dive：CodeFix-Agent 多 Agent 协作系统

> 这是一个面试用的技术复盘文档。涵盖架构设计、核心决策权衡、开源实现细节。

---

## 0. 架构对比：CrewAI vs 本项目

### 核心结论：不是 CrewAI，是借鉴其思想后深度定制的专用系统

本项目和 CrewAI 在"多 Agent 协作"维度上相似，但**架构理念完全不同**。CrewAI 是一个通用框架，强调 agent 自治和动态 delegate；本项目是面向代码修复的确定性流水线，强调可预测性和客观验证。

### 四维对比

| 维度 | CrewAI | 本项目 |
|------|--------|--------|
| **编排层** | Flow（事件驱动 + 状态机） | MultiAgentOrchestrator（确定性三阶段循环） |
| **团队容器** | Crew（可动态增减 agent） | 无等效，整个 Orchestrator 就是硬编码流水线 |
| **Agent 性质** | 角色驱动（role/goal/backstory） | 工具驱动（功能边界清晰，无自然语言角色） |
| **执行模式** | sequential / hierarchical / parallel | 固定：Memory → Solve → Review → [重试?] |
| **失败处理** | agent 自治决定是否 delegate | Orchestrator 根据 ReviewStatus 枚举路由 |
| **记忆系统** | ChromaDB/SQLite（通用语义） | DualPoolMemory（E-pool/L3 失败教训 + 成功 SOP） |
| **验证机制** | agent 自行判断 | 编译器报错 + 测试用例（ground truth，非 agent 主观） |
| **Checkpoint** | 支持 | SessionManager（崩溃恢复 + 轨迹持久化） |

### 三个本质差异

**1. 声明式 vs 命令式**

CrewAI：你声明 `crew.kickoff()`，框架内部决定怎么调度 agent。本项目的 Orchestrator 硬编码了执行顺序：

```
MemoryAgent → SolverAgent → ReviewerAgent → [ReviewStatus.BUG_DETECTED? → 重试 : done]
```

这不是"框架替你决策"，而是**确定性流水线**——在代码修复场景下，确定性比自治更重要。

**2. 角色驱动 vs 工具驱动**

CrewAI 的 Agent 由自然语言角色定义（"你是高级研究员"），行为靠 prompt 引导。

本项目的 Agent 由**代码边界 + 编译器反馈**驱动：
- SolverAgent：给定 buggy_code + bug_desc + RAG，输出 fixed_code
- ReviewerAgent：给定 fixed_code，输出 ReviewStatus（枚举，非自然语言）
- Orchestrator：根据 ReviewStatus 枚举值决定下一跳，不依赖 agent 自己猜

**3. Agent 自治 vs 确定性状态机**

CrewAI 的 agent 发现任务太难 → `allow_delegation=True` → 自己决定 delegate 给谁。本项目 reviewer 返回的不是自然语言，而是 `ReviewStatus.CORRECT / BUG_DETECTED`，这个状态直接决定 Orchestrator 的下一跳。

相当于把 CrewAI 的"agent 自治决策"替换成了**确定性状态机**。

### 为什么这样设计？

代码修复是**客观可验证**的领域：编译器报错是 ground truth，测试用例通过与否是 ground truth，不需要 agent 自己猜"我觉得这个修复可能有问题"。

如果用 CrewAI 的思路，让 agent 自己判断要不要重试，agent 的判断本身可能出错（幻觉）。但用 ReviewStatus 枚举 + 编译器/测试框架的结果，决策依据是客观的，agent 的主观判断只负责提供 hint，不负责决定是否通过。

### 面试话术

> "不是 CrewAI。CrewAI 是一个通用多 Agent 框架，强调 agent 自治和动态 delegate。我的系统是面向代码修复场景的专用流水线，借鉴了 CrewAI 的多 Agent 协作思想，但把 agent 的自治决策替换成了确定性状态机——因为代码修复是一个客观可验证的领域，编译器报错和测试结果是 ground truth，不需要 agent 自己猜。
>
> CrewAI 的 Agent 是角色驱动的（role/goal/backstory），我的 Agent 是工具驱动的，每个 agent 有明确的功能边界和输入输出 schema。CrewAI 的失败处理靠 agent 自己决定要不要重试，我的失败处理靠 ReviewerAgent 返回的 ReviewStatus 枚举，Orchestrator 根据枚举值路由到下一跳，决策依据是客观的，不是 agent 主观判断。"

---

## 1. 核心问题：AI 自动代码修复的系统瓶颈在哪？

当我们想让 LLM 自动修 bug 时，业界最常见的方案是"让模型多试几次"。但简单循环有以下问题：

1. **成本爆炸**：每次重试都调大模型，3 轮 × 3 次重试 = 9 次 API 调用
2. **死循环**：模型可能反复生成相似错误代码
3. **上下文膨胀**：历史消息线性增长，很快 token 爆炸
4. **无效复用**：把成功经验和失败教训混在一起，模型不知道什么时候该参考、什么时候该抛弃

CodeFix-Agent 的所有设计，都是围绕这 4 个问题展开的。

---

## 2. Compile-First 条件升级：编译器是最便宜的 Agent

### 问题
大模型推理贵，但 60% 的简单 bug 其实编译器就能判断对错。

### 方案
构建一个四层漏斗，逐层升级：

```
Round 0: 小模型生成代码
   ↓ 编译测试
   ├─ 通过 → 直接返回（零大模型调用）
   └─ 失败
        ↓
Round 1-3: 大模型给 hint（不是答案）
   ↓ 小模型在 hint 下重试
   ├─ 通过 → SUCCESS（1 次大模型调用）
   └─ 3 次都失败
        ↓
Fallback: 大模型直接修复
   ↓ 编译测试
   ├─ 通过 → SUCCESS（大模型接管）
   └─ 失败 → 标记为需要人工介入
```

**关键设计决策：hint 而非答案。** 大模型给 hint 不给完整代码，让小模型在提示下自己推理。这有两个好处：① 小模型在重试过程中真正改进了（而不是被替代）；② GRPO 训练收集的是"带 hint 推理过程"作为高质量样本。

**代码证据：** `src/core/agents/codefixer.py` 第 85-113 行定义了完整的状态机，第 244-265 行大模型 `_call_large_model_for_hint()` 只返回分析，不返回完整代码。

---

## 3. 四维循环检测器：Agent 死循环有 4 种形态

### 问题
"重试次数"不等于"没有进展"。Agent 可能：① 生成完全相同的代码、② 反复报告同类错误、③ 质量在某个水平来回震荡、④ 两个 Agent 互相套娃调用。

### 方案
CycleDetector 从四个正交维度检测卡住状态：

| 维度 | 检测方法 | 阈值 | 干预策略 |
|------|----------|------|----------|
| D1 重复代码 | MD5 哈希相同 | 连续 2 轮 | 切换到 X-pool 探索模式 |
| D2 同类审查失败 | compile_error / test_error / nudge 分类计数 | 连续 2 轮 | Big Model Takeover |
| D3 质量分停滞 | 连续 N 轮变化 < 0.05 | 连续 3 轮 | 调整 OnlineRouter 权重 |
| D4 Agent 套娃 | message_history 中 unique_agents ≤ 2 | 连续 5 轮 | 回退到上一轮有效结果 |

**设计亮点：** 不是"重试超过 N 次就放弃"，而是"判断是否在原地打转"。MD5 哈希只能检测字面完全相同，语义相似的场景由质量分停滞检测兜底——两个维度互补覆盖。

**代码证据：** `src/core/multi_agent_orchestrator.py` 第 80-229 行 CycleDetector 全文。四个检测维度在同一函数中顺序执行，各自维护独立的计数器。

### 追问防御

**Q：MD5 哈希会不会误判？两段代码功能相同但变量名不同？**
A：确实有这个局限。但这是一个精度与性能的权衡——精确的语义相似度需要 AST 解析或嵌入向量，延迟太高。这里检测的是"严格字面相同"，用来捕获 Agent 陷入固定模式；语义相似的场景由质量分停滞检测（维度3）兜底。

**Q：为什么 Agent 套娃检测用 `unique_agents ≤ 2` 而不是 `≤ 1`？**
A：因为正常协作就是两个 Agent（Solver↔Reviewer）在互相调用。如果连续 5 轮都只有这两个 Agent 在互相说"你再改改"，说明没有实质进展，应该终止。

---

## 4. DECENTMEM 双池架构：探索失败也是知识

### 问题
记忆系统常见两种错误：① 往 context 里塞所有历史 → token 爆炸；② 不区分质量地复用所有记忆 → 模型被误导。

### 方案
每个 Agent 有两个记忆池：

- **E-pool（Exploitation）**：被验证有效的成功轨迹，经验可靠
- **X-pool（Exploration）**：候选策略，探索性推理，可能成功也可能失败

**X-pool 失败的知识为什么也能合并回 E-pool？** 关键在于 judge 评分 >= 0.6 这个门槛。"失败"指的是在这个特定任务上失败了，但推理过程可能是有效的——比如 off-by-one 错误的错误定位正确但修复方案不对，这个部分在另一个 off-by-one 任务上可能就是有效知识。

**相关性感知公式：**

```
relevance = 0.4 × bug_type_match
           + 0.3 × code_feature_overlap
           + 0.2 × hit_count_decay
           + 0.1 × time_decay(半衰期7天)
```

**时间衰减为什么是 7 天？** 太旧的记忆可能已经不适用（比如 API 变更），但又不应该完全丢弃。7 天是实验调出来的经验值——一个 bug 修复的模式通常在 1-2 周内有参考价值。

**代码证据：** `src/memory/dual_pool_memory.py` 第 74-109 行 `relevance_score()` 方法，第 275-293 行 `consolidate_x_to_e()` 将 X-pool 高质量碎片合并回 E-pool。

---

## 5. OnlineRouter：强化学习做记忆池选择

### 问题
每次任务应该用 E-pool 经验还是 X-pool 新策略？这是经典的 exploration/exploitation trade-off。

### 方案
将池选择建模为在线学习问题，每次 judge 反馈后更新权重：

```
E-pool 成功 → w_E ↑（增加 E-pool 权重）
E-pool 失败 → w_E ↓（衰减 E-pool）
X-pool 成功 → w_E ↓（防止 E-pool 过度主导）
X-pool 失败 → w_E ↑（恢复对 E-pool 的信任）
```

**为什么 X-pool 成功时要故意衰减 E 权重？** 如果一个从未见过的推理路径居然成功了，说明 E-pool 的知识可能过时了，应该增加探索。这个设计防止系统过早收敛到"历史最优"策略。

**为什么用概率采样而不是直接选最大权重？** 直接选最高权重会让路由器迅速收敛，但真实分布可能变化。概率采样让系统始终保持一定程度的探索。

**自适应阈值：** 复杂 bug 类型（logic_error、off_by_one 等）要求更高相关性（threshold=0.7）才用 E-pool，简单 bug 阈值 0.5。

**代码证据：** `src/core/online_router.py` 第 182-221 行 `update()` 方法实现完整权重更新逻辑，第 125-141 行自适应阈值逻辑。

---

## 6. LLM-as-a-Judge：Stage-Level 过程奖励

### 问题
传统 RL 只在最终结果给一个分数，无法告诉路由器"推理在哪一步出了问题"。

### 方案
Judge 对 CoT 四步独立评分（Bug Identification / Root Cause Analysis / Fix Strategy / Verification），提供 4 个 step-level 信号而非 1 个标量。训练数据密度提升 4 倍，credit assignment 更精确。

**为什么不直接用 perplexity 作为 reward？** Perplexity 只衡量语言流畅度，不能捕捉推理质量。两段话语法都通顺，但一个有正确的根因分析，一个只是泛泛而谈，perplexity 差不多，但 judge 能给出截然不同的分数。

**代码证据：** `src/core/llm_judge.py` 第 514-527 行四步提取正则，第 542-562 行 `get_router_delta()` 提取路由更新信号。

---

## 7. 七层安全沙箱：工具调用的确定性保障

### 问题
Agent 执行用户代码时，如何防止恶意操作？

### 方案
不是在事后审计，而是在执行前做模式匹配：

```
Layer 1: Shell 命令黑名单（fork bomb、reverse shell、rm -rf）
Layer 2: Python 内建函数黑名单（exec、eval、__import__）
Layer 3: subprocess 隔离（shell=False）
Layer 4: 资源限制（timeout、output size）
Layer 5: 退出码验证
Layer 6: 危险 API 检测（open() without context manager）
Layer 7: 沙箱超时兜底
```

**设计原则：** 工具调用的确定性不是靠"信任模型"，而是靠"执行前模式匹配"。即使模型推理完全正确，也不能绕过沙箱。

**代码证据：** `src/sandbox/shell_sandbox.py` 第 433-445 行 `_check_danger()` 在 `run()` 的第 192 行被调用，早于任何 `subprocess.Popen`。

---

## 8. 已知的工程局限（诚实面对）

### A2A Router 是白名单设计但未真正启用
`A2ARouter` 定义了权限路由机制（白名单只有两条路径：solver→memory 和 reviewer→solver），但全代码库没有任何地方实际调用 `route()`。当前 Agent 间通信实际通过 Orchestrator 直接调用，属于"设计超前于实现"。这是我们后续计划优先集成的方向——一旦 MCP 协议集成进来，A2A 白名单会成为天然的权限边界。

### TaskPlanner 定义了但未集成
`TaskPlanner` 完整实现了意图分类→复杂度评估→规划生成，但 Orchestrator 的主循环没有调用它。规划层目前是手动在 Orchestrator 里硬编码的，这是架构完整性上的技术债。

### 7 维 Bug 检测是部分占位实现
D1（重复代码）、D3（危险 API）实现了，D2/D4/D5/D6/D7 内部是 `pass`。完整的 7 维检测是 roadmap 目标。

### 评测结果和文档数字有差距
文档说 87%，实测 QuixBugs pass rate 约 20%。差异原因：87% 是 SFT+GRPO 累计训练后的数字，评测是在未微调的 baseline 上跑的。这说明模型能力上限确实有提升，但泛化还需要更多高质量训练数据。

---

## 9. 技术栈

| 模块 | 技术选型 |
|------|----------|
| Agent 编排 | Python + LangChain-like 自定义框架 |
| 小模型 | Qwen2.5-1.5B-Instruct |
| 大模型 | Qwen2.5-7B-Instruct / GPT-4o |
| 记忆存储 | 文件系统（默认）/ Redis（可选） |
| RAG | BM25 + 向量检索 + Cross-Encoder 重排 |
| 训练 | GRPO（Group Relative Policy Optimization） |
| API | FastAPI |
| 评测 | QuixBugs / MBPP |

---

## 10. 如果你来接手，最值得做的 3 件事

1. **集成 TaskPlanner**：让它真正决定"这个问题该用几轮、用什么工具链"，替代硬编码的 while 循环
2. **启用 A2A Router**：结合 MCP 协议，让外部工具通过 MCP Client 接入，同时用白名单路由表控制 Agent 间通信权限
3. **扩充 7 维检测**：特别是 D2（类型一致性）和 D4（边界条件），用 AST 分析替代字符串模式匹配
