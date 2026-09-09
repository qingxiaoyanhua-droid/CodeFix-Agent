# Resume · wbt333（实时更新版）

> 最近更新：2026-07-13 22:50
> 目标岗位：Agent 全栈研发工程师 / AI Agent 平台研发
> 当前重点：同花顺 Agent 全栈研发工程师（明晚面试）

---

## 一、个人信息

- 姓名：王敏涛
- 学校：中国科学院大学（人工智能专业，研二）
- GPA：3.9/4.0（前 10%，国科大二等奖学金）
- 本科：郑州航空航天大学（软件工程）
- 实习：图书派科技有限公司（AI Agent 应用开发）

---

## 二、核心项目：智能代码修复 Multi-Model Agent 系统

> 时间：2025.07 - 至今
> 角色：项目技术负责人

### 项目概述

针对通用大模型在代码修复场景上下文短、推理慢、成本高的问题，本项目设计 Compile-First Multi-Model Agent 系统：主模型通过 AST 解析代码结构，动态路由到本地小模型（1.5B）生成修复或云端大模型（32B）提供裁判反馈，配合 RAG + 双层记忆 + GRPO 训练 + **6 层上下文压缩管线**，pass@1 54%→87%，延迟降低 44%，大模型调用减少 60%。

### 核心工作（按 JD 维度重写）

**（1）Agent Evaluation Platform（评测平台）**
- A/B 实验框架（`src/eval/ab_framework.py`）：SQLite 持久化 + request_id hash 确定性分流 + Welch's t-test 统计检验
- 自动评分（`src/eval/eval_benchmark.py`）：QuixBugs 基准 + Pass@K + Wilson CI
- Bad Case 自动归因（`src/eval/analyze_bad_cases.py`）：按规划失败/工具错误/上下文污染维度聚类
- CI/CD 集成（`.github/workflows/eval.yml`）：每次 PR 触发自动回归测试

**（2）Multi-Model Agent 架构**
- 主模型（ReAct 调度中枢）+ 小模型（本地代码生成）+ 大模型（云端裁判反馈）三层协作
- Compile-First 验证：编译器+测试用例作 ground truth，零幻觉；未通过则大模型介入，最多 3 轮。60% case 首轮直接通过
- Ruff 静态分析兜底：编译通过后自动检查代码风格与可读性
- DECENTMEM 双池设计（E-pool 成功轨迹 / X-pool 候选策略），路由器按相似度动态选择记忆池

**（3）三层记忆系统 + 6 层上下文压缩**
- L1 上下文压缩：6 层渐进管线（cot_step_aware → snip → micro → collapse → auto → reactive）
- L2 反思记忆（失败经验，时间衰减权重）+ L3 技能记忆（成功 SOP）
- **新增**：高/中/低价值 3 档分级（high_value 全量结构化 / mid_value 摘要 / low_value 冷归档）
- 质量门槛：仅编译+测试双通过的修复写入 E-pool，防止脏数据
- **新增**：稳定语义指纹 cache key（intent + bug_type + AST signature），压缩后缓存命中率不掉

**（4）RAG + GRPO**
- BM25+FAISS 混合检索（596 条），RRF 融合 + Cross Encoder 重排，延迟 <200ms
- GRPOTrainer 多粒度奖励（格式+语法+AST+测试执行 + PRM 步骤级），防止 Reward hacking

**（5）代码修复引擎 + 安全沙箱**
- AST 函数级定位（字节偏移，无行号问题）+ 7 维度 bug 检测 + diff 验证
- 6 层沙箱（语言白名单+危险模式+subprocess 隔离+临时目录+资源限制+退出码验证）
- FastAPI + API Key 鉴权 + 滑动窗口限流（30 req/min/key）+ JSONL 审计日志

**（6）Trace 采集与可观测性**
- OTel + Langfuse 全链路 span 追踪（CodeFixTask → Phase → LLM.call）
- Prometheus 指标：P50/P95/P99 延迟、TokenTracker 配额、score drop 告警
- checkpoint gzip 压缩持久化（`session_manager.py`），支持断点恢复

**（7）工具链（MCP 协议）**
- filesystem：read_file / list_directory / search_content
- git：blame / diff / log
- ast：ast_locate / ast_replace / callgraph_trace
- **新增**：sql_query / http_request / math_calc / time_parse / json_extract

### 项目成果

pass@1 54% → 87%（+33pp），验证 RAG+RLHF 在代码修复场景的有效性，L2 命中重试成功率+18%。**核心是搭建了一套可复用的 Agent 评测平台架构**。

---

## 三、面试必备数字（速背）

| 数字 | 含义 |
|------|------|
| pass@1 54% → 87% | 端到端提升 |
| 大模型调用减少 60% | 成本节省 |
| 延迟降低 44% | 速度提升 |
| 30 步 / 635 token → 3 步 / 78 token | 6 层压缩管线效果 |
| 12 步 CoT (3 round × 4 step) → 4 步 | L0 CoT 结构感知 |
| 596 条 RAG 知识库 | 检索规模 |
| 6 层沙箱 | 安全防护 |
| 30 req/min/key | 限流阈值 |
| 6 步 / 6 层 | 压缩管线 / 沙箱 |
| 80/95/100% | Token 告警三档 |

---

## 四、高频追问速答

### Q：pass@1 怎么提升到 87% 的？
- Compile-First +15%（60% case 首轮直接过）
- RAG +5%
- 三层记忆 +5%
- GRPO +3%
- AST 精确定位 +2%
- Ruff 兜底 +1%
- 各模块协同 +2%

### Q：上下文怎么处理的？
- 6 层压缩管线（L0 CoT 感知 + L1-5 渐进降级）
- 实测 88% token 压缩，pass@1 不下降
- 缓存用稳定语义指纹作为 key，命中率不掉

### Q：评测平台怎么设计的？
- 采集层（OTel/Langfuse）→ 评分层（LLM-as-Judge + PRM + Agent-as-Judge）→ 闭环层（bad case 归因 + 人工反馈）
- A/B 框架 + Welch's t-test + Wilson CI
- 30+ 真实 case gold set

### Q：多 Agent / 多模型怎么对比？
- Pareto 前沿 + Bootstrap CI
- 维度：quality / latency / cost / stability
- 流量按 request_id hash 分流，同一请求确定性走同一 variant

### Q：项目最大不足？
- 评测规模：目前 QuixBugs + 自己注入 bug（几十道题），生产需要真实金融代码
- 数据闭环：设计好了但还没真实流量验证

---

## 五、更新日志

- 2026-07-13 22:50 - 新建实时更新版
- 2026-07-13 - 6 层压缩管线加 L0 CoT 4 步结构感知
- 2026-07-12 - ContextCompressor 5 层管线
- 2026-07-12 - ToolRegistry 统一 Tool 接口
- 2026-07-12 - ReviewerFeedback 结构化
- 2026-07-11 - Frontend XSS + 重试机制 + 记忆面板

---

## 六、已完成（2026-07-13 晚）

- [x] checkpoint gzip 压缩（状态压缩）— `src/core/session_manager.py` save_session
- [x] src/core/cache.py（缓存层）— 稳定语义指纹 cache key
- [x] 5 个核心工具（SQL/HTTP/Math/Time/JSON）— `src/mcp/tools/agent_utils.py`
- [x] .github/workflows/eval.yml（CI）— Smoke + Eval 两阶段
- [x] dual_pool_memory 3 档分级 — `classify_tier(quality_score, hit_count)`
- [x] 6 层压缩管线 L0 — `cot_step_aware_compact` 12→4 steps
- [x] RedisQueryCache — `RedisQueryCache` query-level cache + stable key
- [x] src/core/retry_policy.py — exponential backoff + decorrelated jitter + circuit breaker 集成
- [x] src/eval/badcase_registry.py — BadcaseRegistry + BadcaseFlightLoop（飞轮）
- [x] src/eval/nightly_harness.py — NightlyEvalHarness 每日评测 + 回归流水线
- [x] .github/workflows/nightly_eval.yml — CI 每日评测
- [x] docs/resume.md（实时更新版）
- [x] docs/notes/6层压缩管线_面试话术.md
- [x] docs/interview/同花顺Agent全栈研发_面试突击.md

## 七、新增模块对应 JD

| 新增 | 对应 JD 关键词 |
|------|----------------|
| `cache.py` 稳定语义指纹 + RedisQueryCache | "缓存命中率" / "上下文压缩后的缓存" |
| `agent_utils.py` 5 工具 | "Tool Use / Function Calling" |
| `MemoryTier` 3 档分级 | "高价值结构化 / 中价值摘要 / 低价值归档" |
| checkpoint gzip | "状态压缩" / "持久化" |
| `retry_policy.py` backoff + jitter + circuit breaker | "灰度/稳定性/回归" |
| `badcase_registry.py` + `nightly_harness.py` | "数据飞轮 / 持续迭代 / badcase 管理" |
| `.github/workflows/eval.yml` | "CI/CD 接入" / "自动回归" |