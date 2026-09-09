# 面试前 1 天冲刺 checklist
## 快手 AgentOps — Jul 24

---

## 今晚上（必须完成）

### ✅ 跑通代码（10 分钟）
```bash
cd d:\VscodeProject\repobugfix_complete_project
python tests/smoke_test_security.py
```
预期：32/32 PASS

### ✅ 过一遍自我介绍（30 分钟）
- 打印或手抄：30s / 60s / 90s 三个版本
- 对着镜子说 3 遍，找到卡顿的地方
- 不要背，要自然

### ✅ 过一遍 JD 关键词 ↔ 项目对照表（20 分钟）
见 `快手AgentOps面试准备.md` 第七节
重点看：
- "调用链追踪" → 回答 state_manager + audit_log
- "成本管控" → 回答分层拦截（缓存+熔断+沙箱）
- "回归测试" → 回答 AST 签名比对 + nightly CI

### ✅ 记住 2 个数字（5 分钟）
- **pass@1 从 0% → 30%**（QuixBugs）
- **token 成本节省 38%**（缓存命中场景）

### ✅ 记住 2 个 badcase 案例（20 分钟）
见 `docs/notes/BadcaseRegistry_面试话术.md`
- **Badcase #1**：边界条件漏检 → 评测集补 case + CoT 模板加检查
- **Badcase #2**：记忆投毒 → E-pool 质量门控 + α 路由器动态调整

---

## 明早（面试前 1 小时）

### ✅ 最后过一遍 3 个必答题（30 分钟）

**Q1：你觉得 AgentOps 和传统 MLOps 的核心区别是什么？**
> "MLOps 管的是模型（训练/部署/监控），AgentOps 管的是**行为**。模型输出是确定的，但 Agent 的输出是动态的、多步的、有幻觉风险的。所以 AgentOps 额外需要：工具调用的安全护栏、循环检测、记忆层的质量控制、OWASP ASI01-10 的防护。这些在传统 MLOps 里不存在。"

**Q2：如果让你从头设计快手的 Agent 质量评估体系，你会怎么做？**
见 `快手AgentOps面试准备.md` 第「Q11」，有完整答案。

**Q3：你的评测体系有哪些局限性？怎么改进？**
见 `快手AgentOps面试准备.md` 第「Q2」，有完整答案。

### ✅ 准备 2 个问面试官的问题（10 分钟）

**推荐问（展示你真的研究过）：**
> "你们现在 Agent 的评测集规模大概多大？用的是 pass@k 还是其他指标？"

**备选（展示技术视野）：**
> "你们 Agent 的可观测性现在做到什么粒度？有没有接 OpenTelemetry？"

---

## 面试现场

### 遇到不会的问题
- 先说"这个我没深入了解过，但我理解是……"
- 然后关联到你会的东西
- **绝对不要装懂，诚实 × 工程能力强 = 好印象**

### 被问到安全模块（百度/安全岗转过来的面试官）
- 回到 OWASP ASI01-10
- 重点说 ASI01（注入检测三层）、ASI07（审计哈希链）
- 红队 bypass 率 3.2% 是现成的数字

### 被问到 OpenTelemetry
> "我知道 OpenTelemetry 的 trace/span 模型，我们的 trajectory 就是手工实现的 trace，每个 agent 调用是一次 span。设计上是兼容的，后续可以接 OTLP 上报。"

---

## 材料索引（快速定位）

| 面试官可能问 | 看哪份材料 |
|---|---|
| 项目整体介绍 | `快手AgentOps面试准备.md` 第一节 |
| 评测体系怎么设计 | `快手AgentOps面试准备.md` 第二节 JD① |
| 可观测性怎么做 | `快手AgentOps面试准备.md` 第二节 JD② |
| 成本管控 | `快手AgentOps面试准备.md` 第二节 JD③ |
| 回归测试 | `快手AgentOps面试准备.md` 第二节 JD④ |
| Agent 核心机制 | `快手AgentOps面试准备.md` 第二节 JD⑤ |
| 系统设计（必问） | `快手AgentOps面试准备.md` Q11 |
| 局限性（展示成熟度） | `快手AgentOps面试准备.md` Q2 |
| 2 个真实 badcase | `BadcaseRegistry_面试话术.md` |
| 项目完全吃透 | `CodeFix-Agent项目完全吃透指南.md` |
| README（面试前再看一遍） | `README.md` 顶部数字区 |
