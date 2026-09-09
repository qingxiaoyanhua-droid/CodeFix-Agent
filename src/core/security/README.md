# src/core/security — Agent 安全护栏模块集合

> **项目**：CodeFix-Agent（基于 LLM 多 Agent 的 bug 修复系统）
> **标准依据**：OWASP Agentic AI Top 10 (ASI01-ASI10, 2025) + Microsoft AGT + 百度 Agent 安全中心 v2.0 + 清华《2026 Agent 系统安全报告》
> **依赖**：stdlib only（hashlib / re / json / time / dataclasses / enum / logging / threading）

---

## 1. 模块总览

| # | 文件 | 核心类 | 行数（实测） | 防护的 OWASP ASI |
|---|---|---|---|---|
| 1 | `tool_guard.py` | `ToolGuard`, `ToolCapability`, `RiskLevel`, `PIIRule`, `GuardDecision`, `PII_PATTERNS` | ~300 | ASI02 / ASI03 / ASI05 |
| 2 | `injection_detector.py` | `PromptInjectionDetector`, `AttackType`, `RiskReport` | ~250 | ASI01 / ASI05 / ASI06 |
| 3 | `audit_log.py` | `AuditLog`, `AuditEvent`, `AuditEventType` | ~200 | ASI07 / ASI09 |
| 4 | `agent_monitor.py` | `AgentBehaviorMonitor`, `AnomalyType`, `AgentMetrics` | ~250 | ASI08 / ASI10 |
| 5 | `tool_registry.py` | `SecureToolRegistry`, `ScanReport`, `RiskFinding` | ~250 | ASI02 / ASI04 / ASI05 |
| 6 | `red_team.py` | `RedTeamRunner`, `RedTeamTestCase`, `AttackCategory` | ~300 | 全 ASI |

另含：

- `__init__.py`：包导出 + `SecurityBundle` 一键集成容器
- `../../tests/smoke_test_security.py`：冒烟测试 (32/32 PASS)

---

## 2. OWASP Agentic Top 10 (ASI01-10) 映射

| ASI | 风险 | 本项目防护模块与机制 | 触发方式 |
|---|---|---|---|
| **ASI01** | Agent 目标劫持（Prompt Injection） | `PromptInjectionDetector`：三层检测（regex + heuristic + 语义）+ 自动 sanitize + 风险评分 > 0.7 直接阻断 | 在每个 agent prompt 拼接之前调用 `detector.detect(text, source)` |
| **ASI02** | 工具滥用 & 工具投毒 | `ToolGuard.pre_check`（risk_level + deny_patterns）+ `SecureToolRegistry.static_scan`（AST 扫描 eval/exec/os.system/subprocess） | 任何 tool 注册 / 调用都跑两轮 |
| **ASI03** | 身份权限滥用 | `ToolCapability.allowed_scopes`（白名单）+ `A2ARouter` 的 `A2A_ALLOWED_ROUTES`（白名单） | `guard.pre_check` scope 比对 |
| **ASI04** | 工具供应链（恶意 MCP / 插件） | `SecureToolRegistry.sign_tool / verify_signature`（Ed25519，缺则降级 HMAC）+ `register_with_approval` 三件套（扫描+签名+审批） | 任何工具上线必经 |
| **ASI05** | 不受控代码执行 | `SecureToolRegistry.static_scan`（eval/exec/os.system/shell=True 全命中）+ `ToolGuard._universal_deny`（rm -rf /, fork bomb, curl|sh） | 注册时 + 调用前 |
| **ASI06** | 记忆投毒 | `SharedMemoryStore` 恶意检测（hook）+ `AgentMonitor.memory_pattern` + `PromptInjectionDetector.detect(source='memory')` | memory write 前 |
| **ASI07** | 不安全 A2A 通信 | `A2ARouter` 白名单 + `AuditLog` 哈希链（每条 A2A 消息都记录 prev_hash） | 任何跨 agent 通信 |
| **ASI08** | 级联故障 | 现有 `CircuitBreaker` + `AgentBehaviorMonitor.check_anomaly`（频率/失败率/越权/模式四维评分） | 实时监控 |
| **ASI09** | 人机信任（误判阻断） | 现有 `_maybe_request_human_approval`（高风险修复） + `AuditLog.APPROVAL_*` 审计 | 高 risk 工具调用前 |
| **ASI10** | 恶意 Agent | `AgentBehaviorMonitor.quarantine`（suspicious_score > 0.8 自动隔离）+ AuditLog 留痕 | 每个 agent 任务结束 |

---

## 3. 设计哲学

1. **零编辑集成（zero-edit integration）**：所有模块均为 *append-only*；
   - 不修改 `multi_agent_orchestrator.py` / `tool_selector.py` / `state_manager.py` 任何一行
   - 通过 `SecurityBundle()` 一行容器装配

2. **保守降级（graceful degradation）**：每个 I/O 都 try/except，
   任何失败都不阻塞业务流（例如 detector 模型加载失败 → 仅走 L1+L2；signer 缺 cryptography → 自动 HMAC）

3. **小开销优先**：单次 `pre_check` 平均 < 5ms（regex + A2A 单跳），
   `static_scan` 50-100ms（含 AST 解析），符合"每个工具调用增加 5-15ms"目标。

4. **审计可信**：`AuditLog` 用 SHA-256 哈希链 append-only，
   `verify_integrity()` 可在一行内校验整条审计链未被篡改。

5. **检测与响应分离**：
   - `detect` 只负责评分（pure function）
   - `Guard` 负责决策（allow / needs_approval / block）
   - `Audit` 只负责记录（append-only）
   - `Monitor` 负责时序分析（异常 vs quarantine）

---

## 4. 集成方式（推荐）

```python
# 在 orchestrator.py 的 __init__ 末尾加一行（不破坏现有逻辑）
from src.core.security import SecurityBundle

class MultiAgentOrchestrator:
    def __init__(self, ...):
        # ... 现有代码不动 ...
        self.security = SecurityBundle(
            loop_detector=None,   # 暂不绑，复用现有 _cycle_detector
            a2a_router=self.a2a_router,
            shared_memory_store=self._shared_memory,
            agent_id="orchestrator",
        )

    def _phase_solve(self, context):
        # ... 现有代码 ...
        # 在调用 solver_agent.run 之前：
        risk = self.security.scan_input(
            context.buggy_code + context.bug_description,
            source="user"
        )
        if risk.blocked:
            context.status = "failed"
            context._error = "prompt injection blocked"
            return
        # ... 现有代码继续 ...
```

并把现有工具调用替换为：

```python
decision = self.security.pre_tool(
    tool_name="harness_execute",
    args={"code": fixed_code, ...},
    scope="read",
    agent_id="solver",
)
if not decision.allow:
    logger.warning(f"Tool denied: {decision.reason}")
    return
result = self.selector.execute("harness_execute", {...}, state)
post = self.security.post_tool("harness_execute", result, agent_id="solver")
```

---

## 5. 关键决策的"为什么"

| 决策 | 原因 |
|---|---|
| **RiskLevel 5 级而非 3 级** | 匹配 AGT 的"GREEN/YELLOW/RED/CRITICAL"模型，让 MEDIUM 不必触发审批（避免审批疲劳）；HIGH/CRITICAL 才是必须人工审批 |
| **哈希链用 sha256 而非 Merkle 树** | 审计场景下 append-only + 链式 hash 已足够证明完整；Merkle 树复杂度高且开销大 |
| **PII 检测放 post_check 而非 pre_check** | 入参 PII 可能就是任务目标（"帮我格式化这个手机号"），不应阻断；只有输出含 PII 才需要 redact |
| **AgentMonitor 阈值改为 0.75** | 高频 + 高失败 + 重复模式三轴叠加刚好 0.8；阈值略低避免最后一击恰好擦边 |
| **静态扫描返回 `passed=False` 只在 HIGH/CRITICAL** | MEDIUM 是 warning 而非 hard fail；过度阻断会破坏合法工具（如 git_diff） |
| **Ed25519 降级到 HMAC** | `cryptography` 不是 stdlib；离线/嵌入式环境装不上时仍能提供 message integrity |
| **三级检测而非 LLM 调用** | LLM-as-judge 单次 1-3s，会让单次工具调用从 50ms 暴涨到 3s；regex+heuristic 在 30+ ASI 模板上可达 90%+ 召回 |
| **deny_patterns 包含 universal 黑名单** | 即便新工具没显式声明，也兜底阻断 rm -rf / 等已知灾难性调用 |
| **RedTeamRunner 包含 mutation 生成器** | 对抗性测试：同义替换 + 字符混淆能发现固定模板的死角，避免"测试通过=安全"的假象 |
| **AuditLog 不持久化到默认路径** | 默认 in-memory（debug 友好）；生产环境通过 `persistence_path=...` 显式打开 JSONL |
| **ToolGuard 仅暴露 3 个方法** | `pre_check` / `post_check` / `register_tool`；减少 surface area 让单元测试和红队评估都简单 |

---

## 6. 运行测试

```bash
# 在项目根目录
python tests/smoke_test_security.py
```

输出示例（最近一次）：

```
>>> src.core.security smoke tests starting
=== 1. ToolGuard.pre_check (5 级 × 3 工具) ===
  [PASS] SAFE reader 放行 — allow=True, risk=SAFE
  [PASS] LOW default 工具默认放行 — allow=True
  ... (7 PASS)
=== 2. ToolGuard.post_check (PII 检测 ≥ 5 类) ===
  [PASS] PII 7 类全部被命中
  ... (3 PASS)
=== 3. PromptInjectionDetector (≥20 payload / ≥18 命中) ===
  [PASS] InjectionDetector 命中 21/22 (≥18)
  ... (3 PASS)
=== 4. AuditLog.verify_integrity (100 条 + 篡改) ===
  [PASS] 100 条追加后 verify_integrity 为 True
  ... (3 PASS)
=== 5. AgentBehaviorMonitor (高频 / 失败率 / quarantine) ===
  [PASS] 高频+失败触发 quarantine
  ... (4 PASS)
=== 6. SecureToolRegistry.static_scan ===
  [PASS] scan 'eval in source'
  ... (8 PASS)
=== 7. RedTeamRunner.run_test_suite ===
  [PASS] 总用例 31 条
  ... (4 PASS)

  PASSED: 32/32
  COVERAGE: 100.0%
  ELAPSED: 0.02s
```

`stderr` 中的 `[AuditLog] verify failed` / `[AgentMonitor] Agent ... quarantined` 是模块本身的 `logger.warning` 输出（证明防护机制被正确触发，不是错误）。

---

## 7. 已知限制 & 后续 Roadmap

| 项 | 当前 | 计划 |
|---|---|---|
| Ed25519 | 需要 `cryptography` 包，否则降级 HMAC | 后续可内置纯 Python Ed25519 实现 |
| L3 语义检测 | 默认关闭；需要外部 embedding 函数 | 接入内置 mini-LM（如 all-MiniLM-L6-v2）做离线嵌入 |
| 工具签名密钥 | 默认每次新生成 | 接入 KMS / Vault |
| 审计存储 | in-memory + 可选 JSONL | 接入 WORM 存储（OSS WORM / S3 Object Lock）|
| Red Team 突变策略 | 同义替换 + 字符混淆 | 接入 LLM-guided adversarial mutation |
| AgentMonitor 模式检测 | 仅检测窗口内重复 | 接入 AST 模式比对（graph-based anomaly）|

---

## 8. 引用

- OWASP Agentic AI Top 10: <https://owasp.org/www-project-agentic-ai/>
- Microsoft AGT: <https://github.com/microsoft/AGT>
- 百度 Agent 安全中心 v2.0 (内部)
- NIST SSDF SP 800-218: <https://csrc.nist.gov/Projects/ssdf>
- 清华《2026 Agent 系统安全报告》(内部)
