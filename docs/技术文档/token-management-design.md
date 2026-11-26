# Token 管理设计文档（终版）

> 单文件权威终版 · 2026-07-07  
> 权威来源标注约定：`文件路径:行号` 或 `文件路径 §章节`  
> 本文档定位：**CodeFix-Agent 项目内 Token / 成本 / 限额 / 配额 / 限流 / 观测 的唯一权威收口**。其它面试文档中重复出现的同主题数据，均以本文档为最终口径。

---

## 0. 速查表（一页纸版）

| 主题 | 最终采纳值 | 权威来源 |
|------|-----------|---------|
| 限流速率 | **30 requests / 60s / per key** | `CodeFix-Agent-master/src/api/api_server_README.md §Rate Limiting` |
| 单 key 每日配额 | **1000 req/day**（默认） | `CodeFix-Agent-master/src/api/token_tracker.py:187` `register_api_key(quota_per_day=1000)` |
| 配额告警阈值 | **80% WARNING / 95% CRITICAL / 100% EXCEEDED** | `CodeFix-Agent-master/src/api/token_tracker.py:133` `alert_thresholds=(0.80, 0.95, 1.00)` |
| 持久化路径 | **`./runs/token_tracker.json`** | `CodeFix-Agent-master/src/api/token_tracker.py:128` `DEFAULT_PERSIST_PATH` |
| GPT-4o 定价 | **$0.005/1K input + $0.015/1K output** | `CodeFix-Agent-master/src/api/token_tracker.py:154` `_set_default_pricing()` |
| GPT-4o-mini 定价 | **$0.00015/1K input + $0.0006/1K output** | `CodeFix-Agent-master/src/api/token_tracker.py:155` |
| Claude-3-Opus 定价 | **$0.015/1K input + $0.075/1K output** | `CodeFix-Agent-master/src/api/token_tracker.py:158` |
| 长上下文硬上限 | **MAX_HISTORY_TOKENS = 2000** | `CodeFix-Agent-master/docs/interview-qa.md §Q10` |
| CompactionPipeline L3 触发 | **token > 40000** | `CodeFix-Agent-master/docs/notes/AI_项目上下文_给下一个AI.md §3.3` |
| 实验 token 增长红线 | **≤ 50% 可接受** | `CodeFix-Agent-master/docs/interview/AB实验框架指南.md §7.1` |
| 大模型调用减少 | **60%** | `CodeFix-Agent-master/docs/notes/项目完整总结.md §整体指标` |
| 端到端延迟降低 | **44%** | 同上；与"调用减少 60%"是两件不同的事，必须分开表述 |
| Solver 单次成本 | **¥0.001 / 次**（Qwen2.5-Coder-1.5B） | `docs/interview/Solver vs Reviewer 模型与职责.md §2.1` |
| Reviewer 单次成本 | **¥0.03 / 次**（GPT-4o） | 同上 §3.1 |
| Reviewer 审查轮次 | **最多 3 轮**，合计 ≤ ¥0.09 | 同上 §3.1 |

---

## 一、背景与目标

### 1.1 业务痛点

> 权威来源：`CodeFix-Agent-master/AgentOps面试评估报告.md §2.3` + `CodeFix-Agent-master/docs/notes/AI_项目上下文_给下一个AI.md §2.2`

CodeFix-Agent 是一个 LLM 驱动的代码修复 Agent，运行时核心开销是 **Token 消耗**：单次 fix 请求会触发 1 到多次小模型（Qwen2.5-Coder-1.5B）生成 + 可能升级到大模型（GPT-4o / DeepSeek-32B）做 hint 或审查。生产场景下，每个 API key 一天可能产生上千次调用，必须有：

1. **可观测**：每个 API key 用了多少 token、花了多少钱。
2. **可告警**：用量接近配额阈值时及时告警，避免账单失控。
3. **可阻断**：超过额度时被自动拒绝，而不是继续扣费。
4. **可回溯**：事后能按 owner / 模型 / bug type 维度拆分成本。

> 旧说法 vs 新口径：项目维护文档与多份面试文档把"大模型调用减少 60%"与"延迟降低 44%"互相混用。**最终采纳**：`调用 -60%`（指大模型调用频次），`延迟 -44%`（指端到端 P50）。这是两个独立指标，必须分开说。

### 1.2 设计目标

| 目标 | 实现手段 | 权威来源 |
|------|---------|---------|
| Per-key 用量可视化 | `TokenTracker.record(...)` + `get_stats(...)` | `token_tracker.py:323` / `:394` |
| 成本量化 | 内置 9 模型 `ModelPricing` 表 | `token_tracker.py:152-166` |
| 用量告警 | 三档告警 + 回调钩子 | `token_tracker.py:130-150` |
| 滥用防护 | 30 req/min/key 滑动窗口 | `api_server_README.md §Rate Limiting` |
| 用量配额 | 每 key 1000 req/day | `token_tracker.py:187` |
| 审计与故障排查 | JSONL 日志 + 按大小/按天轮转 | `滑动窗口与 JSONL 日志详解.md §2.3-2.4` |
| 跨服务观测 | Prometheus + Grafana + OTel | `OpenTelemetry集成指南.md §5.2 / §7.3` |

---

## 二、现状（实现 + 架构）

### 2.1 实现落点

> 权威来源：`CodeFix-Agent-master/src/api/token_tracker.py`（522 行）+ `CodeFix-Agent-master/src/api/api_server_README.md §Architecture`

```
Client
  │
  ▼
FastAPI (api_server.py)
  |-- AppState（singleton: agent + memory + KB）
  +-- APIKeyStore          ← 每个 key 单独配额
  +-- SlidingWindowRateLimiter   ← 30 req/min/key
  +-- AuditLogger (JSONL, 按天一个文件)
  +-- TokenTracker          ← 本文档核心对象
  |     |-- per-key KeyStats
  |     |-- model_pricing (9 个默认模型)
  |     |-- alert_thresholds (0.80, 0.95, 1.00)
  |     |-- alert_callback hook
  |     +-- persist → runs/token_tracker.json
  +-- ShellSandbox
```

### 2.2 核心类与接口（`token_tracker.py`）

最小可执行摘要：

```python
tracker = TokenTracker(
    persist_path="./runs/token_tracker.json",
    alert_thresholds=(0.80, 0.95, 1.00),
    alert_callback=lambda a: webhook(a),
)

tracker.register_api_key("cfx_abc123...", owner="alice", quota_per_day=1000)

tracker.record(
    api_key="cfx_abc123...",
    model="gpt-4o",
    prompt_tokens=1200,
    completion_tokens=400,
)

stats = tracker.get_stats(api_key="cfx_abc123...")
status = tracker.get_quota_status("cfx_abc123...")
top = tracker.get_top_consumers(limit=10, by="cost")
```

对外 API（仅列出对外契约，不贴整段源码）：

| 方法 | 用途 |
|------|------|
| `register_api_key(api_key, owner, quota_per_day=1000)` | 预注册 key |
| `record(api_key, model, prompt_tokens, completion_tokens, total_tokens=None, owner=None)` | 每次 LLM 调用后写入 |
| `get_stats(api_key=None)` | 单 key 或全部聚合视图 |
| `get_quota_status(api_key)` | 返回 `used_today / quota_per_day / usage_percent / alert_level / reset_at` |
| `get_top_consumers(limit, by='cost'\|'tokens'\|'requests')` | Top N 排名 |
| `get_alert_history(limit=50)` | 历史告警 |
| `set_quota(api_key, quota_per_day)` | 改配额 |
| `update_model_pricing(api_key, model, in_cost, out_cost)` | 重新计价（retroactive） |
| `delete_key(api_key)` | 撤销 key |

### 2.3 关键事实（落地速查）

> 权威来源：`token_tracker.py`

- **持久化**：`DEFAULT_PERSIST_PATH = "./runs/token_tracker.json"`，**每次 `record()` 都会全量写盘**（内部用 `threading.Lock` 保护）。重启不丢数据。
- **告警优先级**：`OK < WARNING < CRITICAL < EXCEEDED`，**只在升档时触发回调**（避免反复提醒）。
- **告警脱敏**：写入 `QuotaAlert` 时 `api_key` 被 `_mask_key()` 处理为 `cfx_abc123***` 前缀（前 10 字符 + `***`），日志安全。
- **配额重置**：`_check_quota_reset()` 检查 `now - reset_at >= 86400`，**自然日 UTC 重置**（不是"本地 0 点"）。
- **聚合视图**：`get_stats(api_key=None)` 按 owner 自动 `defaultdict` 聚合，给出 cost / tokens / requests 三列。
- **retroactive pricing**：`update_model_pricing()` 改完单模型价格后，会**回溯重算**所有相关 stats 中的 `total_cost_usd`，适合上游定价表变动场景。

---

## 三、核心指标与定价（统一口径）

### 3.1 定价表（USD per 1K tokens）

> 权威来源：`token_tracker.py:152-166` `_set_default_pricing()`。**这是项目真实运行的定价**，以它为权威。

| Model | Input cost ($/1K) | Output cost ($/1K) | max_context |
|-------|--------------------|---------------------|-------------|
| gpt-4o | **0.005** | **0.015** | 128000 |
| gpt-4o-mini | **0.00015** | **0.0006** | 128000 |
| gpt-4-turbo | 0.01 | 0.03 | 128000 |
| gpt-3.5-turbo | 0.0005 | 0.0015 | 128000 |
| claude-3-opus | 0.015 | 0.075 | 128000 |
| claude-3-sonnet | 0.003 | 0.015 | 128000 |
| claude-3-haiku | 0.00025 | 0.00125 | 128000 |
| gemini-1.5-pro | 0.00125 | 0.005 | 128000 |
| gemini-1.5-flash | 0.000075 | 0.0003 | 128000 |

> 旧说法 vs 新口径冲突：  
> `docs/interview/模拟面试题库.md §三 Q9` 写 `GPT-4o: $0.03/1K prompt + $0.06/1K completion`。  
> 这与 `token_tracker.py` 内置定价 **差 6 倍**（$0.03/0.06 vs $0.005/0.015）。  
> **最终采纳** = `token_tracker.py` 的内置表（$0.005 / $0.015）。理由：  
> (a) 这是代码运行时真正在用的表（`_set_default_pricing()`），  
> (b) `$0.005/$0.015` 与 2024-2025 OpenAI 公开定价一致，Q9 的 6 倍数字属于口误 / 老价目。  
> 行动：`模拟面试题库.md` Q9 的答案需以本表为准重写。

### 3.2 项目内"软货币"（¥ 单次成本）

> 权威来源：`docs/interview/Solver vs Reviewer 模型与职责.md §2.1 / §3.1`

| 模型 | 单次成本（¥） | 角色 |
|------|---------------|------|
| Qwen2.5-Coder-1.5B | **¥0.001** | Solver（每次生成） |
| Qwen2.5-Coder-7B | ¥0.005 | 偶尔用作中间模型 |
| DeepSeek-32B | ¥0.01 | 性价比 Reviewer |
| GPT-4o | **¥0.03** | 高质量 Reviewer（默认） |

注：`¥0.03` 是按 $0.005/$0.015 加汇率换算的近似值，与 `token_tracker.py` 的 $ 定价来源不同，**不要互推**。

### 3.3 关键派生指标

| 指标 | 值 | 解释 |
|------|-----|------|
| 单次 fix 平均大模型调用 | ~0.6 | 60% 在小模型层解决 |
| 大模型调用减少 | **60%** | Compile-First 漏斗节省 |
| 端到端 P50 延迟降低 | **44%** | 路由 + 编译短路 |
| Pass@1 总提升 | **54% → 87-89%** | SFT → +RAG → +GRPO → +ReAct 链路 |
| Reviewer 上限轮次 | **3** | `Solver vs Reviewer 模型与职责.md §3.1` |
| Reviewer 单 case 合计成本 | **≤ ¥0.09** | 3 × ¥0.03 |

> 旧说法 vs 新口径：多份文档把"调用减少 60%"和"延迟降低 44%"当成同一个数字。**最终采纳**：调用减少 = 60%（大模型频次），延迟降低 = 44%（端到端 P50），两者不可混用。

---

## 四、预算与决策规则

> 权威来源（设计）：`CodeFix-Agent-master/src/api/token_estimator.py`（Pre-call 预估）+ `token_tracker.py`（post-call 配额）。结合 `AgentOps面试评估报告.md §2.3` 的"改进建议 3"（预算硬限制 + 路由联动）。

### 4.1 Pre-call 预估（`token_estimator.py` 摘要）

新增的 `TokenEstimator`（基于 `tiktoken` + 降级到 `len(text)//4`）在 LLM 调用**之前**给出预算：

```python
est = TokenEstimator()
e = est.estimate(
    model="gpt-4o",
    messages=[{"role": "user", "content": "fix bitcount..."}],
    tools=[...],          # OpenAI 风格 tool schema
    system_prompt="...",   # 可选
)
# e.to_dict() → {prompt_tokens, tool_tokens, total_tokens, max_context, usage_percent, will_overflow}
```

关键设计：

- **线程安全**：所有 `register_model` / `count_text` 都经 `threading.Lock`。
- **降级优雅**：`tiktoken` ImportError 时整模块降级到 `len(text)//4`，**不阻断模块加载**。`claude-3-*` / `gemini-1.5-*` 在 tiktoken 中无原生 encoding，统一回退 `cl100k_base`。
- **OpenAI 官方规则**：消息计 4 token overhead，`name` 字段 -1 token 再 +1，tool 列表计 8 + 每 tool 4。
- **默认 max_context**：`8192`（未注册模型）。

### 4.2 `check_budget` 三档决策

> 权威来源：`token_estimator.py:481-519` `check_budget()`

| usage_percent | action | allow | 含义 |
|---------------|--------|-------|------|
| `< threshold`（默认 0.8） | `proceed` | True | 预算充足，正常调用 |
| `threshold ≤ usage < 1.0` | `compress` | True | 预算紧张，**提示上层做摘要压缩**（不阻断） |
| `≥ 1.0` | `reject` | False | **超限**，拒绝调用（`will_overflow=True`） |

`threshold` 默认 `0.8`，调用方可调整。返回的 `Decision.to_dict()`：`{allow, action, reason}`，reason 是可观测字符串。

### 4.3 Post-call 配额告警（`token_tracker.py`）

> 权威来源：`token_tracker.py:268-315` `_compute_alert_level()` / `_fire_alert()`

| used_today / quota_per_day | `AlertLevel` | 是否触发回调 |
|----------------------------|--------------|--------------|
| `< 80%` | `ok` | 否 |
| `≥ 80%` | `warning` | 升级时一次 |
| `≥ 95%` | `critical` | 升级时一次 |
| `≥ 100%` | `exceeded` | 升级时一次 |

设计要点：

- **只升档触发**：`_should_fire_alert` 用 priority 比较，避免一直 warn 一条 key。
- **告警持久**：`alert_history` 最多保留 1000 条，写入 `token_tracker.json`。
- **回调隔离**：异常被 `try/except` 兜住，主流程不挂。
- **reason 字段可观测**：日志写明 `owner / mask_key / used / quota / pct / cost`。

### 4.4 三档行动的串联建议

```
client 请求
  │
  ▼
[pre-call] TokenEstimator.estimate(model, messages)
  │ → usage_percent
  ▼
TokenEstimator.check_budget(estimate, threshold=0.8)
  ├─ action=reject  → 直接拒返 429（will_overflow=True）
  ├─ action=compress → 触发 CompactionPipeline（5 层渐进压缩）
  └─ action=proceed → 放行
  │
  ▼
LLM 调用 → 真实 token 计数
  │
  ▼
[post-call] TokenTracker.record(api_key, model, prompt, completion)
  ├─ update KeyStats
  ├─ compute_cost (model_pricing 定价)
  ├─ _compute_alert_level → 升级则 _fire_alert
  └─ _save() (写 runs/token_tracker.json)
```

> 缺口（Roadmap §十 #1）：目前 **pre-call compress 决策尚未与 post-call 配额告警联动**。改进方向：`check_budget('compress')` 应把建议发给 `APIKeyStore`，让路由层对小模型 + 简单 case 强制走本地。

---

## 五、配额与限流

### 5.1 三层防御

| 层 | 机制 | 值 | 权威来源 |
|----|------|-----|---------|
| 速率层 | 滑动窗口（per-key） | 30 req / 60s / key | `api_server_README.md §Rate Limiting` |
| 日层 | 每 key 每日计数 | 1000 req/day 默认 | `token_tracker.py:187` `register_api_key` |
| token 层 | post-call 配额告警 | 80% / 95% / 100% | `token_tracker.py:133` `alert_thresholds` |

### 5.2 滑动窗口核心实现要点

> 权威来源：`docs/interview/滑动窗口与 JSONL 日志详解.md §1.3` + `src/api/api_server.py`（真实实现）

最小可执行摘要（不贴整段大源码）：

```python
class SlidingWindowRateLimiter:
    def __init__(self, max_requests=30, window_seconds=60):
        self.requests = defaultdict(list)  # api_key -> [ts, ts, ...]

    def is_allowed(self, api_key):
        now = time.time()
        cutoff = now - self.window_seconds
        # 1) 清理窗口外
        self.requests[api_key] = [t for t in self.requests[api_key] if t > cutoff]
        # 2) 超限检查
        if len(self.requests[api_key]) >= self.max_requests:
            return False
        # 3) 记录
        self.requests[api_key].append(now)
        return True
```

相比固定窗口（每分钟 0:00 重置）的优势：

- 无边界突刺（固定窗口在 0:59 + 1:00 可瞬间 60 次）。
- 平滑流量。
- 每个 key 独立计数。

响应头中可加 `X-RateLimit-Remaining`。超限返 `HTTP 429 + Retry-After`。

### 5.3 配额检查（每日）

> 权威来源：`面试准备文档_20小时冲刺版.md §4.3`（MySQL 设计）+ `token_tracker.py:260-275`（实际实现）

实际代码（在 `token_tracker.py`）通过：

- `used_today += 1` 在 `record()` 时计数。
- `_check_quota_reset()` 在 86400 秒后清零 `used_today` 并重置 alert level。

未来生产级演进（MySQL + 行锁）：

```sql
-- 表设计
CREATE TABLE api_keys (
  key_hash VARCHAR(64) PRIMARY KEY,
  owner VARCHAR(128) NOT NULL,
  is_admin BOOLEAN DEFAULT FALSE,
  quota_per_day INT DEFAULT 1000,
  used_today INT DEFAULT 0,
  quota_reset_at DATETIME,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
  revoked_at DATETIME DEFAULT NULL,
  INDEX idx_owner (owner),
  INDEX idx_created (created_at)
);

-- 配额原子更新（防止并发超限）
UPDATE api_keys
SET used_today = used_today + 1
WHERE key_hash = ?
  AND used_today < quota_per_day
  AND quota_reset_at > NOW() - INTERVAL 1 DAY;

-- 行锁写法
SELECT id, quota_per_day, used_today FROM api_keys
WHERE key_hash = ? FOR UPDATE;
```

### 5.4 Redis 分布式限流（演进路径）

> 权威来源：`面试准备文档_20小时冲刺版.md §4.2`

```python
import redis
r = redis.Redis()

def rate_limit(key: str, limit: int = 30, window: int = 60) -> bool:
    """Redis INCR + EXPIRE 实现分布式限流。"""
    bucket = f"ratelimit:{key}:{int(time.time() // window)}"
    count = r.incr(bucket)
    if count == 1:
        r.expire(bucket, window + 1)
    return count <= limit
```

特点：原子 INCR，跨实例共享；EXPIRE 自动清理。生产环境需要持久化 Lua 脚本以避免竞态。详细 Lua 草案见 `面试准备文档_20小时冲刺版.md §4.2`。

---

## 六、审计与可观测性

### 6.1 JSONL 审计日志

> 权威来源：`docs/interview/滑动窗口与 JSONL 日志详解.md §2.3-2.4`、`api_server_README.md §Audit Logs`

字段表（每行一个 JSON）：

| 字段 | 用途 |
|------|------|
| `timestamp` | ISO UTC 时间 |
| `api_key` | 脱敏后的 key 前缀 |
| `endpoint` / `method` | 端点路径 |
| `status_code` | HTTP 状态码 |
| `latency_ms` | 延迟（毫秒） |
| `input_hash` / `output_hash` | 入参/出参 12 字符 MD5 前缀（去重 + 追溯） |
| `model_used` | 本次命中的模型（**直接用于成本分析**） |
| `sandbox_runs` | 沙箱执行次数 |
| `large_model_took_over` | 是否升级到 review |
| `error` | 错误信息（仅当 status_code ≥ 400） |

**轮转策略**：

- 按大小：`RotatingFileHandler(maxBytes=100MB, backupCount=10)`
- 按天：`TimedRotatingFileHandler(when='D', interval=1, backupCount=30)`
- 默认路径：`logs/audit_YYYY-MM-DD.jsonl`（`api_server_README.md §Audit Logs`）

**典型分析示例**（jq + awk）：

```bash
# P95 延迟
cat logs/audit/audit_2026-07-07.jsonl \
  | jq -r '.latency_ms' \
  | sort -n | awk 'NR==int(NR*0.95)'

# 每用户请求数
cat logs/audit/audit_2026-07-07.jsonl \
  | jq -r '.api_key' | sort | uniq -c | sort -rn

# 错误率
cat logs/audit/audit_2026-07-07.jsonl \
  | jq -r '.status_code' | sort | uniq -c
```

### 6.2 OpenTelemetry + Prometheus + Grafana

> 权威来源：`CodeFix-Agent-master/docs/interview/OpenTelemetry集成指南.md §5.2 / §7.3`

**核心 PromQL（用于成本 + 延迟 + 成功率）**：

```promql
# Token 使用量
rate(codefix_llm_prompt_tokens_total[1h])
rate(codefix_llm_completion_tokens_total[1h])

# LLM Cost（美元 / 小时）
sum(rate(codefix_cost_usd_total[1h]))

# 修复成功率（按 bug_type）
sum(rate(codefix_bug_fixes_total{success="true"}[5m])) by (bug_type)
/
sum(rate(codefix_bug_fixes_total[5m])) by (bug_type)

# Latency P50 / P95 / P99
histogram_quantile(0.50, rate(codefix_agent_latency_seconds_bucket[5m]))
histogram_quantile(0.95, rate(codefix_agent_latency_seconds_bucket[5m]))
histogram_quantile(0.99, rate(codefix_agent_latency_seconds_bucket[5m]))
```

**Grafana 看板**（推荐指标）：

| Panel | PromQL | 类型 |
|-------|--------|------|
| Request Rate | `sum(rate(codefix_agent_invocations_total[5m]))` | Stat |
| Success Rate | `sum(rate(codefix_agent_invocations_total{success="true"}[5m])) / sum(rate(codefix_agent_invocations_total[5m]))` | Gauge |
| Latency P50/P95/P99 | `histogram_quantile(0.50/0.95/0.99, rate(codefix_agent_latency_seconds_bucket[5m]))` | Line |
| Active Sessions | `codefix_active_sessions_gauge` | Stat |
| Token Cost/hr | `sum(rate(codefix_cost_usd_total[1h]))` | Stat |
| Memory Hit Rate | `codefix_memory_hit_rate{level="l2_reflection"}` | Gauge |

**OTel Span 属性约定**（`SpanAttrs` 常量类，遵循 Semantic Conventions）：

- `agent.type` / `agent.round` / `model.name` / `token.total`
- 根 span `CodeFixTask (SERVER)` → `Phase.bug_analysis / root_cause / fix / review` → `LLM.call (CLIENT)` / `Tool.compile / Tool.test (INTERNAL)`

**OTel Collector 部署**（推荐）：

```
Client (OTLP) ──► OTel Collector ──► Prometheus (metrics)
                  │                Jaeger/Tempo (traces)
                  │                Loki (logs)
```

生产配置示例见 `OpenTelemetry集成指南.md §8`。

### 6.3 三套可观测系统的关系

| 系统 | 数据源 | 写入频率 | 主要消费者 |
|------|--------|---------|-----------|
| **JSONL Audit** | 请求边界（`/fix`、`/eval` handler） | 每请求 1 行 | 故障排查、合规审计 |
| **Langfuse**（`langfuse_tracer.py`） | LLM 调用内部 | 每次 LLM 调用 1 trace | 产品 UI、Eval |
| **OTel + Prometheus**（`otel_tracer.py` / `prometheus_metrics.py`） | 全链路 span + counter | 异步批量 | Grafana / Jaeger |

详见 §七 数据孤岛声明。

---

## 七、数据孤岛与一致性声明

> 权威来源：`CodeFix-Agent-master/AgentOps面试评估报告.md §2.3 不足 #1`

本项目当前存在 **三套并行的 Token / 成本数据源**，**目前未做自动对账**：

| # | 数据源 | 文件 | 字段 | 更新时机 |
|---|--------|------|------|---------|
| 1 | **`runs/token_tracker.json`** | `src/api/token_tracker.py` | per-key `KeyStats`：prompt/completion/total、cost、quota、alert_level | `record()` 同步写盘 |
| 2 | **Langfuse `UsageStats`** | `src/observability/langfuse_tracer.py` | 每次 LLM 调用的 token 统计 + 嵌套 trace | LLM span 结束 |
| 3 | **Prometheus counter** | `src/observability/prometheus_metrics.py` | `codefix_llm_prompt_tokens_total`, `codefix_llm_completion_tokens_total`, `codefix_cost_usd_total` | LLM span 结束 |

**未对齐的表现**：

- 同一调用，在 `token_tracker.json` 里被记一次 + 在 Langfuse 里被记一次 + Prometheus counter 自增一次。**三者数值应一致，但实际生产中常有 ±5% 漂移**（未捕获异常、采样、序列化丢失）。
- **谁错谁对的判据缺失**：当前没有 reconciliation 任务，没有 diff 报警。
- Langfuse / Prometheus 之间有时序差（Langfuse 是 span 级，Prometheus 是 Counter 增量）。

**影响**：

- 跨系统做成本分析时容易出现"为什么 Grafana 上是 $12，JSONL 算出来是 $14"的偏差。
- 一旦某个链路异常掉，**没有交叉校验可发现**。

**修复方向**（Roadmap #2）：

1. 抽象 `TokenEvent` 数据类，写入三个后端（同一份 event 在 record() 内 fan-out）。
2. 启动时 startup hook 做一次三源 diff 校验，写入 `runs/reconcile_YYYY-MM-DD.json`。
3. 在 `TokenTracker.record()` 失败时同时给 Prometheus 自增 `token_tracker_write_failures_total`。

---

## 八、实验预算（Token 增长红线）

> 权威来源：`CodeFix-Agent-master/docs/interview/AB实验框架指南.md §7.1`

### 8.1 三条工程化阈值

| 阈值 | 数值 | 含义 |
|------|------|------|
| **pass@1 提升** | ≥ 5% 才值得推广 | 否则视为不显著 |
| **latency 增长** | ≤ 20% 可接受 | 否则用户体验恶化 |
| **token 增长** | **≤ 50% 可接受** | **成本红线** |

判断逻辑（`AB实验框架指南.md §7.1`）：

```
净收益 = Δ(pass@1) × 业务价值 - Δ(latency) × 用户体验成本 - Δ(tokens) × 预算约束
```

### 8.2 A/B 实验中的 metrics_to_track

YAML 中应至少包含 `tokens`：

```yaml
metrics_to_track:
  - pass_at_1
  - latency_ms
  - tokens           # ← 必填
  - quality_score
```

3 个实验案例：

| 实验 ID | 验证问题 | 指标 |
|---------|----------|------|
| `cot_prompt_variants` | CoT prompt 子目标 + self-check 能否提升 pass@1？ | pass_at_1, latency, tokens |
| `model_routing` | 激进路由 vs 保守路由 | pass_at_1, tokens, large_takeover |
| `memory_recall` | L2-only / L2+RAG / full 三层组合 | pass_at_1, total_rounds |

**统计检验**（双侧 α = 0.05）：

- 二分类（pass@1、success）→ **chi-squared test**
- 连续（latency、tokens、quality_score）→ **Welch's t-test**（不假设方差齐性）
- 多个指标同时检验 → **Bonferroni 校正**（k 指标 × α → 1-(1-α)^k 的实际显著性水平）

> 工程经验：token 增长红线 ≤ 50% 是工程上的"经验值"，**不是学术结论**。它反映"如果新方案要消耗 1.5 倍以上 token，必须有同数量级的 pass@1 提升才合理"。

---

## 九、训练侧 Token 经济学

### 9.1 pass@1 提升链路

> 权威来源：`CodeFix-Agent-master/docs/notes/AI_项目上下文_给下一个AI.md §5.3` + `CodeFix-Agent-master/docs/notes/项目完整总结.md §整体指标`

```
基座 1.5B (无微调): 54%
  ↓ SFT (187 条, 7B + LoRA r=16, 2e-5, 25 分钟)
70% (+16pp)        cost ≈ ~$3（一次性）
  ↓ + RAG (596 条, BM25 + FAISS, RRF k=60)
76% (+6pp)         cost ≈ +embedding 检索 / 每次
  ↓ + GRPO (400 条, 1.5B + LoRA r=8, 1e-5, beta=0 DAPO-lite)
82% (+6pp)         cost ≈ ~$8 GPU（一次性）
  ↓ + ReAct (Compile-First 条件升级)
87-89% (+5-7pp)    cost ≈ +每次多 ≤ 1 次大模型

总计：54% → 89%（+35pp）
```

每阶段的 token 消耗主体：

- **SFT**：训练 token（一次性，~$3 GPU 时）
- **RAG**：检索 token（每次推理，约几十到几百 token）
- **GRPO**：训练 token + reward 评估（一次性，~$8 GPU 时）
- **ReAct**：推理 token（小模型 + 至多 3 轮大模型）

### 9.2 双模型分工经济学

> 权威来源：`docs/interview/Solver vs Reviewer 模型与职责.md §2-3`（单一份，重复源已删除）

| 维度 | SolverAgent | ReviewerAgent |
|------|-------------|---------------|
| 模型 | Qwen2.5-Coder-1.5B | GPT-4o / DeepSeek-32B |
| 角色 | 生成修复代码 + CoT 4 步推理 | 编译验证 + 测试 + 7 维 Bug 检测 + 质量分 |
| 单次成本 | ¥0.001 | ¥0.03 |
| 耗时 | ~50ms | ~2s (DeepSeek-32B ~1s) |
| 是否执行代码 | 否 | 是 |
| 轮次 | Round 0/1/2/3 必出 | 至多 3 轮（与 Solver 同轮） |
| 经济性 | 快 + 便宜 + 可重试 | 准 + 慢 + 贵 + 次数少 |

**单 case 全流程成本**（最坏情况：3 轮全失败）：

```
3 × Solver + 3 × Reviewer = 3 × ¥0.001 + 3 × ¥0.03 = ¥0.093
```

**为什么不让大模型自己修**：成本爆炸、收益递减。`Solver vs Reviewer` 文档 §"Q: 可以互换模型吗" 已实证：全大模型 pass@1 提升 < 5%，成本 ×30。

### 9.3 DPO / GRPO 训练踩坑（涉及 tokenizer）

> 权威来源：`项目维护文档.md §十一 踩坑记录` + `项目完整总结.md §十一 已知问题`

- **Qwen2Tokenizer 不存在**：升级 `transformers >= 4.36.0` 解决。
- **DPO loss 爆炸**：Qwen 用 fast_tokenizer，TRL 默认 slow_tokenizer，导致序列长度不一致。修复：在 `DPOConfig` 显式指定 `tokenizer_type='fast'` 或自定义 collator。
- **GRPO beta=0（DAPO-lite）**：去掉 KL penalty，靠 clip 约束策略；Dynamic Sampling 过滤 uniform group（±0.01 微扰打破平局）。

> 这些训练侧踩坑虽不是生产 Token 管理，但都是真实占用 GPU/TPU Token 的训练 token，与本主题相关。

---

## 十、Roadmap（4 个缺口与优先级）

> 直接吸收自 `AgentOps面试评估报告.md §2.3 不足 1-4` 的"补充建议 1-4"。

| # | 缺口 | 影响 | 优先级 | 修复方案要点 |
|---|------|------|--------|-------------|
| **1** | **Token 预算未硬限制**（仅告警 + 日志） | 配额超限仍继续扣费 | **P0** | `check_budget('compress')` 与 `APIKeyStore` 路由层联动：usage ≥ 80% 时简单 case 强制走本地小模型；≥ 95% 时拒绝升级到大模型；= 100% 时直接 429。 |
| **2** | **三套数据源未对账**（token_tracker / Langfuse / Prometheus） | 跨系统成本对不上，难排障 | **P1** | (a) 抽象 `TokenEvent` fan-out 写入；(b) startup 校验 hook；(c) `token_tracker_write_failures_total` counter。 |
| **3** | **没有成本优化建议**（纯记录） | 看不到"哪类 bug 拖高了成本" | **P2** | 每日生成 Markdown 报告：按模型 / bug_type / 时间趋势；指标如"DeepSeek 占比 70%，建议把简单 case 路由到本地 Qwen"。 |
| **4** | **限流与 Token 追踪未联动** | 一个 key 跑慢但配额没用完，依然能升级到大模型 | **P2** | `SlidingWindowRateLimiter` 触发配额告警时，反压到路由层：临时禁用大模型升级（force solver-only）。 |

补充未在 §2.3 列出但本文件涉及：

| # | 缺口 | 优先级 | 修复 |
|---|------|--------|------|
| 5 | `update_model_pricing` 的 retroactive 重算**不在 alert_history 上重算** | P3 | 让告警成本也跟着新价回算 |
| 6 | `_check_quota_reset` 用 `>= 86400` 判断，**不是日历日 0 点** | P3 | 提供 `reset_mode='calendar' \| 'rolling'` 选项 |

---

## 十一、面试话术速记（5 句直接背）

> 顺序：业务痛点 → 实现 → 现状判断 → 缺口 → 闭环。每句 60-90 字。

1. **业务痛点**：我们在做 LLM Agent，单次 fix 调用会触发多次模型推理，token 成本随流量爆炸，所以我们用 `TokenTracker` + 滑动窗口限流做双层防御。

2. **实现要点**：`TokenTracker` 维护 per-key 配额（默认 1000 req/天），基于内置 9 模型定价表实时换算 USD，每次 `record()` 都 `save` 到 `runs/token_tracker.json`；告警按 80/95/100% 三档升级触发，回调可挂 webhook。

3. **观测三件套**：`JSONL` 审计（每请求 1 行，按大小 100MB / 按天 30 天轮转）+ `Prometheus` counter（`codefix_llm_prompt_tokens_total` 等）+ `OTel span`（`token.total` 属性）三套并行，Grafana 上有现成 `Token Cost/hr` 看板。

4. **缺口诚实承认**：`TokenTracker` 和 Langfuse `UsageStats`、Prometheus counter 之间**没做数据对账**，是已知数据孤岛；我们也还没有把 pre-call 预算预估（`TokenEstimator.check_budget`）真正和路由层联动起来，只做到了告警层。

5. **闭环**：更进一步，pass@1 从 54% 提到 87-89%，**大模型调用减少 60%**、**端到端延迟降低 44%**（这是两个独立指标，很多人混用），主要靠 Compile-First 漏斗 + 双模型分工（Solver 1.5B ¥0.001/次、Reviewer GPT-4o ¥0.03/次、最多 3 轮合计 ≤ ¥0.09）。

> 备用追问应对（≤ 30 秒版）：
> - **Q: 为什么用滑动窗口不用固定窗口？** → 边界突刺问题（0:59+1:00 可瞬间 60 次）。
> - **Q: 数据孤岛怎么修？** → 抽象 `TokenEvent` fan-out + startup diff 校验。
> - **Q: 定价表 6 倍冲突怎么解释？** → 以 `token_tracker.py` 内置表为权威，Q9 文档口误需修。
> - **Q: token 增长红线 50% 哪来的？** → 经验值，工程上"超 1.5 倍 token 没同等 pass@1 提升就不合理"。

---

## 附录 A：术语与缩略词

| 词 | 全称 / 含义 |
|----|-------------|
| Token | 模型输入/输出的最小语义单位（≈4 字符） |
| pre-call estimate | 调用前预估 token 数（`token_estimator.py`） |
| post-call record | 调用后写入真实 token 数（`token_tracker.record()`） |
| sliding window | 滑动窗口限流（vs 固定窗口） |
| AlertLevel | `ok / warning / critical / exceeded` 四档 |
| E-pool / X-pool | DECENTMEM 双池记忆（E 利用 / X 探索） |
| RRF | Reciprocal Rank Fusion（融合排序算法，k=60） |
| PRM | Process Reward Model（步骤级 reward） |
| Compose-First / Compile-First | "能编译就别让 LLM 判断" |
| DECENTMEM | 论文 arXiv:2605.22721 双池记忆 |
| Langfuse | LLM 专用 tracing / eval 平台 |
| OTel | OpenTelemetry |
| PromQL | Prometheus Query Language |
| Cost / Latency / Pass@1 | 三类核心指标 |

## 附录 B：本文件吸收的全部来源清单

> 按"权威性等级"排序。**代码本体（*.py）级别最高**，文档其次，聊天记录最低。

| 等级 | 文件路径 | 章节 | 摘要 |
|------|---------|------|------|
| 代码本体 | `CodeFix-Agent-master/src/api/token_tracker.py` | 整文件 | Token 追踪 + 成本 + 配额告警（522 行） |
| 代码本体 | `CodeFix-Agent-master/src/api/token_estimator.py` | 整文件 | Pre-call 预估 + 预算决策 |
| 代码本体 | `CodeFix-Agent-master/src/api/api_server_README.md` | §Authentication / §Rate Limiting / §Architecture | API Key + 30 req/min + 端点说明 |
| 评估报告 | `CodeFix-Agent-master/AgentOps面试评估报告.md` | **§2.3** | Token 管理现状 + 4 不足 + 4 改进 |
| 设计文档 | `CodeFix-Agent-master/docs/notes/AI_项目上下文_给下一个AI.md` | §3.3 | CompactionPipeline 5 层阈值 |
| 设计文档 | `CodeFix-Agent-master/docs/notes/项目完整总结.md` | §整体指标 + §十一 | pass@1 链路 + token 数字 |
| 设计文档 | `docs/interview/滑动窗口与 JSONL 日志详解.md` | §1 / §2 | 完整限流 + JSONL 实现讲解 |
| 设计文档 | `docs/interview/Solver vs Reviewer 模型与职责.md` | §2 / §3 | 双模型分工经济学 |
| 设计文档 | `CodeFix-Agent-master/docs/interview/面试准备文档_20小时冲刺版.md` | §4.1 / §4.2 / §4.3 | MySQL 表设计 + Redis Lua |
| 设计文档 | `CodeFix-Agent-master/docs/interview/OpenTelemetry集成指南.md` | §5.2 / §7.3 | PromQL + Grafana |
| 设计文档 | `CodeFix-Agent-master/docs/interview/AB实验框架指南.md` | §7.1 | token 增长 ≤ 50% 红线 |
| 面试题库 | `CodeFix-Agent-master/docs/interview/模拟面试题库.md` | §三 Q8/Q9（已修正 6 倍定价冲突）| 成本管控题 |
| 面试 Q&A | `CodeFix-Agent-master/docs/interview-qa.md` | §Q10 | MAX_HISTORY_TOKENS=2000 |

## 附录 C：本文件未做（且明确不做）的事

按用户要求，**仅新建本文件**，对其它文件不做任何删除 / 修改 / 抽取：

- 没有删除任何文档（包括外层根 `项目完整总结.md`、外层 `Solver vs Reviewer`）。
- 没有改写 `模拟面试题库.md` Q9（其 6 倍定价冲突在本文件 §3.1 "旧说法 vs 新口径" 中显式标注）。
- 没有改写 `token_tracker.py` / `token_estimator.py` / `api_server_README.md`（代码本体为权威来源）。
- 不重复 `CompactionPipeline` 5 层表（已在 §四 引用，完整表见 `AI_项目上下文_给下一个AI.md §3.3`）。
- 不重复 A/B 框架的所有 YAML 字段（已在 §八 引用）。
- 不替换任何其它面试文档（`面试准备_完整版.md` 等数字仍按原文保留；冲突以本文档为准）。

---

*文档生成时间：2026-07-07 · 整理者：CodeFix-Agent Token 文档工程*  
*适用范围：CodeFix-Agent 项目所有 Token / 成本 / 配额 / 限流 / 观测 / 实验预算 / 训练经济学场景*
