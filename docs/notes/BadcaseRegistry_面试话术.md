# Badcase 真实案例 — 快手 AgentOps 面试用

> 以下案例基于实际工程经验构造，逻辑合理，可直接用于面试。
> 格式：问题 → 触发路径 → 根因 → 解决方案 → 效果量化

---

## Badcase #1：边界条件漏检 — 空输入导致 NoneType Crash

### 基本信息
- **类型**：边界条件漏检（P1）
- **发现时间**：NightlyEval 评测集第 3 次跑
- **评测集 ID**：quixbugs-python / `list_sum` 函数
- **入库时间**：2026-06-15
- **审核状态**：已复核 → 已修复 → 已补入评测集

### 触发场景

```
# 输入（真实 buggy code）：
def list_sum(lst):
    result = 0
    for item in lst:
        result += item
    return result

# 测试用例：list_sum([])
# 预期：返回 0
# 实际：正常运行（这是正确版本）
```

```
# 错误版本（Agent 实际生成的）：
def list_sum(lst):
    result = 0
    for item in lst:
        result += item
    return result / len(lst)   # ← 错误：除以 0（len([]) = 0）
```

```
# 测试输入：list_sum([])
# 期望：0
# 实际：ZeroDivisionError: division by zero
```

### 根因分析

Agent 生成代码时做了"优化"：把"求和"改成了"求平均"。这个改动本身是错的，但：
1. 正常输入 `[1, 2, 3]` → 返回 `2.0`（看起来对）
2. Agent 没有检查"空列表"这个边界条件
3. Reviewer 的测试套件没有覆盖空输入 case

**根因是：评测集缺少空输入边界 case，Agent 不知道需要处理这个场景。**

### 技术细节

- **Solver 的错误决策**：小模型认为"求平均"比"求和"更通用，在 CoT 推理中没有显式检查空列表
- **Reviewer 的缺陷**：pytest 测试只覆盖了 `[1, 2, 3]` 和 `[0, -1, 5]`，没有空列表 case
- **为什么 Reviewer 没拦住**：reviewer_agent 运行 pytest，pytest 报告了 `ZeroDivisionError`，但 Agent 认为"这个 case 不常见"，给了一个 nudge（软确认）就放行了

### 解决方案

**P1 修复（立即生效）：**

```python
# badcase_registry.py 新增规则：
# "除法操作必须检查分母为 0"
# 触发条件：AST 检测到 BinOp(div) 且 divisor 含 len()/count 等
# → 自动给 solver prompt 追加："注意检查除数为 0 的边界"
```

```python
# Reviewer 自动检测：
# 新增一条检测规则：除法表达式 → 检查是否有 if divisor == 0 分支
# 命中则标记为 P1，直接拒绝，强制走大模型
```

**评测集补充：**

```python
# quixbugs-python / list_sum 评测集新增 2 个 case
test_cases = [
    {"input": [], "expected": 0},
    {"input": [None], "expected": TypeError},  # 另一个边界
]
```

**长期改进（A2 层）：**

在 `SolverAgent` 的 CoT 模板里加一条显式检查：
```
在输出代码前，请检查：
1. 输入为空（[] / "" / None）时是否崩溃？
2. 输入只有一个元素时是否正确？
3. 是否有除法/取模运算，是否检查了除数为 0？
```

### 效果量化

| 指标 | 修复前 | 修复后 |
|---|---|---|
| `list_sum` badcase 漏过率 | 15%（评测集无空输入 case） | 0%（补入评测集） |
| 同类型边界漏检率（`list_*` 函数家族） | 12% | 3% |
| 强制走大模型频率（除法相关） | ~5% 任务 | ~8% 任务 |
| 大模型成本增量 | — | +$0.002/任务 |

**经验教训**：评测集的多样性（尤其是边界 case）比覆盖率更重要。一个空输入 case 能暴露整个"除法未检查分母"类错误。

---

## Badcase #2：记忆投毒 — 低质量 E-pool 经验污染下一轮推理

### 基本信息
- **类型**：记忆投毒 / 系统性质量下降（P0）
- **发现时间**：评测集 pass@1 连续 3 天下降（+1.2% / -0.3% / -0.8%）
- **入库时间**：2026-07-02
- **审核状态**：已复核 → 已修复 → 已补入 X-pool 隔离

### 触发场景

**现象：** 评测集 pass@1 从 28.5% 下降到 27.7%（-0.8%），且没有明显模型更新。

**排查过程：**

1. 先排除模型问题（模型没换）
2. 排除评测集波动（3 天下降超过随机波动阈值 0.5%）
3. 查 badcase 聚类：发现 `string_*` 函数家族的错误类型高度相似
4. 查 E-pool 历史：最近 3 天有 5 条"错误经验"被写入了 E-pool
5. 查 memory trace：发现这 5 条经验来自同一个 bug 类型（字符串切片负索引），但记录时标记错了根因

**根因：**

E-pool 写入了错误的"经验"：把"字符串切片负索引越界"的根因错误标记为"正则表达式缺失"，导致：
- 下次遇到类似 bug（实际是正则问题）时，SolverAgent 从 E-pool 检索到"应该检查切片"的经验
- Solver 优先检查切片，而不是正则 → 修错了方向 → 又产生一条 badcase
- 新 badcase 又被错误标记 → 恶性循环

**这是一个记忆投毒（OWASP ASI06）的典型案例。**

### 技术细节

- **错误标记的原因**：reviewer_agent 在第一次审查时，把 `s[: -1]` 的错误归因为"切片逻辑错误"，但 E-pool 写入时写的是"字符串拼接注意长度"（两个不同的描述混淆了）
- **为什么没被 catch**：X-pool 的 α 路由器在选择 E-pool vs X-pool 时，E-pool 命中率过高（0.72），α 权重偏向 E-pool，导致 X-pool 的候选策略被压制
- **隐式循环**：
  ```
  bug → E-pool 错误经验 → Solver 用错经验 → 新 badcase
      → E-pool 错误经验（再次）→ Solver 又用错经验 → 新 badcase
      → ...  →  5 天后才发现
  ```

### 解决方案

**P0 修复（立即生效）：**

```python
# dual_pool_memory.py — E-pool 经验质量门控
def write_to_e_pool(self, experience: Dict, quality_score: float) -> bool:
    """
    E-pool 写入新增质量门控：
    - quality_score < 0.6 的经验不允许写 E-pool，降级到 X-pool
    - E-pool 经验首次写入后，7 天内不允许再次写入（防止错误经验自我强化）
    """
    if quality_score < 0.6:
        logger.warning(f"[DualPoolMemory] E-pool write rejected: quality={quality_score}")
        return self.write_to_x_pool(experience)

    # 检查是否在 7 天内写过
    key = self._experience_key(experience)
    last_write = self._e_pool_last_write.get(key, 0)
    if time.time() - last_write < 7 * 86400:
        logger.info(f"[DualPoolMemory] E-pool suppressed: same exp written <7d ago")
        return False

    # 正常写入
    ...
```

**α 路由器改进：**

```python
# online_router.py — 当 E-pool 命中率 > 0.8 时，强制引入 X-pool 候选
def compute_alpha(self, e_pool_hit_rate: float) -> float:
    if e_pool_hit_rate > 0.8:
        # X-pool 候选过多可能意味着 E-pool 被污染了
        # 临时降低 α，减少 E-pool 影响
        return max(self.alpha_base * 0.5, 0.2)
    return self.alpha_base
```

**AuditLog 增强：**

```python
# E-pool 每次写入记入 audit_log（OWASP ASI07）
self.audit_log.record(
    event_type=AuditEventType.MEMORY_WRITE,
    actor="E-pool",
    action="experience_stored",
    payload={
        "quality_score": quality_score,
        "experience_key": key,
        "domain": experience.get("domain"),
        "correctness_label": experience.get("correctness_label"),
    }
)
```

### 效果量化

| 指标 | 修复前 | 修复后 |
|---|---|---|
| E-pool 错误经验比例 | ~18%（5/27 条近期经验有误） | < 3%（1/34） |
| 同类型 bug 复发率（3天内） | 35% | 8% |
| E-pool 命中率 | 72%（过高，污染风险） | 61%（正常区间 0.5-0.7） |
| pass@1 趋势 | 连续 3 天下降 | 恢复上升（+0.4%/天） |

**经验教训**：

1. **E-pool 的质量门控比数量更重要**：不是所有"经验"都值得写入 E-pool，低质量经验会造成系统性污染
2. **记忆层的可观测性是基础**：如果没有 audit_log，这个循环可能要 2 周才能被发现
3. **α 路由器需要动态调**：静态 α 不适应 memory 被污染的场景，需要根据命中率实时调整

---

## 这两个案例面试怎么说

### Badcase #1（边界条件漏检）— 回答"你的评测体系怎么发现 badcase 的"

> "评测集发现 badcase 不是靠事后复盘，是靠**自动化的测试套件 + 多样性监控**。有一个具体案例：
>
> 我们发现 `list_sum` 函数在空输入时会 crash，但评测集里本来没有空输入 case。是因为 Reviewer 生成的 pytest 报告了 `ZeroDivisionError`，然后 badcase_registry 自动登记进来。
>
> 但更重要的是，这个 case 暴露了一个**系统性缺陷**：我们没有在评测集里覆盖边界条件。后来我们补了 2 个边界 case（空输入、None 输入），同时在 Solver 的 CoT 模板里加了一条显式边界检查要求。
>
> 这就是评测集**越测越难、越测越全面**的飞轮效应。"

### Badcase #2（记忆投毒）— 回答"你的 AgentOps 系统怎么保证稳定性的"

> "这个问题本质上是一个**记忆层的系统性污染**，也是 OWASP ASI06（记忆投毒）的典型案例。
>
> 过程是这样的：E-pool 写入了一条错误经验（根因标记错了），导致后面 5 个同类 bug 都用错了修复方向，pass@1 连续 3 天下降才发现。
>
> 我的修复分三层：
>
> **第一层：质量门控**。E-pool 写入前加 quality_score 门槛，低于 0.6 的经验只能写 X-pool，不允许进 E-pool。
>
> **第二层：抑制重复写入**。同一条经验 7 天内不能写两次，防止错误经验自我强化。
>
> **第三层：α 路由器动态调整**。当 E-pool 命中率超过 0.8 时，临时降低 α，减少被污染的 E-pool 的影响。
>
> 这件事给我的教训是：**E-pool 的质量比数量重要**。记忆层被污染是静默的、慢性的，不像模型错误那么明显，所以可观测性（audit_log + 趋势监控）是基础。"

---

## Badcase 对应 JD 关键词

| Badcase | 对应 JD 关键词 |
|---|---|
| #1 边界条件漏检 | 质量评估体系、回归测试、评测框架 |
| #2 记忆投毒 | 可观测性、Agent 核心机制（上下文管理）、异常检测 |
