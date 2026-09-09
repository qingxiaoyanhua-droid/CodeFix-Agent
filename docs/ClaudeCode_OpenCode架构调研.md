# OpenCode 与 Claude Code 架构调研对比分析

> 调研日期：2026-07-24
> 调研对象：OpenCode（开源 AI 编程 Agent，GitHub 100k+ Stars）vs Claude Code（Anthropic 官方 CLI 编程 Agent）
> 目标：提炼两大主流代码 Agent 的核心架构设计模式，为 CodeFix AgentOps 平台提供架构参考

---

## 一、OpenCode 架构设计

### 1.1 整体架构：客户端-服务器分离

OpenCode 采用**经典的客户端-服务器架构**，这是其最具扩展性的设计决策：

```
┌─────────────────────── 客户端 ───────────────────────┐
│ TUI (终端) · Web 浏览器 · 桌面应用 · IDE 插件 · SDK │
└──────────────┬────────────────────────┬───────────────┘
               │ REST API                │ SSE 实时推送
               ▼                         ▼
┌─────────────────────────────────────────────────────┐
│ HTTP Server (Hono)                                  │
│ ├─ REST API (OpenAPI 3.1)                           │
│ ├─ SSE Endpoint (/global/event)                      │
│ ├─ Agent Engine (核心逻辑)                           │
│ └─ SQLite (Drizzle ORM) ── 每个项目独立数据库        │
└─────────────────────────────────────────────────────┘
```

**设计优势**：
- 多客户端可同时连接同一服务器，实时同步状态
- Headless 模式：`opencode serve` 即可后台运行，Web UI 远程接入
- API-First 设计：第三方开发者可基于 REST API 构建自定义客户端
- 每个项目维护独立 SQLite 数据库（`~/.local/share/opencode/project/<hash>/data.db`），实现项目级隔离

### 1.2 Agent 循环（Agent Loop）

OpenCode 的核心执行引擎是 `SessionPrompt.loop()`，驱动整个对话-执行循环：

```
用户输入
    │
    ▼
[1] 创建用户消息（附加文件上下文 & 元数据）
    │
    ▼
[2] 解析工具注册中心（构建 AI SDK 工具定义）
    │
    ▼
[3] 插入提醒（注入队列消息的系统提醒）
    │
    ▼
[4] LLM 流式调用（通过 SessionProcessor 调用模型）
    │
    ▼
[5] 工具执行（权限检查 → 插件钩子 → 实际执行）
    │
    ▼
[6] 记录响应（将会话消息存入数据库）
    │
    ▼
finish_reason == "tool-calls" ? ──是──► 返回步骤 [2]
    │
    否
    ▼
返回结果给客户端
```

### 1.3 主 Agent + 子 Agent 两级架构

OpenCode 的 Agent 体系是**分层权限驱动的**，核心洞察是：不同 Agent 的差异不在于提示词，而在于**权限规则集**。

| Agent 类型 | 名称 | 权限范围 | 使用场景 |
|-----------|------|---------|---------|
| **主 Agent** | Build | 完整工具集（读写文件、执行命令、编辑） | 默认开发任务 |
| **主 Agent** | Plan | 仅读取（禁止写、编辑、bash） | 安全代码分析与规划 |
| **主 Agent** | Debug | Build 权限 + 调试工具 | Bug 定位与修复 |
| **子 Agent** | Explore | 仅读取 | 代码库探索与搜索 |
| **子 Agent** | General | 除 todo 外的完整权限 | 复杂搜索任务的委托目标 |
| **隐藏 Agent** | Compaction | 内部使用 | 上下文压缩处理 |

**关键设计**：`Plan` Agent 不依赖提示词告诉 LLM"不要修改文件"，而是直接将其可用的写工具从列表中移除。LLM 看不到的工具，它就无法调用。

### 1.4 工具系统：6 阶段管道 + 权限控制

OpenCode 的工具系统是高度模块化的：

**工具执行管道**：
1. **定义阶段**：Zod Schema 定义工具接口
2. **注册阶段**：ToolRegistry 维护所有工具元数据
3. **权限阶段**：基于 Agent 权限规则过滤工具可见性
4. **执行阶段**：异步执行，支持实时进度反馈
5. **结果阶段**：结构化结果返回给 LLM
6. **审计阶段**：记录工具调用用于分析和回归测试

**权限模型三层叠加**：
```
Agent 默认权限 < 用户配置 < 会话运行时权限
```
- `allow`：明确允许的操作
- `ask`：每次执行前确认
- `deny`：明确拒绝（优先级最高）

### 1.5 事件驱动架构（Event Bus）

OpenCode 的 TUI 和服务器运行在不同线程之间，通过**全局事件总线**协调：

- **工作线程**：处理所有 I/O 密集型操作（LLM 流式传输、文件操作、MCP 连接）
- **TUI 主线程**：仅处理渲染和用户输入
- **通信机制**：RPC 调用 + 事件转发（GlobalBus）
- **优势**：UI 从不需要轮询，任何状态变化（会话创建、消息更新、工具执行进度、MCP 连接状态）都通过事件即时推送给所有订阅者

### 1.6 MCP 集成与 LSP 支持

- **MCP (Model Context Protocol)**：OpenCode 原生支持 MCP 协议，可连接外部工具和服务
- **LSP (Language Server Protocol)**：内置代码智能支持（自动补全、跳转定义等）
- **Lazy 初始化**：工具的 `init()` 仅在首次使用时调用，不影响启动速度
- **元数据回调机制**：工具可在执行期间实时更新 UI（如 bash 工具流式显示命令执行进度）

### 1.7 上下文压缩（Compaction）

OpenCode 在对话过长时触发压缩机制：
- 保留最近 2 轮对话
- 其他内容替换为摘要
- 重要信息（如错误消息、测试输出、最近读取的文件内容）优先保留

---

## 二、Claude Code 架构设计

### 2.1 核心查询引擎（Query Engine）

Claude Code 的整个 Agent 逻辑浓缩在 **`query.ts`** 一个约 1,730 行的异步生成器函数中：

> "如果你正在使用 Claude Code，你就在 `query()` 里面。REPL 调用它，SDK 调用它，子 Agent 调用它，头部运行器调用它。"

```
query()
    │
    ├── queryLoop()  ← while(true) 主循环，1421 行代码
    │
    ├── 状态机（7 个状态，4 个用于错误恢复）
    │
    ├── 9 个 continue 路径
    │
    └── handleStopHooks()  ← 生成器组合模式 yield*
```

### 2.2 Agent 循环的 9 个恢复路径

Claude Code 的错误恢复机制是其**最具工程价值的部分**：

| 恢复路径 | 触发条件 | 处理逻辑 |
|---------|---------|---------|
| `collapse_drain_retry` | 上下文溢出 | 丢弃已标记的压缩内容后重试 |
| `reactive_compact_retry` | PTL 错误（413） | 触发增量压缩后重试 |
| `max_output_tokens_escalate` | 输出被截断 | 自动升级 token 上限（8k→64k） |
| `max_output_tokens_recovery` | 输出截断后 | 注入"继续写"提示 |
| `stop_hook_blocking` | Stop Hook 阻塞 | 反馈错误给模型 |
| `token_budget_continuation` | Token 预算未耗尽 | 继续下一轮 |
| `next_turn` | 工具执行完成 | 进入下一轮对话 |
| 断路器保护 | 连续失败 | 防止无限压缩循环 |

**核心理念**：可恢复的错误**不显示给用户**，系统先尝试自动恢复——压缩上下文、升级 token 限额、从断点继续。只有所有恢复尝试都失败后才向用户展示错误。

### 2.3 五层上下文压缩管线

Claude Code 的内存管理采用渐进式降级策略：

| 层级 | 名称 | 触发条件 | 代价 | 说明 |
|-----|------|---------|------|------|
| 1 | **Snip Compact** | 单条消息过长 | 零 API 调用 | 旧 tool_result → `{snipped}` |
| 2 | **Micro Compact** | tool_use_id 级别 | 最低 | 仅保留 cache 提示 |
| 3 | **Context Collapse** | 非活跃区域积累 | 低 | 折叠已完成子对话 |
| 4 | **Auto Compact** | Token 接近阈值 | 中等 | LLM 生成摘要替换历史 |
| 5 | **Reactive Compact** | PTL 错误后 | 较高 | 增量编辑恢复重要上下文 |

### 2.4 流式工具执行（StreamingToolExecutor）

Claude Code 的关键性能优化：**不等模型生成完毕就开始执行工具**。

```
传统模式：模型生成完毕 → 解析工具调用 → 串行执行工具 → 返回结果
Claude Code：模型生成工具调用 → StreamingToolExecutor 立即开始执行 → 后续工具并行启动
```

**实现细节**：
- `StreamingToolExecutor` 在收到 `ToolUseEnd` 事件时立即后台启动该工具
- 通过 `tokio::spawn` 实现真正的并行执行
- 结果通过 `mpsc::unbounded_channel` 按完成顺序收集，再排序回原始顺序
- 分类工具类型（ReadOnly vs BashLike）处理并发安全
- 使用 AbortController 实现批内工具联动：一个失败则终止同批其他工具

### 2.5 工具编排（Tool Orchestration）

Claude Code 的工具系统包含 **14 步执行管道**（`toolExecution.ts`，约 1,745 行）：

1. 参数验证
2. 权限检查
3. 沙箱边界验证
4. 插件钩子执行
5. 实际工具执行
6. 结果验证
7. 成本跟踪
8. 分析记录
9. 清理工作

**权限系统**采用 deny-first 评估：
```
Deny 规则（最高优先）→ Ask 规则 → Allow 规则
```

### 2.6 安全沙箱（Sandbox）

Claude Code 提供**操作系统级隔离**，限制 Bash 工具的文件系统和网络访问：

**两种沙箱模式**：
- **Auto-Allow 模式**：沙箱内命令自动放行，无需每次确认
- **常规权限模式**：沙箱强制边界，但每次 Bash 命令需用户确认

**双层安全**：
```
权限层（Claude Code 决策）    ← 阻止 LLM 调用禁止的操作
沙箱层（OS 内核强制）         ← 即使 LLM 调用成功，系统也阻止访问
```

### 2.7 Evaluator Agent 架构

Claude Code 推荐使用 **Planner-Generator-Evaluator 三层架构**：

```
Planner    ──→ 扩展需求为详细产品规范 + Sprint 分解
    │
    ▼
Generator  ──→ 根据规范实现一个 Sprint
    │
    ▼
Evaluator  ──→ 用结构化怀疑审查输出，返回 PASS/NEEDS_WORK
    │              （独立的评估 Agent，无 Write/Edit 工具）
    │
    ▼
反馈循环  ←─ 失败报告成为下一轮 Generator 的起始提示
```

**核心洞察**：模型会识别自己工作中的问题，但随后会自我合理化（"自我评估陷阱"）。独立的 Evaluator Agent 无法被说服放弃其发现。

---

## 三、两者共同的设计哲学

### 3.1 工具可见性即权限

**OpenCode** 和 **Claude Code** 都采用这一核心原则：

> "LLM 看不到的工具，它就无法调用。"

不是依赖提示词约束（"请不要修改文件"），而是**通过改变工具列表本身来限制能力**。

- OpenCode：`Plan` Agent 动态构建可用工具列表，写工具直接不在列表中
- Claude Code：权限规则在工具调用前评估，不匹配的工具直接不可见

这消除了提示词注入的风险，是比"道德劝导"更可靠的安全机制。

### 3.2 可恢复错误优先于用户报错

两者都设计了**分层恢复机制**，在向用户展示错误前尝试自动修复：

| 错误类型 | OpenCode 处理 | Claude Code 处理 |
|---------|--------------|-----------------|
| API 超时/速率限制 | 重试 + 降级模型 | 断路器 + 回退策略 |
| 上下文溢出 | 触发压缩 | 5 层压缩管线 |
| 输出截断 | 继续执行 | 升级 token 限额 |
| 工具执行失败 | 返回错误信息给模型 | 转换为 tool_result 消息 |

**共同原则**：**Agent 不因工具失败而崩溃**。所有工具错误都被转换为结构化消息，模型决定如何反应。

### 3.3 事件驱动 / 生成器模式解耦

- **OpenCode**：事件总线连接工作线程和 UI 线程，状态变化通过事件实时推送
- **Claude Code**：AsyncGenerator 作为统一抽象，REPL/SDK/子 Agent/头部运行器都通过同一接口消费

两者都选择了**消息传递而非直接调用**的解耦模式，使得系统各部分可独立演进。

### 3.4 主循环是单点控制中心

两者都将核心逻辑集中在**单一控制流**：
- OpenCode：`SessionPrompt.loop()`
- Claude Code：`query.ts` 中的 `query()` 和 `queryLoop()`

这简化了推理和调试——所有状态变化都经过同一路径，不存在隐藏的执行分支。

---

## 四、两者的核心差异

### 4.1 架构风格：分布式 vs 集中式

| 维度 | OpenCode | Claude Code |
|-----|---------|------------|
| **核心架构** | 客户端-服务器（多进程） | 单体异步生成器（单文件核心） |
| **多客户端** | 原生支持（HTTP SSE） | 通过 SDK 封装 |
| **扩展方式** | 插件 + MCP | 工具注册 + Hook |
| **持久化** | 每个项目独立 SQLite | 会话内存 + 磁盘日志 |

**OpenCode** 更适合需要**多用户/多客户端并发访问**的场景；**Claude Code** 更适合**单用户高性能**场景。

### 4.2 多 Agent 协作：工具调用 vs 函数调用

| 维度 | OpenCode | Claude Code |
|-----|---------|------------|
| **子 Agent 调用** | `task` 工具（LLM 决定何时委托） | `Task` 工具 + TeamCreate |
| **委托粒度** | 会话级别隔离 | 会话或团队级别 |
| **权限继承** | 子 Agent 有独立权限集 | 可配置权限继承策略 |
| **结果聚合** | 通过会话消息传递 | 支持多 Agent 消息传递 |

**OpenCode** 的委托更接近"启动新会话"，**Claude Code** 支持更复杂的多 Agent 消息传递模式。

### 4.3 上下文管理：事件压缩 vs 生成器内联

| 维度 | OpenCode | Claude Code |
|-----|---------|------------|
| **压缩触发** | 固定阈值 + 固定保留规则 | 5 层渐进式 + 断路器保护 |
| **保留策略** | 最近 2 轮 + 重要消息 | 多层级评估 + 断点标记 |
| **恢复机制** | 压缩失败则用户感知 | 增量编辑 + 重试 |
| **断路器** | 无明确断路器 | `hasAttemptedReactiveCompact` 等多重保护 |

**Claude Code** 的上下文管理更精细，有更强的自我保护机制；**OpenCode** 更轻量但在高负载下可能丢失重要上下文。

### 4.4 生态与可扩展性

| 维度 | OpenCode | Claude Code |
|-----|---------|------------|
| **LLM 提供者** | 75+ 提供者（Vercel AI SDK） | Anthropic 原生 + SDK 封装 |
| **协议支持** | MCP 原生 + REST API | MCP + 官方 SDK |
| **开源** | 完全开源（Go） | 部分开源（SDK） |
| **社区生态** | 活跃插件生态 | Anthropic 官方支持 |

**OpenCode** 是研究和小团队自建的首选；**Claude Code** 是深度集成 Anthropic 生态的最佳选择。

---

## 五、与 CodeFix AgentOps 平台的对照分析

### 5.1 架构对照表

| 维度 | OpenCode | Claude Code | CodeFix AgentOps |
|-----|---------|------------|-----------------|
| **核心引擎** | `SessionPrompt.loop()` | `query()` AsyncGenerator | `MultiAgentOrchestrator` |
| **Agent 体系** | 主 Agent + 子 Agent | Planner-Generator-Evaluator | Solver + Reviewer + Memory + CodeFixer |
| **工具系统** | Zod Schema + 6阶段管道 | 14步管道 + 权限分类器 | BaseAgent 工具注册 |
| **上下文管理** | 固定阈值压缩 | 5层渐进压缩 | DualPoolMemory 记忆分层 |
| **容错机制** | 插件钩子 + 重试 | 9恢复路径 + 断路器 | resilience.py (RetryPolicy + CircuitBreaker) |
| **安全模型** | allow/ask/deny 规则 | 权限 + 沙箱双层 | 沙箱执行 + 安全审计 |
| **评测机制** | GitHub Issues 追踪 | Evaluator Agent | BadcaseRegistry 飞轮 |
| **持久化** | SQLite 按项目 | 内存 + 磁盘 | SessionManager + Redis |

### 5.2 优势继承（CodeFix 已具备）

| 模式 | 实现 | 说明 |
|-----|------|------|
| **多 Agent 协作** | ✅ `MultiAgentOrchestrator` | 去中心化设计，Agent 通过 SharedContext 通信 |
| **容错降级** | ✅ `resilience.py` | RetryPolicy + CircuitBreaker + safe_call 封装 |
| **记忆系统** | ✅ `DualPoolMemory` | E-pool(利用池) + X-pool(探索池)，比两者更精细 |
| **Badcase 管理** | ✅ `BadcaseRegistry` | P0/P1/P2 分级 + 人工复核流程，比两者更系统化 |
| **评测框架** | ✅ `eval/` 模块 | Benchmark + 轨迹分析 + A/B 测试 |

### 5.3 待强化领域

| 领域 | 现状 | 参考方向 |
|-----|------|---------|
| **流式执行** | 无流式 UI | Claude Code 的 StreamingToolExecutor，边生成边执行 |
| **5层压缩管线** | 无上下文压缩 | Claude Code 的渐进式降级策略，防止长对话崩溃 |
| **工具并发控制** | 串行执行 | Claude Code 的 ReadOnly 工具并行 + 写操作串行 |
| **权限系统** | 基础沙箱 | Claude Code 的 deny-first 规则引擎 + Bash 分类器 |
| **断路器保护** | 基础实现 | Claude Code 的多层断路器（压缩失败、API 429 等） |
| **多客户端支持** | 仅 API Server | OpenCode 的 HTTP SSE + 多客户端同步 |

### 5.4 核心差异洞察

**CodeFix 的独特价值**（Claude Code 和 OpenCode 都没有）：

1. **Decentralized Memory 设计**：每个 Agent 有独立的 DualPoolMemory，通过共享存储层同步。这比 Claude Code 的集中式记忆更适应多 Agent 协作。

2. **BadcaseRegistry 飞轮**：自动将生产失败转化为回归测试用例，形成持续改进闭环。这是评测驱动的开发模式，比两者都更系统化。

3. **CodeFixer 原子操作**：封装小模型协同循环，适合快速修复任务。比 Claude Code 的单一大循环更适合细粒度任务。

**可借鉴的 OpenCode 设计**：
- HTTP SSE 多客户端架构
- 事件驱动的线程间通信
- 工具的 lazy 初始化

**可借鉴的 Claude Code 设计**：
- 5层渐进式上下文压缩
- StreamingToolExecutor 流式执行
- 9路径错误恢复引擎
- Planner-Generator-Evaluator 架构

---

## 六、架构改进建议

### 6.1 短期（1-2周）

1. **引入上下文压缩触发器**
   - 参考 Claude Code 的 AutoCompact
   - 在 `MultiAgentOrchestrator` 中增加 token 阈值检测
   - 实现基础的两层压缩：Snip + Micro Compact

2. **增强工具并发控制**
   - 在 `BaseAgent` 中增加 `isConcurrencySafe()` 判断
   - ReadOnly 工具并行执行，写操作串行执行

### 6.2 中期（1个月）

3. **流式执行支持**
   - 参考 Claude Code 的 StreamingToolExecutor
   - 实现 SSE 端点向客户端推送增量结果
   - 支持边生成边执行

4. **完善权限规则引擎**
   - 实现 deny-first 评估
   - 增加 Bash 命令分类器
   - 与沙箱层协同工作

### 6.3 长期（2-3个月）

5. **Evaluator Agent 体系**
   - 参考 Claude Code 的 Planner-Generator-Evaluator
   - 在 `ReviewerAgent` 基础上增加独立的 `EvaluatorAgent`
   - 实现 build/evaluate/rebuild 循环

6. **多客户端架构**
   - 参考 OpenCode 的 HTTP SSE 架构
   - 支持 Web UI 和 CLI 同时连接
   - 实现会话状态实时同步

---

## 附录：关键参考资料

- [Dissecting OpenCode — 10 Design Elements Every Coding Agent Developer Should Know](https://gist.github.com/shibuiwilliam/1d1466b24cb5c8f0d9367f2c75c9c064)
- [OpenCode Tool Calling Internals - DEV Community](https://dev.to/antonio_zhu_e726fd856cd86/opencode-tool-calling-internals-5gda)
- [Dissecting OpenCode: A Complete Architecture Analysis](https://zengineer.blog/blog/tech/opencode-architecture-deep-dive-en/)
- [Ch 5. The Agent Loop | Claude Code from Source](https://claude-code-from-source.com/ch05-agent-loop/)
- [The Anatomy of Claude Code And How To Build Agent Harnesses](https://sidbharath.com/blog/the-anatomy-of-claude-code/)
- [Claude Code Agent Loop: Dissecting the Heart of an AI Coding Assistant](https://blog.vincentqiao.com/en/posts/claude-code-agent-loop/)
- [Harness Engineering: A Design Guide to Claude Code](https://harness-books.agentway.dev/en/book1-claude-code/chapter-06-errors-and-recovery.html)
- [Demystifying evals for AI agents | Anthropic](https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents)
