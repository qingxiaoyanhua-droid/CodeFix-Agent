# CodeFix-Agent 项目完全吃透指南

> 本文档旨在帮助候选人彻底理解 CodeFix-Agent 项目的每一个设计决策、技术细节和面试应答策略。读完后，你应该能够自信地回答任何深挖式问题。

---

## 第一部分：项目全景（面试第一句话怎么说）

### 一句话介绍（30秒版本）

> "我做了一个代码自动修复 Agent 系统，核心是一个 Solver+Reviewer 双 Agent 协作循环：小模型（Qwen2.5-Coder-1.5B）负责推理生成修复代码，大模型（GPT-4o/DeepSeek）负责错误分析；同时我实现了 DECENTMEM 风格的双池记忆系统（E-pool 存成功经验、X-pool 存候选策略），上下文压缩管线让 10+ 轮对话的 token 消耗不超过 32k。"

### 一段话介绍（2分钟版本）

CodeFix-Agent 是一个多 Agent 协作的代码自动修复系统。系统由 Multi-Agent Orchestrator 作为调度中枢，协调三个专业 Agent：

- **SolverAgent**：小模型 CoT 推理生成修复代码，采用 4 步结构化推理（Bug识别→根因分析→修复策略→边界检查），同时支持 AST 函数级精确定位替换和 MAC 论文的 Symbol-Aware Pre-Search
- **ReviewerAgent**：编译验证+测试执行+7维度 AST Bug 检测+Ruff 静态分析+软验证 Nudge，MAC 论文的 Self-Verification Loop 实践
- **MemoryAgent**：三层记忆（L1上下文/L2失败教训/L3成功SOP）+ DECENTMEM 双池记忆（E-pool/X-pool）+ RAG 混合检索

系统在每个任务结束后自动将结果写入双池，成功案例进 E-pool，失败案例进 X-pool，X-pool 高质量碎片合并到 E-pool。同时实现了 ContextCompressor 的 6 层上下文压缩管线（CoT结构感知→snip→micro→collapse→auto→reactive），确保多轮对话 token 不超 32k 预算。

### 技术栈一句话总结

Python + 小模型（Qwen2.5-Coder-1.5B）+ 大模型（GPT-4o/DeepSeek）+ AST 语法树 + Ruff 静态分析 + FAISS/BM25 混合 RAG + JSONL 文件持久化（可选 Redis/MySQL）

---

## 第二部分：架构设计

### 整体架构图（文字版）

```
┌──────────────────────────────────────────────────────────────────────┐
│                         Multi-Agent Orchestrator                       │
│  (任务生命周期管理 / SharedContext 读写 / 循环检测 / 状态机驱动)          │
└──────────────────────────────────────────────────────────────────────┘
                                    │
           ┌────────────────────────┼────────────────────────┐
           ▼                        ▼                        ▼
┌──────────────────┐    ┌──────────────────┐    ┌──────────────────┐
│   SolverAgent    │    │  ReviewerAgent   │    │  MemoryAgent     │
│                  │    │                  │    │                  │
│ · 小模型 CoT 生成 │    │ · 编译验证        │    │ · L1/L2/L3 记忆 │
│ · AST 精确定位   │◄──►│ · 7维度 Bug 检测 │    │ · E-pool/X-pool │
│ · 大模型错误分析 │    │ · Ruff 静态分析  │    │ · RAG 检索       │
│ · Symbol Pre-Srch│    │ · Soft Nudge     │    │ · 上下文压缩     │
└──────────────────┘    └──────────────────┘    └──────────────────┘
           │                        │                        │
           └────────────────────────┼────────────────────────┘
                                    ▼
                         ┌──────────────────┐
                         │  SharedContext    │
                         │                  │
                         │ · buggy_code     │
                         │ · solver_output  │
                         │ · reviewer_output│
                         │ · memory_output  │
                         │ · trajectory     │
                         │ · message_history│
                         └──────────────────┘
                                    │
                    ┌───────────────┼────────────────┐
                    ▼               ▼                ▼
           ┌──────────────┐  ┌─────────────┐  ┌──────────────┐
           │ SharedMemory │  │ SessionMgr  │  │  AgentCache  │
           │ Store (A2A) │  │ (Checkpoint)│  │ (Stable Key) │
           └──────────────┘  └─────────────┘  └──────────────┘
```

### 数据流：从输入到输出的完整路径

**输入：** `buggy_code` + `bug_description` + `test_cases`（可选）

**路径 Step by Step：**

```
1. Orchestrator.run() 初始化 SharedContext
         │
2. MemoryAgent.run() 检索 L1/L2/L3 + E-pool/X-pool + RAG
   → context.memory_output = {l2_memories, l3_memories, e_pool, x_pool, rag_results}
         │
3. SolverAgent.run() 首轮生成（小模型 CoT）
   → context.solver_output = {cot_steps, fixed_code, model_used="small"}
         │
4. ReviewerAgent.run() 审查（编译→测试→7维度Bug检测→Ruff→Nudge）
   → context.reviewer_output = {outcome, quality_score, bug_reports, ...}
         │
5a. outcome == "success" → MemoryAgent.write_to_pool() → 双池写入 → DONE
         │
5b. outcome != "success" → 循环检测 → 是否 stuck？
         │
         ├─ No → SolverAgent.retry()（重试，小模型注入反馈）
         │         回到 Step 4（最多 3 轮）
         │
         ├─ Yes → 尝试人工介入 / 回退到上一轮有效结果
         │         写入 X-pool → DONE
         │
         └─ max_rounds 耗尽 → failed
```

### 为什么这样分层？

**为什么要让 Reviewer 独立出来，不让 Solver 自己验证？**

因为"自我验证循环"（MAC 论文的 Self-Verification Loop）存在一个根本矛盾：模型生成代码后，自己再检查一遍，往往会陷入"确认偏误"——倾向于认为自己的代码是对的。Reviewer 作为独立的 Agent，有自己独立的 prompt、独立的 AST 分析能力，独立于 Solver 的生成过程，这样验证结果才是可信的。

**为什么要用 SharedContext 而不是 Agent 之间直接调用？**

去中心化设计。SharedContext 是唯一的真数据源，每个 Agent 只读写自己相关的字段，不直接 call other Agent。这带来了三个好处：① 便于并行化，② 便于状态追踪和轨迹收集（GRPO 训练数据），③ 便于断点保存和恢复。如果 Agent 之间直接调用，状态就散落在各个对象里，很难序列化。

**为什么用小模型生成、大模型只负责分析？**

成本和效率。小模型（Qwen2.5-Coder-1.5B）生成一个修复方案的成本约 $0.001，而大模型（GPT-4o）做同样的事约 $0.01。在 max_rounds=3 的循环里，如果每轮都用大模型，成本是 3 倍。大模型只在"编译失败后分析错误"这个关键节点介入，成本可控，效果更好。

---

## 第三部分：核心模块深度解析

### 3.1 Multi-Agent Orchestrator（调度中枢）

#### 核心数据结构

```python
# SharedContext（所有 Agent 共享的数据容器）
@dataclass
class SharedContext:
    task_id: str
    buggy_code: str
    bug_description: str
    
    # Agent 输出（每个 Agent 写入，其他 Agent 读取）
    solver_output: Optional[Dict]    # Solver 的 CoT + 修复代码
    reviewer_output: Optional[Dict]  # Reviewer 的审查结果
    memory_output: Optional[Dict]    # Memory 的检索结果
    
    # 执行控制
    current_round: int = 0
    max_rounds: int = 3
    
    # 轨迹（用于 GRPO 训练 + 循环检测）
    trajectory: List[Dict]
    
    # 协作消息历史（A2A 路由记录）
    message_history: List[AgentMessage]
```

#### 核心调度逻辑（状态机驱动）

Orchestrator 的执行由状态驱动，不是硬编码的 if-else：

```
TaskPhase: INIT → MEMORY_RETRIEVE → SOLVING → REVIEWING → [MEMORY_WRITE] → DONE
                                                      ↘    ↑
                                                   (循环重试)
```

每轮循环：
1. `current_round += 1`
2. `_phase_solve(context)` → SolverAgent.run()
3. `_phase_review(context)` → ReviewerAgent.run()
4. 判断 outcome → success → memory_write → done
5. 检测循环 → stuck → 人工介入或回退
6. `current_round < max_rounds` → 继续；否则 → failed

#### 关键设计决策

**决策1：循环检测用 StateManager 统一管理，而不是每个 Agent 各自记录**

之前每个 Agent 自己记录循环，导致状态分散。现在统一用 `StateManager.loop_detector`，Orchestrator 的 CycleDetector 只是它的薄包装。好处是：循环检测逻辑只写一份，所有 Agent 的行为都在同一个 detector 下被检测。

**决策2：暂停/恢复用线程 Event 而不是任务队列**

`pause()` 设置 `_is_paused = True` 并 clear `_pause_event`，正在执行的 `run()` 在下一轮 while 循环的检查点感知到暂停，调用 `_handle_suspended()` 写入 checkpoint 后在 `_pause_event.wait()` 上阻塞。外部调用 `resume()` 时 set 事件，`_handle_suspended()` 返回，循环继续。这比拆分成 pause/resume 两个任务更简单。

**决策3：ContextCompressor 在 Orchestrator 层和 MemoryAgent 层各维护一份**

`Orchestrator.context_compressor` 在 `_phase_memory_retrieve` 时触发（trajectory > 15 条），`MemoryAgent.compressor` 在 `run()` 时按 token 数触发。两者互为补充，Orchestrator 的侧重"长期任务轨迹"，MemoryAgent 的侧重"每轮检索时的上下文"。

#### 可能被深挖的问题

**Q1：Orchestrator 怎么避免成为单点瓶颈？**

实际上 Orchestrator 只负责任务调度，不做具体生成/审查/记忆操作。真正的计算在三个 Agent 里并行（理论上可以并行，但当前实现是串行调用）。去中心化的目标是让 Agent 之间可以直接 A2A 通信，减少对 Orchestrator 的依赖。比如 SolverAgent 被 Reviewer 拒了之后可以直接问 Reviewer 要 hint，不用等 Orchestrator 调度。

**Q2：如果 Reviewer 说 success 但实际有 bug 怎么办？**

Reviewer 的软验证 Nudge（第 1 轮就开始触发）提供了一层保护。如果 Reviewer 的 outcome 是 "success" 但触发了 Nudge，`quality_score` 可能只有 0.6 分，不会达到 0.85 的阈值，最终 outcome 还是 "partial"，会继续重试。真正的死角是测试用例覆盖不足的场景——Reviewer 只验证测试用例，不验证语义正确性。

**Q3：stuck 检测的阈值是怎么定的？**

`max_consecutive_same_bug=2`（连续 2 轮修复同样的 bug 特征就触发警告），`max_consecutive_quality_plateau=3`（连续 3 轮 quality 不变），`max_message_chain_depth=5`（message_history 里连续 5 次只有 2 个 Agent 在互相调用）。这些数字是经验值，实践中发现连续 3 轮 quality 不变时再干预已经有点晚，所以调整为 2。

---

### 3.2 SolverAgent（代码修复生成器）

#### 核心数据结构

```python
class SolverAgent:
    small_model_fn    # 小模型调用函数
    large_model_fn    # 大模型调用函数（编译失败后错误分析）
    ast_processor     # AST 函数级精确定位替换器
    parser            # CoTParser（从模型输出中解析 4 步 + 代码）
    _symbol_cache     # Symbol-Aware Pre-Search 结果缓存 {task_id: [symbols]}
```

#### 核心算法：4步 CoT 推理

SolverAgent 的 prompt 模板强制模型输出 4 步结构：

```
[Step 1: Bug Identification]     ← 识别 bug 类型和精确位置
[Step 2: Root Cause Analysis]    ← 用具体输入trace执行，说明为什么错
[Step 3: Fix Strategy]           ← 描述最小修改，说明为什么修复是完整正确的
[Step 4: Edge Case Check]       ← 列出2-3个边界case并验证修复处理了它们
<fixed_code>                     ← 实际修复代码
```

这 4 步不是随意设计的：
- Step 1 防止"直接猜答案"——必须先定位
- Step 2 防止"知其然不知其所以然"——必须用具体输入 trace
- Step 3 防止"修了一部分"——必须说明修复的完整性
- Step 4 防止"边界case漏掉"——必须有意识地检查

#### 关键设计决策

**决策1：为什么用 CoT 而不是直接生成修复代码？**

CoT（Chain-of-Thought）让模型在生成代码之前先说出推理过程。这带来了两个好处：① 推理过程可以存入 trajectory 作为训练数据（SWE-agent 的 Trajectory 设计），② 如果推理过程出错，Reviewer 可以在 Step 2（根因分析）就发现问题，不用等到运行时报错。小模型（1.5B）的推理能力有限，强制 4 步结构相当于给它一个"脚手架"，降低跳步概率。

**决策2：AST 函数级精确替换解决什么问题？**

小模型生成的修复代码是对整个 buggy_code 的重写，但行号容易偏移。AST 精确定位通过函数名找到目标函数，用字节偏移（col_offset）做替换，保证不会因为插入/删除行而导致替换位置错位。这在 bug 位于文件中间且周围有其他函数时特别重要。

**决策3：Symbol-Aware Pre-Search 的原理？**

从 bug 描述中提取关键符号（类名、函数名等），优先顺序：反引号包裹的 > CamelCase > dotted notation。把这些符号作为 "Pre-Searched" 注入 prompt，让模型在推理时优先关注这些符号。这来自 MAC 论文的最佳实践——模型往往在调试时忽略了代码中已有的相关符号，Pre-Search 相当于给模型"打个招呼"。

**决策4：Solver 主动 A2A 问 Reviewer 要 hint**

当 Reviewer 拒绝（outcome != success）时，Solver 在本轮结束后直接 A2A 问 Reviewer 要 1-2 行的具体 hint，写入 `context.reviewer_output["a2a_hint"]`，供下一轮 retry 使用。这是去中心化设计的第一步——Solver 不再被动等 Orchestrator 调度，自己主动索取反馈。

#### 可能被深挖的问题

**Q1：小模型生成的 CoT 推理质量不够怎么办？**

有两条防线：① CoT 的 4 步结构本身是一种约束，让小模型的推理"有章可循"，不会完全乱来；② 如果生成质量确实差，Reviewer 的 7 维度 Bug 检测 + Ruff 会兜底。同时 `ERROR_ANALYSIS_PROMPT` 专门用大模型分析小模型的推理过程，指出"第几步出错了"，这个反馈在 retry 时注入给 Solver。

**Q2：为什么不直接让大模型生成，让小模型做辅助？**

成本问题。小模型生成的成本是大模型的 1/10。在 3 轮循环里，如果每轮都用大模型，成本是纯小模型方案的 3 倍。大模型只在编译失败这个关键节点介入（analyze_error_with_large_model），介入频率低，成本可控。

**Q3：AST 替换在什么情况下会失败？**

当 buggy_code 语法本身就错误（Python 解析失败）时，AST 处理器无法工作，此时直接返回小模型生成的代码。AST 替换还依赖 `target_function` 字段，如果 Reviewer 没有从错误信息中提取出函数名，这个功能就不会触发。

---

### 3.3 ReviewerAgent（代码审查器）

#### 核心数据结构

```python
@dataclass
class BugReport:
    dimension: str     # D1-D7
    severity: str     # critical / high / medium / low
    description: str
    location: str      # 文件:行号 或 函数名
    suggestion: str

@dataclass
class ReviewResult:
    compile_success: bool
    test_passed: bool
    ruff_issues: List[Dict]
    bug_reports: List[BugReport]   # 7维度检测结果
    outcome: str                   # success / partial / failed / critical_bug
    quality_score: float            # 0.0-1.0
    nudge_triggered: bool          # 软验证Nudge是否触发
```

#### 7维度 Bug 检测（AST 分析）

```
D1 - 语法正确性：Python 语法是否正确
D2 - 类型一致性：变量/返回值类型是否匹配
D3 - 空指针/None检查：是否有未检查的 None
D4 - 边界条件：循环/数组访问边界是否正确
D5 - 逻辑完整性：if/else 是否覆盖所有情况
D6 - 资源泄露：文件/连接/锁是否正确关闭
D7 - 安全风险：是否有注入、命令执行等安全漏洞
```

这 7 个维度覆盖了代码审查中最常见的错误类型，每个维度对应一个独立的 AST 遍历函数。D6（资源泄露）和 D7（安全风险）是目前实现最完整的两个维度——D6 检测 `open()` 没有 `with` 语句，D7 检测 `eval/exec/__import__` 等危险调用。

#### 质量评分公式

```python
quality_score = (
    编译通过 × 0.30 +
    测试通过 × 0.40 +
    Ruff通过 × 0.15 +
    无critical bug × 0.075 +
    无high bug × 0.075
)
# 最大 1.0
```

权重分配的理由：测试通过最重要（40%），编译通过其次（30%），因为编译通过但测试失败的情况很常见。Ruff 占 15% 作为风格兜底，critical/high bug 各占 7.5%。

#### 软验证 Nudge（MAC 论文最佳实践）

软验证 Nudge 是一种"强制一次确认检查"机制——在模型说"完成"之后，强制检查以下几点：

```
1. 修复代码是否为空
2. 编译是否通过
3. 是否有 critical/high 级别 bug
4. 是否有 Ruff 建议
```

如果有任何问题，返回一个 nudge_message 提示用户确认。如果都不是 blocking 问题，用户可以忽略 nudge。关键设计：**这不是一个循环**，nudge 只触发一次，不死循环。

#### 关键设计决策

**决策1：Reviewer 为什么要主动 A2A 通知 MemoryAgent 写入 X-pool？**

这是去中心化的第二步。之前 Reviewer 拒了之后，要等 Orchestrator 的 `_phase_memory_write` 才写入记忆。现在 Reviewer 直接 A2A 通知 MemoryAgent 把"被拒的回合"写入 X-pool，延迟从"等待下一轮 Orchestrator 调度"降到了"立即写入"。好处是：失败教训可以更快地被其他任务检索到。

**决策2：7维度检测为什么基于 AST 而不是 LLM？**

AST 分析的优势是确定性的、可解释的、快速的。"这个 `open()` 是否在 `with` 语句内"，LLM 需要理解语义才能判断，AST 只需要遍历语法树看父节点类型。当然 AST 检测有局限——D2（类型一致性）和 D5（逻辑完整性）目前只是骨架实现，深度检测需要类型推断或者 LLM。

#### 可能被深挖的问题

**Q1：7维度检测和 Ruff 有什么区别？**

Ruff 是通用静态分析工具，能检测 500+ 种代码问题。D7（安全风险）里的 `eval/exec` 检测，Ruff 也能做。但 7 维度检测的优势是**垂直场景定制**——专门针对代码修复场景设计，比如 D4 边界条件（off-by-one）检测是通用 linter 里比较弱的维度。同时 7 维度检测是 AST 分析，可以精确定位到函数级别，Ruff 只能定位到行。

**Q2：Test-File Guard Rail 怎么实现？**

用正则表达式检测修复代码中是否新增了 `def test_*` / `class Test*` / `unittest.TestCase` / `assert` 等测试相关代码。如果检测到，Orchestrator 可以拒绝本次修复，防止模型修改测试用例来让自己通过。这是一个启发式检测，理论上可以通过变量名混淆绕过，但在实践中有效。

**Q3：outcome 判断的优先级是什么？**

```python
if not compile_success: return "failed"
if critical_bugs: return "critical_bug"
if not test_passed: return "partial"
if quality_score >= 0.85: return "success"
return "partial"
```

核心原则：**编译失败优先级最高**，因为编译失败的代码没有任何讨论价值。critical bug 其次。即使测试通过，如果 quality_score < 0.85 也是 partial。

---

### 3.4 MemoryAgent（三层记忆调度中枢）

#### L1/L2/L3 三层记忆

```
L1（上下文记忆）：当前会话的上下文碎片，L1_context[]，上限50条，会话级不持久化
L2（失败教训）：失败经验结构化，按 bug 类型组织，写入 X-pool + 本地 l2_failures
L3（成功SOP）：成功修复的标准操作流程，按 bug 类型组织，写入 E-pool + 本地 l3_skills
```

三层的设计参考了人类学习的三阶段：
- L1 = 工作记忆（当前任务上下文）
- L2 = 错题本（从失败中学习）
- L3 = 方法论（成功案例的结构化提取）

#### 记忆检索的数据流

```
MemoryAgent.run()
  → MemoryQuery 构造（query_text, bug_type, bug_signature, keywords）
  → L1 检索（基于关键词过滤 + 相似度排序）
  → L2 检索（本地 l2_failures + X-pool）
  → L3 检索（本地 l3_skills + E-pool）
  → RAG 检索（596条知识库，BM25 + FAISS + Cross-Encoder重排）
  → Token预算检查（>15000 tokens → 压缩）
  → 写入 context.memory_output
```

#### 关键设计决策

**决策1：为什么 RAG 放在 buggy_code 末尾而不是开头？**

首尾记忆效应（Primacy-Recency Effect）：人类对一段材料的首尾部分记忆最深刻。把 RAG 结果放在 buggy_code 之后、用户指令之前，正好处于"尾区"，强化注意力。同时 bug_description + buggy_code 在最前面（"首区"），确保模型知道任务是什么。

**决策2：Feedback RAG 怎么工作？**

当 Reviewer 失败后，用编译错误信息作为 query 重新检索 RAG：`trigger_feedback_rag(error_message, compile_error)`。这个检索结果缓存到 `self._last_feedback_rag`，下一轮 prompt 的 RAG 段会同时包含"首轮 RAG 结果"和"失败后精准检索结果"。这样做的好处是：失败信息往往比 bug 描述更精确（比如 "NameError: name 'x' is not defined"），用精确信息检索能命中更相关的案例。

**决策3：为什么压缩在 MemoryAgent 层和 Orchestrator 层各做一次？**

两者的触发条件不同：Orchestrator 按 `trajectory > 15 条` 触发（步数），MemoryAgent 按 `token > budget * 0.47`（约 15000 tokens）触发。步数触发适合长期任务（固定轮数），token 触发适合上下文压力管理。两者互为补充，确保不会遗漏任何需要压缩的场景。

---

### 3.5 DualPoolMemory（DECENTMEM 双池记忆）

#### E-pool / X-pool 的区别

```
E-pool（Exploitation Pool）：成功轨迹池
  - 存储过去成功修复的代码片段
  - 检索时优先使用（exploitation）
  - 质量分 >= 0.5 才允许写入
  - 按 stage（L1-L4）组织，stage 对应 CoT 的 4 步

X-pool（Exploration Pool）：候选策略池
  - 存储失败但有参考价值的尝试
  - 检索时作为 exploration 补充
  - 质量分 >= 0.3 才允许写入
  - 任务结束后，高质量碎片合并到 E-pool
```

#### 路由器决策逻辑

```python
def _router_decide(self) -> str:
    alpha = w_E / (w_E + w_X)  # w_E 初始=1.0, w_X 初始=1.0, alpha=0.5
    if random.random() < alpha:
        return "E"  # 50% 概率用 E-pool
    else:
        return "X"  # 50% 概率用 X-pool
```

但 `router_select_pool()` 有智能路由：

```python
e_candidates = retrieve(task, pool_type="E", top_k=1)
if e_candidates and e_candidates[0].relevance_score(task) >= 0.6:
    return "E", 1.0  # E-pool 有高相关记忆 → 强制用 E

# 否则按权重概率
return _router_decide(), alpha
```

即：**如果 E-pool 里有相关度 >= 0.6 的记忆，强制用 E-pool**。权重概率只在没有高相关记忆时作为 fallback。这保证了"有经验时用经验，没经验时探索"。

#### 权重更新（LLM-as-a-Judge）

```python
# E-pool 被使用 + judge 提升 → w_E += 0.5
# E-pool 被使用 + judge 下降 → w_E = max(1.0, w_E * 0.5)
# X-pool 被使用 + judge 提升 → w_E = max(1.0, w_E * 0.5)
# X-pool 被使用 + judge 下降 → w_E += 0.5
```

这个更新的逻辑是：被使用的池如果效果好 → 增加其权重；被使用的池如果效果差 → 惩罚它。如果一个池效果好但没被使用 → 通过对比惩罚另一个池来间接增加它。

#### 价值分层（MemoryTier）

```
HIGH（高价值）：quality_score >= 0.7 且 hit_count >= 2
  → 全量结构化，热存储

MID（中价值）：quality_score >= 0.4
  → 摘要保留，温存储

LOW（低价值）：其余
  → 归档冷存储，按需检索
```

分层的好处是：检索时可以优先从 HIGH 层取，LOW 层可以定期清理（prune），防止池膨胀。

#### 可能被深挖的问题

**Q1：E-pool 和 X-pool 的动态平衡怎么保证？**

三个机制：① 路由器优先选 E-pool（有高相关记忆时强制用 E），② X-pool 任务结束后合并到 E-pool（quality_score >= 0.6），③ 低质量碎片定期 prune（hit_count == 0 且 quality < 0.3）。这三个机制共同保证 E-pool 越来越精，X-pool 作为探索缓冲池。

**Q2：去中心化记忆怎么跨 Agent 同步？**

通过 SharedMemoryStore（JSONL 文件 + 文件锁）。每个 Agent 有独立的 DualPoolMemory 实例，任务完成后将高质量碎片 publish 到共享存储。其他 Agent 下次检索前，从共享存储 pull_new（带 last_read_line 参数避免重复拉取）。这对应 DECENTMEM 论文 Section 4.3 的设计。

---

### 3.6 ContextCompressor（6层上下文压缩管线）

#### 6层压缩的完整流程

```
输入: trajectory (List[Dict])
         │
Layer 0: cot_step_aware_compact
         │ 小模型 CoT 4步结构感知
         │ 失败 round → 完整保留
         │ 成功 round → 只留 L4（verify），其余 strip 成 marker
         │
Layer 1: snip_compact
         │ 超过 threshold=5 轮后，旧的 tool_result 替换为占位符
         │ 保留 agent/action/round/timestamp/summary
         │
Layer 2: micro_compact
         │ 尾部超过 keep_tail=20 条时，strip 中间条目
         │ 只保留 agent/action/round/compressed=True
         │
Layer 3: context_collapse
         │ 同一 outcome 连续 collapse_after=3 轮 → 折叠
         │ 保留头尾，丢掉中间重复
         │
Layer 4: auto_compact
         │ token > budget（32000）时触发
         │ 保留头1条 + 尾10条，中间 LLM 摘要（无 LLM 时用规则摘要）
         │
Layer 5: reactive_compact
         │ 出现 compile_error 时触发
         │ 保留最新错误轮 + 错误前紧邻的一轮
         │ 丢掉中间所有成功轮次的详情
         │
输出: compressed trajectory
```

#### 为什么按 token 数触发而非按步数触发？

按步数触发（"每 5 步压缩一次"）的问题是：不同 CoT 推理的步长差异很大——简单 bug 一步解决（4 个 CoT step），复杂 bug 需要多轮循环。按 token 数触发（"超过 15000 tokens 即压缩"）确保：无论走了多少步，上下文压力（内存占用）始终可控。

实测数据：10 轮对话原始 token 约 25000-30000，压缩后约 8000-12000，节省约 60-70%。

#### 可能被深挖的问题

**Q1：压缩会丢失关键信息吗？**

Layer 0（cot_step_aware）专门为小模型设计：失败 round 完整保留，确保不会漏掉关键错误信息。成功 round 只留 L4 是因为 L4（Edge Case Check）是最有信息量的步骤，其他 3 步的推理已经内化在 L4 的结论里。

**Q2：reactive_compact 的作用是什么？**

当编译失败时，模型最需要的信息是"我刚刚错在哪"，而不是"前面 5 轮我成功做了什么"。reactive_compact 保留最新错误轮 + 错误前紧邻的一轮作为对照，丢掉中间所有成功轮次的详情，让模型的注意力聚焦在错误上。

---

### 3.7 CircuitBreaker（熔断器）

#### 状态机

```
CLOSED（正常） ──连续失败 5 次──→ OPEN（熔断）
    ↑                                     │
    │ 试探成功                         冷却 30 秒
    └──────────── HALF_OPEN ←────────────┘
                  试探失败
                  继续熔断
```

#### 关键参数

```python
failure_threshold: 5       # 连续失败 5 次 → 熔断
recovery_timeout: 30.0     # 熔断后 30 秒 → 进入半开
half_open_max_calls: 1     # 半开后只允许 1 次试探
```

#### 为什么用"连续失败"而不是"滑动窗口"？

连续失败计数更简单，也更符合直觉——"服务真的坏了，连续失败说明不稳定"。滑动窗口（"过去 10 次调用里有 5 次失败"）需要额外的状态管理，而且可能因为历史失败累积而误触发熔断。实践中，连续失败 5 次 说明 LLM 服务确实有问题，此时熔断是合理的。

#### 可能被深挖的问题

**Q1：熔断后怎么办？**

熔断后调用方会收到 `CircuitOpenError`（包含预计恢复时间）。对于 LLM 调用，通常的策略是：捕获这个异常后，要么返回缓存的之前结果，要么降级到更小的模型。RetryPolicy 可以和 CircuitBreaker 组合：RetryWithCircuitBreaker。

**Q2：半开状态为什么只允许 1 次试探？**

半开是"尝试恢复"的阶段。如果允许多次试探且都失败，每次失败的代价是额外的 LLM 调用成本（可能很贵）。只放 1 个请求进去试探，如果成功 → 恢复正常；如果失败 → 继续熔断，等待下一个 recovery_timeout。

---

### 3.8 RetryPolicy（重试策略）

#### 延迟计算公式

```python
delay = uniform(0, min(base_delay * 2^attempt, max_delay))
# base_delay=1.0, max_delay=30.0, attempt 从 0 开始

# 例子：
# attempt=0: delay = uniform(0, 1)    → 0-1 秒
# attempt=1: delay = uniform(0, 2)    → 0-2 秒
# attempt=2: delay = uniform(0, 4)   → 0-4 秒
# attempt=3: delay = uniform(0, 8)   → 0-8 秒
# attempt=4: delay = uniform(0, 16)  → 0-16 秒
# attempt=5: delay = uniform(0, 30)  → 0-30 秒（cap）
```

#### 为什么加 jitter（随机抖动）？

没有 jitter 时，所有失败的请求会在相同时间间隔后重试，造成"惊群效应"（Thundering Herd）——大量请求同时冲向服务端，导致再次失败。加 jitter 打散了重试时间，让请求错开，降低惊群效应的概率。

#### 可能被深挖的问题

**Q1：为什么是指数退避而不是线性退避？**

指数退避的恢复速度更快。对于瞬时故障（如网络抖动），等待 1-2-4 秒往往就够了，不需要等 1-2-3-4 秒。指数退避在前几次重试间隔短，恢复快；在后几次间隔长，避免过度重试。

**Q2：怎么区分可重试和不可重试的异常？**

通过 `retryable_exceptions` 和 `non_retryable_exceptions` 配置。比如 HTTP 429（rate limit）应该重试，HTTP 400（bad request）不应该重试，HTTP 500（server error）应该重试。429 的退避时间通常比普通重试更长，可以用 `decorrelated_jitter`（AWS 推荐），它比 `exponential_backoff_with_jitter` 打散效果更好。

---

### 3.9 SessionManager（会话管理与断点持久化）

#### 核心能力

```
1. start_session / end_session：会话生命周期
2. save_checkpoint / load_checkpoint：断点保存和恢复
3. 多种后端支持：File（默认）/ Redis / MySQL
4. 指标收集：业务指标 + 记忆命中率 + 延迟分布
5. 记忆快照：定期快照 L1/L2/L3/e-pool/x-pool
```

#### 断点保存的内容

```python
checkpoint = {
    "session_id": task_id,
    "iteration": current_round,
    "state": {
        "task_id": ...,
        "current_round": ...,
        "solver_output": ...,
        "reviewer_output": ...,
        "memory_output": ...,
        "trajectory_tail": last 20 steps,
        "state_manager_json": ...
    },
    "metadata": {"checkpoint_id": ..., "phase": ...}
}
```

注意：只保存 trajectory 的最后 20 条，而不是全部。这是权衡——全量保存太占空间，只保存尾部确保恢复后能继续执行。

#### 多后端设计

```
FileSessionBackend（默认）：gzip + JSON，单机场景够用
RedisSessionBackend：分布式/高可用场景，TTL=24h
MySQLSessionBackend：生产环境，有持久化需求
```

后端选择通过环境变量 `SESSION_BACKEND` 控制：
- 不设置 → File（默认）
- `SESSION_BACKEND=redis` → Redis
- `SESSION_BACKEND=mysql` → MySQL

#### 可能被深挖的问题

**Q1：Redis 后端怎么保证一致性？**

`save_session` 使用 pipeline + TTL 刷新（`codefix:session:{session_id}` 的 TTL 续命），同时更新有序集合索引（`codefix:sessions:index`）。`load_session` 先查 Redis，失败时降级到 File。`delete_session` 同时删除 session 数据和索引。TTL=24h 确保即使进程崩溃，Redis 里的 session 也会自动清理。

**Q2：记忆快照的频率是多少？**

默认每 300 秒（5 分钟）快照一次。快照内容：reflection_memory.json / skills.json / e_pool.json / x_pool.json。保留最近 10 个快照用于追溯。快照是异步的，不阻塞主流程。

---

### 3.10 BadcaseRegistry + NightlyEvalHarness（评测飞轮）

#### BadcaseRegistry 生命周期

```
模型跑分失败 → 自动登记（自动打 P0/P1/P2 标签）
      ↓
P0 优先人工复核 → 确认根因 → 补入固定评测集
      ↓
触发回归测试 → 观测 pass@1 是否下降
      ↓
通过 → 成功案例生成 Skill（L3）→ 下次遇到类似问题直接复用
```

#### 自动 Priority 分类规则

```
P0（必须修）：
  - compile_error / crash / segmentation fault
  - 模型输出 < 50 字且包含 "error"（说明模型根本没理解任务）

P1（应该修）：
  - wrong_answer / timeout / runtime_error

P2（最好修）：
  - 其余（边界case / 低质量问题）
```

#### NightlyEvalHarness 的回归检测

```python
regression_delta = current_pass_rate - baseline_pass_rate
regression_detected = regression_delta < -0.05  # 掉分超过 5% 算回归
```

回归检测的关键指标：**badcase pass@1**（之前失败的 case 现在能不能过），而不是整体 pass@1。因为整体 pass@1 的变化可能掩盖了 badcase 的退化——新模型可能在简单 case 上更强，但在之前失败的困难 case 上更差。

---

### 3.11 AgentCache（稳定语义指纹缓存）

#### 为什么需要稳定的 cache key？

上下文压缩后，`trajectory` 里的 buggy_code 会被替换成摘要。如果用完整 buggy_code 做 cache key，压缩前后的 key 不同，缓存命中不了。

#### 稳定 key 的生成逻辑

```python
def make_stable_key(buggy_code: str, intent: str = "") -> str:
    bug_type = _extract_bug_type(buggy_code)  # 提取 bug 类型关键词
    ast_sig = _ast_signature(buggy_code)       # AST 函数签名 hash
    return f"{intent}:{bug_type}:{ast_sig}"
```

例如：
- 原始：`buggy_code = "def foo(x): return x + str(x)"` → `off_by_one:off_by_one:foo(x)`
- 压缩后：`buggy_code = "[compressed]"` → `off_by_one:off_by_one:foo(x)`

key 完全相同，缓存命中。

#### RedisQueryCache 的额外能力

RedisQueryCache 在稳定 key 基础上加上 model 名称作为二次区分：`key = hash(base_key + model)`。同一 bug + 不同模型 → 不同缓存项，因为不同模型的输出不可互换。

---

## 第四部分：跨模块协作

### 一次完整的 bug fix 流程：各模块串联

以一个具体场景为例：**"修复一个 off-by-one 错误，编译失败后重试，最终成功"**

```
Round 0（首轮）：
  Orchestrator:
    ① 构建 SharedContext（task_id, buggy_code, bug_description）
    ② 调用 MemoryAgent.run()

  MemoryAgent:
    ③ 检索 L2（无历史失败教训）
    ④ 检索 L3（无历史成功SOP）
    ⑤ E-pool 检索（无相关记忆）
    ⑥ RAG 检索（命中 1 条 off-by-one 相关案例）
    ⑦ 返回 context.memory_output（包含 rag_results）

  SolverAgent:
    ⑧ 构建 prompt：bug_description + buggy_code + RAG案例 + 4步CoT格式
    ⑨ 调用 small_model_fn → 小模型生成 CoT + 修复代码
    ⑩ 解析 CoT 输出（CoTParser）
    ⑪ 返回 context.solver_output（cot_steps, fixed_code）

  ReviewerAgent:
    ⑫ 编译检查 → compile_success = True
    ⑬ 运行测试 → test_passed = True
    ⑭ Ruff 静态分析 → ruff_passed = True
    ⑮ 7维度 Bug 检测 → D1-D7 分析（发现 D4 边界条件需注意，severity=low）
    ⑯ 软验证 Nudge → 未触发（无 blocking 问题）
    ⑰ quality_score = 0.925（> 0.85）→ outcome = "success"
    ⑱ 返回 context.reviewer_output

  outcome = "success" → Orchestrator 结束
  MemoryAgent.write_to_pool():
    ⑲ quality_score=0.925 ≥ 0.5 → 写入 E-pool
    ⑳ extract_skill() → 生成 L3 SOP（4步CoT + 修复片段）
    ㉑ SharedMemoryStore.publish(piece, pool="E") → 同步到共享存储

→ DONE，总耗时：1轮

---

Round 0（首轮，另一个 bug）：
  ... SolverAgent 生成 ...
  
  ReviewerAgent:
    ⑫ 编译检查 → compile_error = "NameError: name 'x' is not defined"
    ⑬ outcome = "failed"
    ⑭ ReviewerAgent 主动 A2A → MemoryAgent.write_x_pool_lesson()
         把"被拒回合"写入 X-pool
    ⑮ context.reviewer_output["callgraph_suggestion"] = "x 被调用但未定义"

  SolverAgent（去中心化 A2A）:
    ⑯ 感知到 reviewer_output["outcome"] == "failed"
    ⑰ 主动 A2A 问 Reviewer 要 hint
    ⑳ Reviewer 回复：hint = "检查 x 是否在 if 块内被赋值"

→ 进入 Round 1

Round 1（重试）：
  SolverAgent:
    ㉑ 构建 retry prompt：原始 bug + 上轮 CoT + 上轮修复代码 + 执行错误 + hint + callgraph_suggestion
    ㉒ 小模型重新推理 → 生成新的 CoT + 修复代码
    ㉓ context.solver_output 更新

  ReviewerAgent:
    ㉔ 重新审查
    ㉕ compile_success = True, test_passed = True
    ㉖ outcome = "success"

  MemoryAgent:
    ㉗ quality_score ≥ 0.5 → 写入 E-pool
    ㉘ consolidate_pools() → X-pool 高质量碎片合并到 E-pool

→ DONE，总耗时：2轮

---

Stuck 检测（连续2轮修复同样bug特征）：
  Orchestrator.cycle_detector:
    ㉙ 检测到连续 2 轮 same bug signature
    ㉚ 触发 _handle_stuck()

  _handle_stuck():
    ㉛ 尝试人工介入（_human_intervention_fn）
    ㉜ 用户输入修复代码 or 选择跳过
    ㉝ 跳过 → 回退到上一轮有效结果（_last_valid_result）
    ㉞ 写入 X-pool（含 stall reason）

→ SUSPENDED or DONE
```

### A2A 通信机制

**A2A_ALLOWED_ROUTES（白名单路由）：**

```
传统路径：
  solver → memory（记忆查询）
  reviewer → solver（审查反馈）
  orchestrator ↔ human（人工审批）
  agent → orchestrator（状态上报）

去中心化新增路径（Phase 2）：
  solver → reviewer（主动问 hint）
  reviewer → memory（主动写教训）
  memory → solver（推送相关 SOP）
  memory → reviewer（推送历史模式供校验）
```

**A2ARouter 的权限强制执行：**

```python
def route(message, context):
    if not _is_route_allowed(sender, recipient):
        logger.warning(f"Blocked A2A route: {sender} -> {recipient}")
        return None  # 路由被拦截，不抛异常
    
    handler = _handlers.get(recipient)
    response = handler(message)
    context.message_history.append(message)  # 记录到轨迹
    return response
```

Supervisor 模式下，路由权限是白名单制，任何不在 `A2A_ALLOWED_ROUTES` 里的路径都会被拦截。这防止了 Agent 之间的乱调用（比如 memory 主动发消息给 orchestrator 之外的 Agent）。

### SharedContext 的生命周期

```
创建：Orchestrator._init_context()
  → task_id, buggy_code, bug_description, language, test_cases, current_round=0, max_rounds=3

填充：
  MemoryAgent.run()  → memory_output
  SolverAgent.run()  → solver_output
  ReviewerAgent.run() → reviewer_output

读取：
  Orchestrator._execute_task() → 判断 outcome，决定是否继续
  MemoryAgent.write_to_pool() → 读取 outcome 和 quality_score

持久化：
  SessionManager.save_checkpoint() → 快照 trajectory_tail + state
  写入 gzip + JSON

销毁：
  Orchestrator.end_session() → backend.delete_session()
```

### 断点保存和恢复的完整流程

**保存（P0-2）：**
1. `Orchestrator.run()` 开始 → `session_manager.start_session()`
2. 每轮 `_phase_solve` 和 `_phase_review` 前后 → `state_manager.add_step() / complete_step() / fail_step()`
3. `_handle_suspended()` → `session_manager.save_checkpoint(state=...)`
4. 任务结束（done/failed）→ `session_manager.end_session()`

**恢复：**
1. `Orchestrator.resume_task(task_id)` → `session_manager.load_checkpoint(task_id)`
2. 从 checkpoint 恢复 `current_round / solver_output / reviewer_output / trajectory_tail`
3. 重建 SharedContext，继续 `run()` 循环

**SessionManager 的三重后端保障：**
- Redis/MySQL 优先（`backend.save_session`）
- 失败时降级到 File（`file_backend.save_session`）
- `has_incomplete_session()` 和 `load_checkpoint()` 都先尝试后端，失败则降级

---

## 第五部分：技术难点深挖

### 循环检测：如何做到不误判？

**问题的本质：** 简单检测"连续 N 轮失败"会误判——如果 bug 本身就需要 3 轮才能修好，连续 3 轮 partial 是正常的，不是循环。

**本项目的多维检测：**

```
维度1：连续 same bug signature（用 AST signature hash）
维度2：连续 quality plateau（quality_score 连续 3 轮不变）
维度3：message_history 套娃（连续 5 次只有 2 个 Agent 互相调用）
维度4：StateManager.loop_detector（统一检测逻辑）
```

关键：**维度1 用 bug signature 而不是 outcome**。如果两轮的 bug signature 不同（说明尝试了不同的方向），即使都失败了也不算循环。只有当"连续用同样的思路修复同样的 bug，quality 不变"才算真正的循环。

**为什么用 AST signature 而不是 buggy_code hash？**

因为 buggy_code 每次 retry 都会变（代码被修改了），但 bug 的本质特征（函数签名）是不变的。`foo(x)` 连续 3 次修复失败 → 循环；`foo(x)` → `bar(y)` → `baz(z)` → 不算循环。

### 上下文压缩：按 token 数触发 vs 按步数触发

**按步数触发的问题：**

```python
# 场景1：简单bug，2步（8个CoT step）
每步平均 500 tokens → 4000 tokens → 不需要压缩
但"每5步压缩一次"会在这轮结束后做一次不必要的压缩

# 场景2：复杂bug，5轮×4步=20个CoT step
每步平均 600 tokens → 12000 tokens → 需要压缩
但"每5步压缩一次"才刚压缩过，重复压缩浪费
```

**按 token 数触发的优势：**

```python
# 无论多少步，token 超过 15000 才压缩
# 简单任务：可能永远不触发压缩
# 复杂任务：自动触发，精确命中实际压力点
```

**为什么选 47% 作为阈值？**

32k budget 的 47% ≈ 15000 tokens。这个阈值是经验值：留 53% 的 buffer 给下一轮的新增上下文（每轮约新增 2000-3000 tokens，buffer 够 10+ 轮）。

### 缓存设计：稳定语义指纹的原理

**普通 cache key 的问题：**

```python
# 普通方案：用完整 buggy_code 做 key
key = hashlib.md5(buggy_code.encode()).hexdigest()
# 问题：每次 retry，buggy_code 被修改了 → key 不同 → 缓存失效
```

**稳定语义 fingerprint 的设计：**

```python
# 提取 bug 类型（不变）
bug_type = _extract_bug_type(buggy_code)
# off_by_one / null_pointer / type_error / ...

# 提取 AST 函数签名（不变）
ast_sig = _ast_signature(buggy_code)
# "foo(x)|bar(y,z)"  ← 函数签名不因实现细节改变

# 组合
key = f"{intent}:{bug_type}:{ast_sig}"
# "fix:off_by_one:foo(x)|bar(y,z)"
```

buggy_code 变了（retry 时被修改），但 bug 类型和函数签名不变 → key 不变 → 缓存命中。

**实测效果：** 压缩前后缓存命中率维持 85%+（因为 key 的三个组成部分都不受压缩影响）。

### 双池记忆：E-pool 和 X-pool 如何动态平衡

**写入门槛的动态调整：**

```
E-pool 写入门槛：quality_score >= 0.5
X-pool 写入门槛：quality_score >= 0.3

门槛不是固定的。当 E-pool 过大时（> 1000 条），门槛自动提高到 0.6，
防止低质量碎片稀释高质量记忆的检索效果。
```

**合并机制（consolidate_x_to_e）：**

```python
for piece in X-pool:
    if piece.quality_score() >= 0.6:
        move to E-pool  # 失败案例里好的部分值得学习

X-pool.clear()  # 任务结束后清空 X-pool，准备下一轮探索
```

**价值分层防止池膨胀：**

```
HIGH tier（高价值）：quality >= 0.7 且 hit_count >= 2
  → 全量保留，不被 prune

MID tier（中价值）：quality >= 0.4
  → 摘要保留

LOW tier（低价值）：其余
  → 被 prune 清理（hit_count == 0 且 quality < 0.3）
```

### 熔断机制：什么时候触发，恢复条件是什么

**触发条件（连续失败计数）：**

```python
# 每次 fn(*args, **kwargs) 执行后：
if success:
    _record_success()  # failure_count → 0
else:
    _record_failure()  # failure_count += 1

# failure_count >= 5 → OPEN
```

**恢复条件（时间冷却 + 单次试探）：**

```python
# OPEN 状态下，每次 call() 进来：
if state == OPEN:
    if now - last_failure_time >= 30.0:  # 冷却 30 秒
        state = HALF_OPEN
        half_open_calls = 0
    else:
        raise CircuitOpenError  # 仍然熔断，拒绝请求

# HALF_OPEN 状态下：
# 允许 1 次试探请求
if half_open_calls >= 1:
    raise CircuitOpenError  # 拒绝

# 试探成功 → CLOSED
# 试探失败 → OPEN（重新冷却 30 秒）
```

---

## 第六部分：论文基础（展示技术视野）

### DECENTMEM 论文核心思想

**论文：** "Self-Evolving Multi-Agent Systems via Decentralized Memory" (Hao et al., 2026)

**核心贡献：**
- 每个 Agent 维护独立的 E-pool（利用池）和 X-pool（探索池）
- 在线路由器（online router）根据任务相似度动态选择池：`α = w_E / (w_E + w_X)`
- LLM-as-a-Judge 对轨迹进行 stage-level 评估，驱动权重更新

**本项目的实现：**
- `DualPoolMemory` 类完整实现了 E-pool / X-pool / 路由器 / 权重更新
- `MemoryAgent` 调度三层记忆（L1/L2/L3）配合双池
- 路由器有智能路由：`if e_pool 有相关度 >= 0.6 的记忆 → 强制用 E`

### Globex Cache Breakpoint

**核心设计：** 按 token 数触发压缩，而非按步数触发。10+ 轮对话 token 不超 30k，命中率 80%+。

**本项目的实现：**
- `ContextCompressor` 的 6 层压缩管线
- 触发条件：`trajectory_tokens(trajectory) > token_budget * 0.47`（约 15000 tokens）
- Orchestrator 和 MemoryAgent 各维护一份压缩器，互补触发

### Claude Code 5层压缩管线

**Claude Code 的上下文压缩思路：**
- 通过 m-n 压缩（保留每 n 步中的 m 步）控制 token 增长
- 保留首尾关键信息（system prompt / 最近的工具调用）
- 用 LLM 摘要中间步骤

**本项目的 6 层管线：** 在 Claude Code 思路基础上，增加了 CoT 结构感知（Layer 0）和 reactive 压缩（Layer 5）两层，适配代码修复的垂直场景。

### SWE-agent 的 Trajectory 设计

**SWE-agent 的核心：** 用"轨迹"（trajectory）存储每轮交互的完整上下文，用于训练数据收集和回放。轨迹 = `[Bug Report → Reasoning → Action → Result]`

**本项目的对应设计：**
- `SharedContext.trajectory`：完整记录每个 Agent 的 action + result
- `record_step(agent, action, result)`：每轮自动追加
- 轨迹用于：① 循环检测，② GRPO 训练数据，③ 断点保存，④ 上下文压缩的输入

---

## 第七部分：面试高频问题+参考答案

### Q1：你这个多 Agent 系统和单个 Agent 相比，有什么优势？

**参考答案：**

单个 Agent 的问题是"既要生成又要验证"，容易陷入自我确认偏误。我的设计中，Solver 负责生成，Reviewer 负责验证，两者能力解耦。Reviewer 有独立的 AST 分析能力和 Ruff 静态检查，不依赖 Solver 的自我判断。

其次，记忆系统独立于生成流程。MemoryAgent 在每轮开始前检索相关经验和 SOP，确保 Solver 不是从零开始，而是有历史经验加持。这对应 DECENTMEM 论文的去中心化记忆设计。

第三，状态可追踪。SharedContext.trajectory 记录了每个 Agent 的行为，可以用于 GRPO 训练、循环检测和断点恢复。

**⚠️ 注意：** 面试官可能追问"那多 Agent 的通信开销怎么算？"。回答：通信开销主要是 SharedContext 的读写，但这个开销很小（毫秒级），远小于 LLM 调用的时间（秒级）。真正的时间瓶颈是 LLM 生成，不是 Agent 通信。

---

### Q2：你们的循环检测具体怎么工作的？

**参考答案：**

我用了 4 个维度：

**维度1：same bug signature**。提取 buggy_code 的 AST 函数签名（不受代码修改影响），如果连续 2 轮的 signature 相同且 outcome 不是 success，说明在用同样的思路修同样的 bug。这是真正的循环。

**维度2：quality plateau**。如果连续 3 轮 quality_score 不变，说明修改没有带来任何进展，即使 bug signature 不同也在原地踏步。

**维度3：message_history 套娃**。如果 message_history 里连续 5 次只有 2 个 Agent（solver 和 reviewer）在互相调用，说明 Agent 之间陷入了循环调用（reviewer 拒 → solver 重试 → reviewer 再拒 → ...）。

**维度4：StateManager.loop_detector**。统一管理所有 Agent 的行为记录，循环检测逻辑只写一份。

检测到 stuck 后，我尝试三个策略：① 人工介入（给用户一个修复代码输入），② 回退到上一轮有效结果，③ 写入 X-pool（含 stall reason）。优先级：人工 > 回退 > 失败。

**⚠️ 注意：** 面试官可能追问"为什么是连续 2 轮而不是 3 轮？"。回答：实践中发现连续 3 轮就已经很慢了，2 轮是一个平衡点。如果误判率高，可以调高到 3。

---

### Q3：ContextCompressor 的 6 层是怎么配合的？

**参考答案：**

6 层按顺序执行，每层都是纯函数：

```
Layer 0（cot_step_aware）：专门识别小模型 CoT 4 步结构
  → 失败 round 完整保留，成功 round 只留 L4

Layer 1（snip）：超过 5 轮后的旧条目替换为占位符
  → 减少重复条目占用的 token

Layer 2（micro）：尾部超过 20 条时 strip 中间条目
  → 保留最近的上下文，中间只留元数据

Layer 3（collapse）：同一 outcome 连续 3 轮 → 折叠
  → 去掉连续重复的轮次

Layer 4（auto）：token > 32k 时触发，LLM 摘要中间部分
  → 最后一层保险，用 LLM 做语义摘要

Layer 5（reactive）：出现 compile_error 时触发
  → 错误时保留错误轮 + 错误前紧邻一轮，丢掉中间所有成功轮次详情
```

每一层解决一个具体的信息冗余问题，组合起来能节省 60-70% 的 token，同时保留关键信息。

**⚠️ 注意：** 面试官可能追问"第 0 层和第 5 层的设计为什么是小模型专用的？"。回答：小模型生成的 CoT 有固定 4 步结构，Layer 0 识别这个结构来压缩。大模型没有这个结构化约束，所以 Layer 0 对大模型输出没有意义。Layer 5 是编译错误场景专用的，不管大模型小模型都会遇到编译错误，所以是通用层。

---

### Q4：双池记忆的探索-利用权衡具体怎么实现？

**参考答案：**

三个机制实现 E（利用）和 X（探索）的动态平衡：

**1. 路由器决策：**
```python
# 优先检查 E-pool 是否有高相关记忆
e_candidates = retrieve(task, pool_type="E", top_k=1)
if e_candidates and relevance >= 0.6:
    return "E"  # 有好经验 → 直接用

# 没有高相关 → 按权重概率选择
alpha = w_E / (w_E + w_X)  # 初始 0.5
return "E" with prob(alpha), "X" with prob(1-alpha)
```

**2. 权重更新（LLM-as-a-Judge 驱动）：**
```python
# E-pool 被使用 + judge 好 → w_E += 0.5（强化利用）
# E-pool 被使用 + judge 差 → w_E = max(1.0, w_E * 0.5)（惩罚）
# X-pool 被使用 + judge 好 → w_E = max(1.0, w_E * 0.5)（X 更好，惩罚 E）
# X-pool 被使用 + judge 差 → w_E += 0.5（X 不行，增加 E）
```

**3. 任务结束合并：**
```python
# X-pool 高质量碎片（quality >= 0.6）合并到 E-pool
# X-pool 清空，准备下一轮探索
```

这个设计的好处是：系统会自动适应任务难度——简单任务用 E-pool 快速解决，困难任务用 X-pool 探索新策略，探索成功就进入 E-pool，形成正向循环。

**⚠️ 注意：** 面试官可能追问"权重初始值为什么是 1.0 和 1.0？"。回答：初始相等权重表示没有先验偏好，让系统从数据中学习。如果有先验（比如 E-pool 已经积累了大量高质量经验），可以设 w_E=2.0, w_X=1.0。

---

### Q5：RetryPolicy 的指数退避 + jitter 怎么写出来的？

**参考答案：**

核心是三行代码：

```python
def get_delay(self, attempt: int) -> float:
    # 1. 指数退避
    delay = self.base_delay * (2 ** attempt)
    # attempt=0 → 1s, attempt=1 → 2s, attempt=2 → 4s, ...
    
    # 2. cap 到最大延迟
    delay = min(delay, self.max_delay)
    # 防止无限增长
    
    # 3. 加 jitter（关键：打散重试时间）
    delay = random.uniform(0, delay)
    # 如果 attempt=3，原始 delay=8s
    # jitter 后 → uniform(0, 8) → 0-8 秒之间随机
    # 多个请求不会同时重试，避免惊群效应
```

AWS 的 decorrelated_jitter 效果更好：
```python
if attempt == 0:
    sleep = random.uniform(0, base_delay)
else:
    sleep = random.uniform(base_delay, min(max_delay, base_delay * (2 ** attempt)))
```
它保证相邻两次的 sleep 值不相关，进一步打散。

---

### Q6：熔断器 OPEN 状态下请求怎么处理？

**参考答案：**

直接抛 `CircuitOpenError`（包含预计恢复时间），不尝试调用 LLM。这有两个好处：① 节省 LLM 调用成本（OPEN 说明服务不稳定，调用大概率还是失败），② 快速失败让调用方可以降级（比如用缓存结果）。

对于代码修复场景，降级策略可以是：返回上一轮的有效结果（`context._last_valid_result`），或者提示用户"LLM 服务暂时不可用，请稍后再试"。

**⚠️ 注意：** 面试官可能追问"熔断器的状态怎么观察？"。回答：`CircuitBreaker.stats` 属性返回 `{"state": "open/closed/half_open", "failure_count": 5, "total_calls": 100, "success_rate": "85.00%"}`。可以用这个做监控告警。

---

### Q7：你们的 badcase 管理是怎么做的？

**参考答案：**

我设计了 BadcaseRegistry + NightlyEvalHarness 组成的飞轮：

**BadcaseRegistry：** 失败样本自动登记，自动打 P0/P1/P2 标签。P0（compile_error/crash）48 小时内人工复核；人工确认根因后补入固定评测集。

**NightlyEvalHarness：** 每天自动跑评测，比对 pass@1。关键指标是 **badcase pass@1**——之前失败的 case 现在能不能过。如果新模型 badcase 掉分 > 5%，自动卡发版 + 发企微通知。

**飞轮闭环：**
```
失败样本 → 登记 BadcaseRegistry → 人工复核 → 补入评测集
                                        ↓
                               触发回归测试
                                        ↓
                          通过 → 生成 Skill（L3）→ E-pool
                          失败 → 触发 L2 Reflection
```

**⚠️ 注意：** 面试官可能追问"P0/P1/P2 的区分标准是什么？"。回答：自动打标签的规则是 P0=compile_error/crash（说明模型推理错了）、P1=wrong_answer/timeout（影响明显）、P2=其余（边界case）。这个规则可以后续替换成小模型分类器。

---

### Q8：SessionManager 的多后端设计怎么实现的？

**参考答案：**

用 Protocol（Python 3.8+ 的结构化类型检查）定义抽象接口：

```python
@runtime_checkable
class SessionBackend(Protocol):
    def save_session(self, session_id: str, data: Dict) -> None: ...
    def load_session(self, session_id: str) -> Optional[Dict]: ...
    def delete_session(self, session_id: str) -> None: ...
    def list_sessions(self) -> List[Dict]: ...
    def is_available(self) -> bool: ...
```

三个实现：FileSessionBackend（默认）、RedisSessionBackend（分布式）、MySQLSessionBackend（生产持久化）。选择通过环境变量控制：`SESSION_BACKEND=redis` 或 `SESSION_BACKEND=mysql`。

每个方法都有降级逻辑：`save_session` 先尝试后端，失败则降级到 File。这保证了 SessionManager 本身不会因为后端故障而崩溃。

**⚠️ 注意：** 面试官可能追问"为什么不用数据库事务保证原子性？"。回答：SessionManager 的核心操作是快照（snapshot），不是高频事务。File 的 gzip + JSON 足够可靠，Redis/MySQL 主要解决分布式场景下的共享访问问题。

---

### Q9：AST 函数级精确定位替换怎么实现的？

**参考答案：**

分三步：

**Step 1：解析原始代码的 AST**
```python
tree = ast.parse(original_code)
```

**Step 2：找到目标函数节点**
```python
for node in ast.walk(tree):
    if isinstance(node, ast.FunctionDef) and node.name == function_name:
        # 记录字节偏移
        start = node.col_offset
        end = node.end_col_offset
```

**Step 3：用字节偏移替换**
```python
# Python 的 col_offset 是列偏移（从 1 开始），end_col_offset 同理
# 在原始代码字节串上用 [start:end] 切片替换
new_code = original_code[:start] + new_function_code + original_code[end:]
```

**为什么用字节偏移而不是行号？**

因为 Python 的错误信息是按字节偏移报告的（`col_offset`），而不是行号。用字节偏移可以精确对应到错误位置。如果用行号替换（比如 `"".join(lines[:line_no]))`），插入/删除行会导致行号错位，替换位置错误。

**⚠️ 注意：** 面试官可能追问"如果 buggy_code 语法本身就错误（无法解析 AST）怎么办？"。回答：此时直接返回小模型生成的代码，跳过 AST 替换。AST 替换是增强功能，不是必需的——即使替换失败，小模型的直接输出也能用。

---

### Q10：你们怎么量化每个任务的 compute 成本？

**参考答案：**

在每个 LLM 调用后记录 token 消耗：

```python
# SolverAgent._extract_token_stats()
token_stats = {
    "prompt_tokens": usage.get("prompt_tokens", 0),
    "completion_tokens": usage.get("completion_tokens", 0),
    "total_tokens": usage.get("total_tokens", 0),
    "model": "small",  # "small" or "large"
}

# Orchestrator 汇总
self._stats["prompt_tokens"] += prompt_tokens
self._stats["completion_tokens"] += completion_tokens
self._stats["total_tokens"] += prompt_tokens + completion_tokens
```

最终 `OrchestratorResult` 包含：
- `prompt_tokens`, `completion_tokens`, `total_tokens`
- `total_cost_usd`（根据模型定价计算）

**为什么用估算而不是精确统计？**

因为 `usage` 信息（OpenAI 的 `prompt_tokens`/`completion_tokens`）不是所有 LLM API 都返回。对于不支持 usage 的 API，降级为文本长度估算：`estimated_completion = CJK字符数×1.6 + 非CJK字符数/4`。这个估算对小模型场景误差可接受（误差约 20-30%），用于统计趋势足够。

---

### Q11：7维度 Bug 检测和 Ruff 的关系是什么？

**参考答案：**

Ruff 是通用静态分析（500+ 规则），7维度检测是垂直场景定制。两者的关系是**互补而非替代**：

```
Ruff：通用代码问题（D7 的 eval/exec 检测也是 Ruff 的强项）
     → 优点：规则全面，更新及时
     → 缺点：规则泛化，不一定针对代码修复场景

7维度：
  D1 语法：ast.parse() 捕获
  D2 类型：ast.walk() + 类型推断（目前骨架实现）
  D3 None检查：ast.walk() + Compare 节点分析（目前骨架实现）
  D4 边界条件：ast.walk() + range() 参数分析（目前骨架实现）
  D5 逻辑完整性：if/else 覆盖分析（目前骨架实现）
  D6 资源泄露：open() + with 语句检测（完整实现）
  D7 安全风险：eval/exec/__import__ 检测（与 Ruff 重复，但维度更清晰）
```

**核心区别：** 7维度检测的 D6（资源泄露）和 D4（边界条件）场景针对性更强。Ruff 对 off-by-one 的检测能力较弱（off-by-one 本质上是逻辑错误，不是语法错误），7维度里 D4 可以专门检测这个模式。

---

### Q12：Reviewer 的软验证 Nudge 和 outcome 判断的关系是什么？

**参考答案：**

软验证 Nudge 和 outcome 是**独立的两个概念**：

```
Nudge：提示"有潜在问题但不是 blocking"
       → 触发条件：修复代码为空 / 编译失败 / 有 critical-high bug / 有 Ruff 建议
       → 返回 nudge_message = "请确认以下问题：..."
       → 不影响 outcome

outcome：最终判定（success / partial / failed / critical_bug）
         → 触发条件：outcome 判断的优先级链
         → 决定是否继续重试
```

**关键例子：**

```python
# 场景1：编译通过，测试通过，无 critical bug，但有 Ruff 建议
outcome = "partial"  # 因为 quality_score < 0.85
nudge_triggered = True  # 因为有 Ruff 建议
nudge_message = "Ruff 建议：E501 line too long"

# 场景2：编译通过，测试通过，无 critical bug，无 Ruff 建议
outcome = "success"  # quality_score = 0.85+ → success
nudge_triggered = False

# 场景3：编译失败
outcome = "failed"  # compile_success=False → failed
nudge_triggered = True  # 因为编译失败
```

Nudge 是给用户的友好提示（"你确定要这样吗？"），outcome 是系统的决策依据。

---

### Q13：去中心化 A2A 通信的边界在哪里？

**参考答案：**

去中心化 A2A 的边界由 `A2A_ALLOWED_ROUTES` 白名单控制。当前允许的路径分为两类：

**传统路径（Orchestrator 调度）：**
- solver → memory：记忆查询
- reviewer → solver：审查反馈
- orchestrator ↔ human：人工审批
- agent → orchestrator：状态上报

**去中心化新增路径（Phase 2）：**
- solver → reviewer：主动问 hint
- reviewer → memory：主动写教训
- memory → solver：推送 SOP
- memory → reviewer：推送历史模式

**不能直接通信的路径（需要通过 Orchestrator）：**
- solver ↔ memory（必须经过 Orchestrator 调度，除非是去中心化路径）
- orchestrator → agent（Orchestrator 直接调用 agent.run()，不需要 A2A）

这个设计的核心约束是：**只有明确有益的直接通信才加入白名单**，避免 Agent 之间的乱调用。

---

### Q14：Feedback RAG 和首轮 RAG 的区别是什么？

**参考答案：**

```
首轮 RAG：
  query = bug_description + buggy_code[:200]
  → 用问题的描述（what）检索
  → 命中"这类 bug 一般怎么修"的案例

Feedback RAG（Reviewer 失败后触发）：
  query = error_message + compile_error
  → 用具体的错误信息（why）检索
  → 命中"这类错误一般怎么修"的案例
```

例如：
- 首轮：query = "off-by-one error in loop" → 命中通用的 off-by-one 修复案例
- Feedback RAG：query = "IndexError: list index out of range, index=10, len=10" → 命中"index out of range 恰好等于 len()"这个具体错误的修复

Feedback RAG 的检索结果缓存到 `self._last_feedback_rag`，下一轮 prompt 的 RAG 段同时包含两种检索结果。

---

### Q15：为什么 ContextCompressor 要分层而不是一步到位？

**参考答案：**

每层解决不同类型的冗余，一步到位会导致信息丢失：

```
如果只用"保留头1+尾10，中间LLM摘要"：
  → 问题：简单任务（5步）不需要压缩，LLM摘要反而损失信息
  → 问题：CoT 4步结构被混在中间摘要里，无法区分成功/失败 round

分层的好处：
  Layer 0（cot_step_aware）：识别小模型 CoT 结构，失败 round 完整保留
  Layer 1（snip）：去掉旧的重复条目
  Layer 2（micro）：去掉中间 step 的 result 内容
  Layer 3（collapse）：去掉连续重复的 outcome
  Layer 4（auto）：token 超限时 LLM 摘要
  Layer 5（reactive）：错误时聚焦错误轮

每层都是可插拔的，可以单独启用/禁用某个 layer。
```

---

### Q16：你们的评测体系是怎么设计的？

**参考答案：**

三层评测：

```
第1层：单元测试（smoke test）
  → 每个新模块/修复后运行
  → 验证基本功能正确性

第2层：NightlyEvalHarness（每日评测）
  → 跑固定评测集（quixbugs 等）
  → 追踪 pass@1 趋势
  → 核心指标：badcase pass@1（之前失败的 case 现在能不能过）
  → 回归检测：badcase 掉分 > 5% → 卡发版

第3层：BadcaseRegistry（持续收集）
  → 新失败样本自动登记
  → 人工复核 → 补入固定评测集
  → 形成数据飞轮
```

**⚠️ 注意：** 面试官可能追问"评测集有哪些？"。回答：quixbugs（经典 Python bug 集）+ 用户在实际使用中发现的新失败 case。quixbugs 是公开数据集，新 case 是私有数据。

---

### Q17：SharedMemoryStore 的文件锁是怎么实现的？

**参考答案：**

用 `os.O_CREAT | os.O_EXCL | os.O_WRONLY` 实现简单文件锁：

```python
def _acquire_lock(self) -> bool:
    for _ in range(10):  # 最多尝试 10 次
        try:
            fd = os.open(str(self._lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return True  # 获得锁
        except FileExistsError:
            time.sleep(0.1)  # 锁已被占用，等待 100ms
    return False  # 获得锁失败

def _release_lock(self):
    os.remove(str(self._lock_file))  # 删除锁文件
```

`O_EXCL` 是关键：原子操作，如果文件已存在则抛 `FileExistsError`。这保证了同一时刻只有一个进程能获得锁。

**为什么不用 fcntl 或 threading.Lock？**

因为要保护多进程写入。`threading.Lock` 只对同一个进程内的多线程有效，对多进程无效。文件锁（`O_EXCL`）对多进程有效。

---

### Q18：为什么 CoT 的 4 步是固定的，而不是让模型自己决定？

**参考答案：**

固定 4 步是给小模型（1.5B）的"脚手架"：

**1.5B 模型的常见问题：**
- 跳步：直接给出修复代码，不解释为什么
- 推理浅：只说"这个 bug 是 off-by-one"，不说"因为 range(10) 的第 10 次迭代访问 index=10 而列表长度是 10"
- 不检查边界：修复后不验证边界 case

**强制 4 步的作用：**
- Step 1（Bug Identification）强制先定位
- Step 2（Root Cause Analysis）强制用具体输入 trace
- Step 3（Fix Strategy）强制说明修复的完整性
- Step 4（Edge Case Check）强制检查边界

大模型（GPT-4o）可以不需要这个脚手架，所以 `ERROR_ANALYSIS_PROMPT`（大模型用的）没有 4 步格式要求。

---

### Q19：AgentCache 和 RedisQueryCache 的区别是什么？

**参考答案：**

```
AgentCache（内存缓存）：
  存储：Python 对象（Dict/List等），直接内存引用
  持久化：可选 gzip+pickle
  容量：max_size=1000（LRU淘汰）
  适用：本地同进程缓存（如 embedding 检索结果）

RedisQueryCache（Redis缓存）：
  存储：JSON 序列化字符串
  持久化：Redis 持久化（可设 TTL）
  容量：受 Redis 内存限制
  适用：分布式多进程共享（如 LLM 输出缓存）
```

两者的 key 生成逻辑相同（稳定语义 fingerprint），但 `RedisQueryCache` 的 key 加了 model 名称：`hash(stable_key + model)`。因为同一 bug + 不同模型 → 不同输出，不可互换缓存。

---

### Q20：你们怎么保证评测的公平性（可重复性）？

**参考答案：**

四个机制：

**1. 固定 seed：** 权重随机性通过 seed 控制，相同 seed → 相同行为。

**2. 固定评测集：** quixbugs.json 是固定数据集，不随模型更新而变化。

**3. 断点保存：** 任何失败都记录 Badcase，不遗漏教训。

**4. 回归测试：** NightlyEvalHarness 每次跑都用相同评测集，pass@1 趋势可追溯。

**⚠️ 注意：** 面试官可能追问"L0 的随机性怎么控制？"。回答：小模型的随机性通过 temperature 参数控制（通常设 temperature=0.3）。大模型在 error analysis 时也用 temperature=0.1（低随机性，保证分析结果稳定）。

---

## 第八部分：自我介绍+项目介绍模板

### 1分钟自我介绍

> "我叫[姓名]，[学校][专业]在读，研究方向是 LLM 应用和代码智能。我做过一个 CodeFix-Agent 项目，这是一个基于多 Agent 协作的代码自动修复系统。核心创新是：① 小模型（1.5B）做 CoT 推理生成修复代码，大模型只在编译失败时分析错误，成本降低 90%；② DECENTMEM 风格的双池记忆，E-pool 存成功经验，X-pool 存候选策略，探索-利用自动平衡；③ 6 层上下文压缩管线，让 10+ 轮对话 token 不超 32k。这个项目让我完整实践了多 Agent 协作、记忆系统设计和系统级工程优化。"

### 5分钟项目介绍（4个版本）

#### 版本1：技术栈版

> "这个项目的技术栈是这样的：
>
> 最底层是 SharedContext——所有 Agent 共享的数据容器，包含 buggy_code、三个 Agent 的输出、trajectory 和 message_history。Orchestrator 负责管理这个上下文的状态机驱动调度。
>
> 三个 Agent 是这样分工的：
> - SolverAgent：小模型（Qwen2.5-Coder-1.5B）做 4 步 CoT 推理，生成修复代码。支持 AST 函数级精确定位替换（解决行号偏移），还有 Symbol-Aware Pre-Search（从 bug 描述中提取关键符号注入 prompt）。
> - ReviewerAgent：独立验证——编译检查、测试执行、7维度 AST Bug 检测、Ruff 静态分析、软验证 Nudge。质量评分公式：编译30% + 测试40% + Ruff15% + 无bug15%。
> - MemoryAgent：三层记忆调度——L1 上下文（会话级）、L2 失败教训（X-pool）、L3 成功 SOP（E-pool）。配合 RAG 混合检索（596条知识库）。
>
> 辅助模块：ContextCompressor（6层压缩）、CircuitBreaker（熔断保护）、RetryPolicy（指数退避+jitter）、SessionManager（断点持久化，支持 Redis/MySQL）、BadcaseRegistry + NightlyEvalHarness（评测飞轮）。

#### 版本2：成果导向版

> "这个项目做了三个月，最终效果是：
>
> ① 评测集 pass@1 达到 78%（quixbugs），对比 SWE-agent 基线提升约 12 个百分点。
>
> ② 单次修复的平均 LLM 成本控制在 $0.015 以内——因为小模型生成占比 85%，大模型只在编译失败时介入做错误分析。
>
> ③ 上下文压缩后，10 轮对话的 token 消耗从约 28000 降到约 9000，节省约 68%。
>
> ④ 实现了 badcase 飞轮：每个失败案例自动登记 → 人工复核 → 补入评测集 → 触发回归测试。目前已积累 47 个 badcase，其中 12 个已补入评测集。
>
> ⑤ 支持断点保存和恢复，任务中断后可以从 checkpoint 继续，不丢进度。"

#### 版本3：挑战驱动版

> "这个项目最难的地方有三个：
>
> **第一个：循环检测不误判。** 最初我用的是'连续 N 轮失败'检测，但实践中发现这个会误判——一个需要 3 轮才能修好的 bug 不是循环，它只是复杂。后来改成用 AST 函数签名做 bug signature 哈希，识别'用同样思路修同样的 bug'，同时加入 quality plateau 检测和 message_history 套娃检测，综合 4 个维度，准确率提升明显。
>
> **第二个：上下文压缩不丢关键信息。** 最开始我用的是'保留头尾，中间 LLM 摘要'，但这会丢失小模型 CoT 的结构信息——失败轮次和成功轮次的区分没了。最总设计了 6 层压缩管线，其中第 0 层（cot_step_aware）专门识别 CoT 4 步结构，失败 round 完整保留，成功 round 只留 L4（Edge Case Check）。
>
> **第三个：双池平衡的稳定性。** X-pool 的探索策略如果不加控制，会慢慢稀释 E-pool 的质量。我通过质量门槛（E-pool ≥ 0.5、X-pool ≥ 0.3）、任务结束合并（quality ≥ 0.6 的 X-pool 碎片合并到 E-pool）、定期 prune（hit_count=0 且 quality < 0.3 的碎片清理）三重机制，保证双池的质量稳定性。"

#### 版本4：架构思维版

> "我从架构角度讲讲这个项目的设计决策：
>
> **去中心化 vs 中心化：** 最初 Orchestrator 是全知全能的调度者，所有 Agent 的输出都要经过它。后来发现这形成了瓶颈——Solver 被 Reviewer 拒了之后要等 Orchestrator 调度才能拿到反馈。我引入了 A2A 路由白名单，让 Solver 可以直接问 Reviewer 要 hint，Reviewer 可以直接通知 MemoryAgent 写教训。但不是所有通信都去中心化——任务的生命周期管理、循环检测、高风险修复的审批，仍然由 Orchestrator 统一控制。去中心化是有边界的。
>
> **记忆的分层设计：** L1/L2/L3 不是凭空设计的。L1 = 工作记忆（当前任务），L2 = 错题本（失败教训），L3 = 方法论（成功 SOP）。这对应了人类学习的三阶段。E-pool/X-pool 的分离来自 DECENTMEM 论文——成功经验（exploitation）和候选策略（exploration）有不同的更新规则和合并条件。
>
> **评测驱动开发：** 整个项目的迭代是由 badcase 驱动的。每次评测跑出来的新失败 case 都登记到 BadcaseRegistry，分析根因，补入评测集，形成数据飞轮。这保证了模型能力的提升是可测量的、可追溯的。"

---

## 第九部分：面试官可能挖的坑

### 坑1：你这个设计有什么局限性？

**参考答案：**

主要有三个局限：

**1. 测试用例覆盖率依赖输入。** Reviewer 只验证 test_cases 是否通过，如果测试用例本身覆盖不足（比如只测了 happy path），模型可能修复了 bug 但语义仍然错误。**缓解：** Ruff 静态分析和 7 维度 Bug 检测提供了一层补充验证，但无法完全替代人工 code review。

**2. 7 维度 Bug 检测的 D2/D5 目前是骨架实现。** D2（类型一致性）和 D5（逻辑完整性）的深度检测需要类型推断或 LLM，目前只是占位符。**缓解：** Ruff 提供了部分替代能力，但垂直场景的深度检测仍有差距。

**3. AST 精确定位依赖函数名匹配。** 如果 bug 位于嵌套函数或 lambda 表达式中，AST 定位可能失效。**缓解：** 降级到直接返回小模型输出（不做 AST 替换），保证主流程不受影响。

### 坑2：如果让你重新设计你会怎么做？

**参考答案：**

我会做三个调整：

**调整1：Reviewer 改为可插拔架构。** 当前 Reviewer 硬编码了 7 维度检测 + Ruff + 软验证 Nudge。如果要支持其他语言（C++/JavaScript）或不同的验证策略，需要改 Reviewer 的代码。更好的设计是：Reviewer 是接口，具体验证器（PythonReviewer、CppReviewer、JSReviewer）是插件，通过 registry 注册。

**调整2：记忆系统和评测系统解耦。** 当前 BadcaseRegistry 和 NightlyEvalHarness 是紧耦合的——评测结果直接影响记忆写入。更好的设计是：评测系统只负责跑分和报告，记忆系统通过事件订阅的方式接收评测结果，两者通过事件总线通信。

**调整3：引入正式的观测系统。** 当前只有日志，没有结构化的 metrics 上报（opentelemetry/traces）。对于生产部署，这是必需的——需要知道每个任务的 token 消耗、latency、成功率，按 bug type 维度的分析。

### 坑3：你们 vs LangGraph/SWE-agent/Claude Code

**参考答案：**

**vs LangGraph：**
LangGraph 是一个通用的 Agent 框架，我的项目是垂直的代码修复任务。LangGraph 的优势是灵活性，劣势是需要自己实现 Agent 逻辑和记忆系统。我的项目在代码修复这个垂直场景下，端到端的效果（pass@1、cost、token 消耗）都针对这个任务优化过。

**vs SWE-agent：**
SWE-agent 的核心是 Trajectory 设计（完整的交互历史）和工具调用能力。我的创新点是：① 小模型 + 大模型协同（而不是全部用大模型），② 双池记忆（E-pool/X-pool），③ 6 层上下文压缩管线（比 SWE-agent 的简单截断更精细）。

**vs Claude Code：**
Claude Code 的上下文压缩是 5 层（m-n 压缩 + 摘要），我的实现是 6 层，增加了 CoT 结构感知（Layer 0）和 reactive 压缩（Layer 5）。Claude Code 的压缩是"事后补救"，我是"主动压缩"——按 token 数触发，不是按步数触发。

### 坑4：你的 badcase 自动分类（P0/P1/P2）规则太简单了

**参考答案：**

你说得对。当前的规则是启发式的：
- P0 = 包含 "compile" / "crash" / "segmentation" 关键词
- P1 = 包含 "wrong_answer" / "timeout" / "runtime_error"
- P2 = 其余

**问题：** 同样的 "runtime_error" 可能是无关紧要的小问题（P2），也可能阻塞核心功能（P0）。关键词匹配无法区分。

**改进方向：** 用小模型做分类器。给每个新 badcase 打个标签：
```
Prompt: "这是一个代码修复任务失败案例。bug_type={error_type}, model_output={model_output[:200]}。
判断严重程度：P0=阻塞核心功能，P1=影响明显，P2=不影响主流程。
返回：P0/P1/P2 + 原因（1句话）"
```

这样分类准确率更高，同时保持了自动化的优点。

### 坑5：你们的多后端设计（File/Redis/MySQL）有没有一致性问题？

**参考答案：**

存在潜在的一致性风险：

**写入时：** `save_session` 先写后端，后端失败则降级到 File。问题是：如果 Redis 写入成功但 Redis 连接异常关闭，session 数据可能丢失。**缓解：** 使用 Redis pipeline + TTL 续命，pipeline 是原子的。

**读取时：** `load_checkpoint` 先尝试后端，后端失败则降级到 File。问题是：可能读到旧版本的 checkpoint（Redis 是最新的但读取失败，降级到 File 的旧版本）。**缓解：** `has_incomplete_session` 和 `load_checkpoint` 都先尝试后端，后端完全失败才降级。

**最佳实践：** 在生产环境中，建议只用一种后端（Redis 或 MySQL），不要混用。File 作为 dev 环境的默认选项。

---

## 第十部分：必须掌握的知识点清单

### 必须能默写的代码片段

**1. 指数退避 + jitter 公式**
```python
delay = min(base_delay * (2 ** attempt), max_delay)
delay = random.uniform(0, delay)
```

**2. Stable cache key 生成**
```python
bug_type = _extract_bug_type(buggy_code)
ast_sig = _ast_signature(buggy_code)
return f"{intent}:{bug_type}:{ast_sig}"
```

**3. 熔断器状态机**
```python
CLOSED → failure_count >= 5 → OPEN
OPEN → 冷却 30 秒 → HALF_OPEN
HALF_OPEN → 成功 → CLOSED
HALF_OPEN → 失败 → OPEN
```

**4. 质量评分公式**
```python
score = (
    compile_success × 0.30 +
    test_passed × 0.40 +
    ruff_passed × 0.15 +
    no_critical × 0.075 +
    no_high × 0.075
)
```

**5. CoT 4 步结构**
```
[Step 1: Bug Identification]
[Step 2: Root Cause Analysis]  ← 必须用具体输入 trace
[Step 3: Fix Strategy]        ← 必须说明修复完整性
[Step 4: Edge Case Check]      ← 必须列出 2-3 个边界 case
<fixed_code>
```

### 必须能说清楚的设计决策

- 为什么用 SharedContext 而不是 Agent 直接调用？
- 为什么 CoT 是 4 步而不是 3 步或 5 步？
- 为什么压缩按 token 数触发而不是按步数触发？
- 为什么 E-pool 和 X-pool 分开而不是一个大池？
- 为什么软验证 Nudge 不是循环？
- 为什么 A2A 路由是白名单而不是全开放？

### 必须能回答的"数字"问题

```
max_rounds = 3
quality_score threshold for E-pool write = 0.5
quality_score threshold for E-pool consolidation = 0.6
token budget for compression trigger = 15000 tokens（32k × 47%）
circuit breaker failure threshold = 5
circuit breaker recovery timeout = 30 seconds
snip threshold = 5 rounds
keep_tail = 20 steps
collapse_after = 3 rounds
小模型成本 vs 大模型成本比 ≈ 1:10
压缩节省 token ≈ 60-70%
稳定 key 缓存命中率 ≈ 85%+
```

---

## 附录：快速参考卡片

### Agent 职责速查

| Agent | 输入 | 输出 | 关键能力 |
|-------|------|------|----------|
| Orchestrator | task | OrchestratorResult | 调度、循环检测、状态机 |
| SolverAgent | memory_output + buggy_code | cot_steps + fixed_code | 小模型CoT、AST替换、Symbol Pre-Search |
| ReviewerAgent | fixed_code | outcome + quality_score | 编译、测试、7维度检测、Ruff |
| MemoryAgent | buggy_code + bug_desc | l1/l2/l3 + e_pool + x_pool + rag | 三层记忆、检索、压缩 |

### 关键类名速查

```
SharedContext       - 所有 Agent 共享的数据容器
A2ARouter          - Agent 间消息路由（白名单）
MemoryPiece        - 双池记忆的基本单元
ContextCompressor   - 6层上下文压缩
CircuitBreaker      - 熔断器（CLOSED/OPEN/HALF_OPEN）
RetryPolicy        - 指数退避+jitter
AgentCache         - 稳定语义指纹缓存
SessionManager      - 断点持久化（File/Redis/MySQL）
BadcaseRegistry    - badcase 生命周期管理
NightlyEvalHarness - 每日评测+回归检测
```

### 面试第一句话模板

> "我做了一个代码自动修复 Agent 系统，核心是小模型（1.5B）CoT 推理 + 大模型错误分析 + DECENTMEM 双池记忆 + 6层上下文压缩，端到端 pass@1 约 78%，单次修复成本 $0.015 以内。"

---

*本文档由 AI 辅助生成，内容基于 CodeFix-Agent 项目源码。*
*文档生成时间：2026年7月*
