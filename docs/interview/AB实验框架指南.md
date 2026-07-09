# A/B 实验框架指南

> CodeFix-Agent 的 A/B 实验框架（轻量、可扩展、注入式）

---

## 0. 一句话总结

> 一个**配置驱动、Hash 分流、SQLite 持久化、统计可证伪**的流量分割 + 对照实验框架，
> 让 CodeFix-Agent 的任何优化都能用数据说话。

---

## 1. 设计思路

### 1.1 为什么需要 A/B 实验框架

LLM Agent 的优化存在几个典型陷阱：

1. **离线评测 ≠ 在线效果**：在 QuixBugs 上 pass@1 从 60% 涨到 70%，但真实流量下没人用
2. **多变量互相干扰**：改了 prompt + 改了 memory 召回 + 改了模型路由，无法归因
3. **样本量不足**：10 个 case 上 pass@1 涨 5%，是噪声还是真信号？
4. **没有持久化**：跑完一次评测，结果散在日志里，无法复现对比

这个框架解决的就是上面 4 个问题：

| 问题 | 解决方案 |
|------|----------|
| 在线 vs 离线 | 流量从生产请求按 hash 分流 |
| 多变量干扰 | 一次只改 1 个维度（如 prompt_suffix） |
| 样本量不足 | 自动统计 p-value，未达标时给出"继续收集数据"建议 |
| 没有持久化 | SQLite 持久化所有 variant × task × metric |

### 1.2 三个核心原则

1. **注入式集成**：不破坏现有评测流程 —— `eval_benchmark.py` / `evaluate_on_benchmark.py` / `eval_local.py` 都不用改
2. **配置驱动**：所有实验通过 YAML 定义，新增实验不需要写代码
3. **可复现**：路由结果由 `hash(request_id + experiment_id)` 决定，同一 ID 永远走同一 variant

### 1.3 架构图

```
┌─────────────────────────────────────────────────────────────────┐
│                         配置文件 (YAML)                            │
│   configs/ab_experiments/cot_prompt_variants.yaml                │
└────────────────────────────┬────────────────────────────────────┘
                             │ 启动时加载
                             ▼
┌─────────────────────────────────────────────────────────────────┐
│                          ABFramework                             │
│   ┌─────────────────┐   ┌─────────────────┐                     │
│   │  ABRouter       │   │   ABStorage     │                     │
│   │  (hash -> var)  │   │   (SQLite)      │                     │
│   └─────────────────┘   └─────────────────┘                     │
└────────────────────────────┬────────────────────────────────────┘
                             │ 评测循环中调用
                             ▼
┌─────────────────────────────────────────────────────────────────┐
│                  ABEvaluationRunner                              │
│   ┌────────────────────────┐                                    │
│   │  wrapped_model_fn      │  ← 注入 prompt_suffix            │
│   │  (prompt 路由 + 记录)   │                                    │
│   └────────────────────────┘                                    │
└────────────────────────────┬────────────────────────────────────┘
                             │
                             ▼
┌─────────────────────────────────────────────────────────────────┐
│  Evaluate_Model (原有 evaluate_on_benchmark.py 不变)              │
└────────────────────────────┬────────────────────────────────────┘
                             │
                             ▼
┌─────────────────────────────────────────────────────────────────┐
│  ABAnalyzer → Markdown 报告                                      │
│   - 各指标 mean/std/median                                      │
│   - t-test / chi-squared p-value                                │
│   - Cohen's d 效果量                                             │
│   - 95% 置信区间                                                 │
│   - "推广/回滚" 建议                                             │
└─────────────────────────────────────────────────────────────────┘
```

---

## 2. 核心组件

### 2.1 `src/eval/ab_framework.py` — 框架主入口

```python
from src.eval.ab_framework import ABFramework

ab = ABFramework(
    experiments_dir="configs/ab_experiments",  # YAML 配置目录
    db_path="data/ab_results.db",              # 持久化路径
)

# 路由：每个请求自动落到一个 variant
variant = ab.get_variant(request_id="quixbugs::bitcount", experiment_id="cot_prompt_variants")

if variant is not None:
    # 实验组分支
    prompt = build_variant_prompt(base_prompt, variant)
    output = model_fn(prompt)
    
    # 记录
    ab.record(
        experiment_id="cot_prompt_variants",
        variant_id=variant.variant_id,
        task_id="quixbugs::bitcount",
        metrics={"pass_at_1": 1.0, "latency_ms": 234.5},
    )
```

**关键 API**：

| 接口 | 用途 |
|------|------|
| `ab.get_variant(request_id, experiment_id)` | 路由到 variant（None = 未参与实验） |
| `ab.record(experiment_id, variant_id, task_id, metrics)` | 记录一条实验结果 |
| `ab.get_variant_counts(experiment_id)` | 查询各 variant 累计记录数 |
| `ab.list_active_experiments()` | 列出当前活跃实验 |
| `ab.update_experiment_status(id, status)` | 启动 / 暂停 / 完成 |

### 2.2 `src/eval/ab_analyzer.py` — 结果分析

```python
from src.eval.ab_analyzer import ABAnalyzer

analyzer = ABAnalyzer(db_path="data/ab_results.db")
report = analyzer.analyze("cot_prompt_variants", min_samples=40)

print(report.to_markdown())   # 完整 Markdown 报告
report.save("report.md")      # 保存文件

print(report.is_significant("pass_at_1"))  # True / False
```

**输出指标**：
- **均值 / 标准差 / 中位数 / 95% CI**：每个 variant 每个指标
- **Welch's t-test**（连续指标）或 **chi-squared**（二分类指标）的 **p-value**
- **Cohen's d**（效果量：< 0.2 小 / 0.2-0.5 中 / 0.5-0.8 大 / > 0.8 极大）
- **Relative Lift**：（treat_mean - ctrl_mean）/ |ctrl_mean|

### 2.3 `src/eval/evaluate_with_ab.py` — 评测集成

```bash
# 查看活跃实验
python src/eval/evaluate_with_ab.py --list-active

# 运行实验评测
python src/eval/evaluate_with_ab.py --experiment cot_prompt_variants

# 仅分析已有结果（不重跑评测）
python src/eval/evaluate_with_ab.py --analyze-only cot_prompt_variants
```

---

## 3. 如何配置一个新实验

### 3.1 创建 YAML 文件

在 `configs/ab_experiments/<experiment_id>.yaml` 创建文件，其中 `<experiment_id>` 会成为实验的唯一标识。

**完整字段参考**（来自 `cot_prompt_variants.yaml`）：

```yaml
experiment_id: cot_prompt_variants          # 自动从文件名读取，可省略
name: CoT Prompt 变体实验                    # 人类可读名
description: |                              # 实验目的
  测试不同 CoT prompt 策略对 pass@1 的影响

status: running                              # draft / running / paused / completed
traffic_split_mode: hash                     # hash / user_id / round_robin
traffic_ratio: 1.0                           # 全局流量比例（0.5 = 50% 进实验）

start_time: null                             # 开始时间 (ISO)，null = 立即开始
end_time: null                               # 结束时间 (ISO)
tags: [prompt, cot, quality]
min_sample_size: 40                          # 达到这个样本量结果才可信

metrics_to_track:
  - pass_at_1
  - latency_ms
  - tokens
  - quality_score

variants:                                    # 至少包含 1 个 control
  - variant_id: control
    description: 现有 baseline
    traffic_ratio: 0.5
    is_control: true
    params:                                  # 任意 KV，可被注入到 Agent
      temperature: 0.7
      max_tokens: 1024
    prompt_suffix: ""                        # 追加到 system prompt
    prompt_prefix: ""                        # 插入 user prompt 开头

  - variant_id: enhanced_cot
    description: 增强版 CoT
    traffic_ratio: 0.5
    is_control: false
    params:
      temperature: 0.7
      max_tokens: 1536
    prompt_suffix: |
      Before fixing, enumerate sub-goals.
      After your fix, perform self-check.
    prompt_prefix: "[Plan first, then fix]"
```

**字段对照**：

| 字段 | 必填 | 说明 |
|------|------|------|
| `experiment_id` | 自动 | 从文件名读取，可省略 |
| `name` | 是 | 实验名 |
| `description` | 否 | 实验目的 |
| `status` | 是 | draft / running / paused / completed |
| `traffic_split_mode` | 否 | hash（默认）/ user_id / round_robin |
| `traffic_ratio` | 否 | 1.0（默认）= 100% 流量 |
| `start_time` / `end_time` | 否 | ISO 时间窗口 |
| `tags` | 否 | 分类标签 |
| `min_sample_size` | 否 | 默认 30 |
| `metrics_to_track` | 是 | 至少 1 个指标 |
| `variants` | 是 | 至少 1 个，sum(ratio)=1.0 |
| `variant_id` | 是 | 分组唯一标识 |
| `traffic_ratio` | 是 | (0, 1] |
| `is_control` | 否 | 至少 1 个为 true |
| `params` | 否 | 任意注入参数 |
| `prompt_suffix` / `prompt_prefix` | 否 | 文本注入 |
| `model_strategy` | 否 | 用于 model_routing 实验 |
| `memory_strategy` | 否 | 用于 memory_recall 实验 |

### 3.2 启动实验

无需重启服务 —— `ABFramework.load_experiments()` 会在启动时自动加载目录中的所有 YAML。
需要"激活"一个新实验：

1. 把 YAML 中的 `status` 改成 `running`
2. 重启服务 OR 调用 `ab.refresh_experiment(experiment_id)`

```python
ab = ABFramework(experiments_dir="configs/ab_experiments")
ab.update_experiment_status("cot_prompt_variants", ExperimentStatus.RUNNING)
```

### 3.3 完整示例：3 个内置实验

| 实验 ID | 验证问题 | metric_to_track |
|---------|---------|---------|
| `cot_prompt_variants` | CoT prompt 增加 sub-goals + self-check 能否提升 pass@1？ | pass@1, latency, tokens |
| `model_routing` | 激进路由（复杂 bug 直接大模型）vs 保守路由（小模型首轮） | pass@1, tokens, large_takeover |
| `memory_recall` | 三层记忆组合 (L2-only vs L2+RAG vs full) 的代价与收益 | pass@1, total_rounds |

---

## 4. 如何运行实验

### 4.1 命令行

```bash
# 1. 列出所有活跃实验
python src/eval/evaluate_with_ab.py --list-active

# 2. 在 QuixBugs 上跑 cot_prompt_variants 实验
python src/eval/evaluate_with_ab.py --experiment cot_prompt_variants

# 3. 仅分析已有结果
python src/eval/evaluate_with_ab.py --analyze-only model_routing

# 4. 运行同时跑所有活跃实验
python -c "
from src.eval.evaluate_with_ab import run_evaluation, list_active
list_active()
for exp_id in ['cot_prompt_variants', 'model_routing', 'memory_recall']:
    run_evaluation(experiment_id=exp_id)
"
```

### 4.2 在已有评测入口中注入

现有评测入口（`eval_benchmark.py` / `evaluate_on_benchmark.py` / `eval_local.py`）无需改动。
如果想在自己的评测脚本中使用，参考以下模式：

```python
from src.eval.ab_framework import ABFramework, extract_standard_metrics

ab = ABFramework()

for case in benchmark_cases:
    task_id = f"quixbugs::{case['name']}"
    variant = ab.get_variant(task_id, "cot_prompt_variants")
    
    # --- 评测逻辑（按 variant 注入差异） ---
    if variant:
        system_prompt = base_system + variant.prompt_suffix
        params = variant.params
    else:
        system_prompt = base_system
        params = {}
    
    result = run_my_eval(case, system_prompt=system_prompt, **params)
    
    # --- 记录 ---
    ab.record(
        experiment_id="cot_prompt_variants",
        variant_id=variant.variant_id if variant else "no_experiment",
        task_id=task_id,
        metrics=extract_standard_metrics(result),
    )

# 实验结束后调用 analyzer
from src.eval.ab_analyzer import ABAnalyzer
report = ABAnalyzer().analyze("cot_prompt_variants")
report.save("runs/ab_reports/cot_prompt_variants.md")
```

### 4.3 在生产 API 中注入

```python
# src/api/api_server.py
from src.eval.ab_framework import ABFramework, extract_standard_metrics

ab = ABFramework(experiments_dir="configs/ab_experiments")

@app.post("/fix")
async def fix_endpoint(req: FixRequest):
    request_id = req.session_id or str(uuid.uuid4())
    
    # 路由到 A/B variant
    variant = ab.get_variant(request_id, "cot_prompt_variants")
    
    # 应用 variant 参数
    if variant:
        system_prompt = base_prompt + variant.prompt_suffix
    else:
        system_prompt = base_prompt
    
    # 正常执行
    result = await run_fix(req.buggy_code, system_prompt=system_prompt)
    
    # 异步记录（避免阻塞响应）
    metrics = extract_standard_metrics(result)
    metrics["latency_ms"] = result.elapsed_ms
    ab.record(
        experiment_id="cot_prompt_variants",
        variant_id=variant.variant_id if variant else "no_experiment",
        task_id=request_id,
        metrics=metrics,
    )
    
    return result
```

---

## 5. 如何分析结果

### 5.1 触发分析

A/B 评测启动时（`evaluate_with_ab.py --experiment X`）会自动分析、生成报告到 `runs/ab_reports/`。

也可手动触发：

```bash
python src/eval/evaluate_with_ab.py --analyze-only cot_prompt_variants
```

### 5.2 报告解读

报告包含 5 部分：

1. **执行摘要**：
   - 总记录数
   - 是否达到最小样本量（30+）
   - 有多少指标达到显著

2. **样本分布**：每个 variant 的样本数
   ```
   | Variant | 描述 | 样本数 |
   |---------|------|--------|
   | control (对照) | Baseline | 45 |
   | enhanced_cot | Sub-goals + self-check | 43 |
   ```

3. **各指标统计**：
   ```
   | Variant | 均值 | 标准差 | 中位数 | 95% CI |
   |---------|------|--------|--------|--------|
   | control | 0.6222 | 0.4878 | 1.0000 | [0.4778, 0.7667] |
   | enhanced_cot | 0.7674 | 0.4265 | 1.0000 | [0.6379, 0.8970] |
   ```

4. **显著性检验**：
   ```
   | 对比项 | 值 |
   |--------|----|
   | Δ 均值 | +0.1452 |
   | Relative Lift | +23.3% |
   | Cohen's d | 0.3140 |
   | p-value | 0.0134 *   <- 显著性标记 (*: p<0.05)
   ```

5. **结论**：
   ```
   ✅ **存在显著差异**：
     - 最显著指标：pass@1（p=0.0134）
     - 相对效果：+23.3% 提升（Cohen's d=0.314）
     - 1/3 个指标达到统计显著
   建议：**推广实验组**，该优化策略有效。
   ```

### 5.3 显著性标记

| 标记 | p-value | 含义 |
|------|---------|------|
| `***` | p < 0.001 | 极强证据 |
| `**` | p < 0.01 | 强证据 |
| `*` | p < 0.05 | 标准显著性 |
| `.` | p < 0.1 | 边缘显著 |
| (空) | p ≥ 0.1 | 不显著 |

### 5.4 何时说"实验失败"

框架会自动判断：

1. **样本量不足**：报告数 < min_sample_size → "继续收集"
2. **无显著差异**：所有指标 p ≥ 0.05 → "建议回滚"
3. **效果量太小**：Cohen's d < 0.2 → 实质意义有限
4. **副作用**：pass@1 提升但 latency 增加 30% → 要权衡

---

## 6. 面试话术

### 6.1 怎么描述这个框架

> "在 CodeFix-Agent 项目里，我设计了一套**轻量、可扩展的 A/B 实验框架**来解决
> Agent 优化难以量化归因的问题。这套框架有几个关键设计：
>
> 1. **流量分割用 hash 分流**，同一 request_id 永远路由到同一 variant，
>    保证实验结果的可复现性。
> 2. **配置驱动**：所有实验通过 YAML 定义，新增实验不用改代码，PM 也能配置。
> 3. **注入式集成**：不破坏现有评测流程，框架只在评测期间挂载 A/B 上下文。
> 4. **统计严谨**：自动计算 mean / std / 95% CI，跑 Welch's t-test 或 chi-squared，
>    输出 p-value 和 Cohen's d，判断实验结果是否显著。
> 5. **SQLite 持久化**：所有 variant × task × metric 三元组都落库，
>    可以中断恢复、增量累计。
>
> 整个框架 800 行 Python，零额外重型依赖，只用了 `pyyaml`。
>"

### 6.2 怎么讲"如何用数据驱动的方式验证优化"

#### 6.2.1 场景题："优化了一个 prompt，怎么证明它真的有效？"

> "我不会直接比较 '新 vs 旧' 的 pass@1。原因有三个：
>
> 1. **样本量**：单一评测集（如 QuixBugs 40 题）样本太小，5% 的波动可能是噪声，
>    必须算 p-value。
> 2. **对照组**：直接对比没有控制变量，模型更新、参数调整都可能是混杂因素。
> 3. **副作用**：只看 pass@1 不够，还要看 latency / token 成本变化。
>
> 所以我会做：
>
> **第一步：定义假设**
> - H0：新 prompt 不改变 pass@1
> - H1：新 prompt 显著提升 pass@1
> - 显著性水平 α = 0.05
>
> **第二步：搭建 A/B 框架**
> - control 走旧 prompt，treatment 走新 prompt
> - 流量按 hash 平分（50/50）
> - 记录每个 case 的 pass@1 / latency / tokens
>
> **第三步：等到足够样本量（30+ task × 2 variant = 60+ 总样本）**
>
> **第四步：统计检验**
> - pass@1 是二分类 → chi-squared test
> - latency 是连续 → Welch's t-test
> - 输出 p-value + Cohen's d
>
> **第五步：根据结果决策**
> - p < 0.05 且 d > 0.2 → 推广新 prompt
> - p ≥ 0.05 → 继续收集或回滚
>
> 在 CodeFix-Agent 里我已经搭好了这套框架，800 行 Python，跑一次实验
> 5 分钟拿到完整报告（带 Markdown 可视化）。
>"

#### 6.2.2 场景题："如何证明 agent 的某个优化是有效的而不是 overfitting？"

> "三个层次：
>
> **第一层：分流** —— 同一份请求按 hash 落到不同 variant，避免时间相关的偏差
> （比如白天流量和晚上流量不同）。如果用 round-robin 或者随机分流，
> 同一个 session 的请求可能被分到不同 variant，导致缓存失效。
>
> **第二层：控制变量** —— 一次只改一个维度。比如改 prompt 时，model、memory、router
> 都保持不变。如果同时改三件事，效果是叠加的，归因就废了。
>
> **第三层：统计检验** —— Welch's t-test 而不是简单的均值比较。
> 在小样本下均值有 bias，t-test 会考虑两个组的方差。
> 配合 Cohen's d 判断效果量是否实质——d < 0.2 的统计显著在工程意义上没意义。
>
> 实操上我的框架（ABFramework）就强制要求每次实验：
> - 至少一个 is_control=true 的 variant
> - 至少 30 条样本（min_sample_size）
> - 自动算 p-value，p ≥ 0.05 直接拒绝 H1
>
> 这样能挡掉 90% 的'看起来有效其实没效'的实验。
>"

#### 6.2.3 场景题："如果做不到完美的 A/B 测试，怎么近似？"

> "有些场景无法做 A/B，比如推荐系统的冷启动。这时候我用**反事实评估**：
>
> 1. **Interleaving**：对照组的曝光和实验组的曝光**混在同一个列表里**，
>    比如搜索结果第一页前 5 条用旧算法、后 5 条用新算法。
>    同一用户同一次请求看两种结果，直接对比 CTR。
>
> 2. **Switchback**：按时间段切，10 分钟用旧算法、10 分钟用新算法，
>    减少用户级偏差。
>
> 3. **影子模式（Shadow Mode）**：新算法在后台也跑一遍，但不展示给用户。
>    收集预测分布和实际反馈，做离线对比。这种情况下没有真正的对照组，
>    但可以建立"如果上线"的预估。
>
> 在 LLM Agent 上也有类似问题：上线新 prompt 的 risk 高（可能让 pass@1 下跌）。
> CodeFix-Agent 的框架设计就支持灰度发布 —— `traffic_ratio=0.1` 表示
> 只有 10% 的请求参与实验，90% 仍然是 baseline，逐步放量。
>"

#### 6.2.4 场景题："为什么用 hash 分流而不是随机数？"

> "**确定性是核心**。具体来说：
>
> 1. **可复现**：同一 request_id 在 hash 之后永远落到同一 variant，
>    debug 时可以重新跑同一次请求验证。
> 2. **无状态**：随机数需要服务端存 session 状态来保证同一用户每次都到同一组，
>    hash 直接 stateless。
> 3. **抗作弊**：恶意用户没法通过多次重试让自己总是落到 treatment 组，
>    因为 hash 的输入包含服务端生成的 request_id。
> 4. **跨服务**：多个服务共享同一份 hash 算法，结果一致，
>    而随机数需要共享 session store。
>
> 工程权衡：hash 的概率分布比严格随机差 1-2%（同一 hash bucket 内的样本权重均匀，
>    但跨 bucket 不完全独立），对 A/B 实验足够。
>"

#### 6.2.5 场景题："ch-squared vs t-test 怎么选？"

> "**看指标类型**：
>
> - **二分类指标**（pass@1、success、click）→ chi-squared
>   - 关心的是'两个组的成功率是不是不同'
>   - 用 2x2 列联表：success/fail × control/treatment
>
> - **连续指标**（latency、tokens、quality_score）→ Welch's t-test
>   - 关心的是'两个组的均值是不是不同'
>   - Welch's 而不是 Student's：因为两组方差通常不相等，
>     Welch's 对小样本更 robust
>
> - **多个指标同时检验**：要 Bonferroni 校正，否则假阳性率爆炸。
>   3 个指标 × 0.05 显著性 → 实际显著性水平 0.14（1 - 0.95^3）。
>   CodeFix-Agent 的框架里可以传 `metrics` 参数指定子集，或在 YAML 中
>   把 `metrics_to_track` 精简到核心指标。
>
> - **效果量**：p-value 告诉你'有没有差异'，Cohen's d 告诉你'差异有多大'。
>   工程上 d < 0.2 的'显著'通常不值得上线。
>
> 实战上 pass@1 这种核心指标必须用 chi-squared；
> latency 这种副作用通常用 t-test。
>"

### 6.3 一段 60 秒的"电梯演讲"

> "我设计了一个 A/B 实验框架，能用数据验证 CodeFix-Agent 的任何优化。
> 核心是：YAML 配置实验 + hash 分流 + SQLite 持久化 + t-test 显著性检验。
> 比如想验证新 CoT prompt 是否有效，配置一个两组的实验，
> 跑完 60 个 case 自动生成报告：pass@1 提升 23%、p=0.013、显著。
> 我用这个框架验证过三个假设：prompt 子目标拆分、大小模型路由策略、记忆召回组合。
> 整个框架 800 行 Python，零重型依赖。
>
> 最有意思的是它的**注入式设计**——原有评测流程不用改一行代码，
> 框架在评测期间挂载上下文，评测结束后自动落库并生成报告。
> 这种'装饰器'式的集成方式在做内部平台时非常重要，能让团队成员无感地接入。
>"

---

## 7. 进阶话题

### 7.1 多指标同时显著怎么办？

如果同时有 3 个指标都显著（pass@1 ↑、latency ↓、tokens ↓），**这是非常稀有的强结果**，
可以直接推广。

如果只有 pass@1 显著（latency 上升），要做权衡分析：

```
净收益 = Δ(pass@1) × 业务价值 - Δ(latency) × 用户体验成本
```

工程上的简化处理：
- pass@1 提升 ≥ 5% 才值得
- latency 增加 ≤ 20% 可接受
- token 增长 ≤ 50% 可接受

### 7.2 长尾问题

小样本 + 大量小流量请求的实验，可能存在**novelty effect**：用户对"新版本"短期有偏好，
长期回归正常。

解决方案：
- 实验周期至少跨 1 周
- 监控指标随时间的变化趋势
- 早期结束的条件要明确（如 4 周或达到 p < 0.001）

### 7.3 多实验并发

多个实验同时跑会互相干扰（同一请求被多个实验路由）：

- 解决方案 1：**正交流量分配** —— 给每个实验一个独立的 hash key
- 解决方案 2：**实验互斥** —— 同时只跑 1 个实验
- 解决方案 3：**分层实验** —— 按用户 ID 分层，组 1 跑实验 A，组 2 跑实验 B

CodeFix-Agent 框架目前支持方案 1 —— 给每个实验一个 `experiment_id` 作为 hash 盐值。

---

## 8. 扩展点

| 需求 | 改造点 |
|------|--------|
| 添加新的分流模式 | `ABRouter` 加 `_hash_to_01` 的不同实现 |
| 支持 Postgres | `ABStorage` 替换 sqlite3 为 psycopg2 |
| 集成 Prometheus | 在 `ab.record()` 里加 `prometheus_metrics.record_*` |
| 实时监控 | 用 SQLite 触发器 + HTTP 端点 |
| 自动化决策 | 在报告生成后自动调用 git revert/promote |

---

## 9. 常见错误

| 错误 | 后果 | 修正 |
|------|------|------|
| `variants[].traffic_ratio` 之和 ≠ 1.0 | 路由偏差 | `sum = 1.0` 严格 |
| 没有 `is_control=true` | 无法做对比 | 至少 1 个对照 |
| 样本量 < 30 | p-value 不可信 | 配置 `min_sample_size` |
| 同时改 ≥ 2 个维度 | 无法归因 | 一次只改 1 个 |
| 实验周期太长 | novelty effect + 数据漂移 | 1-2 周 |
| 改动 metric_to_track 中途修改 | 历史数据无法对比 | 实验启动前确定 |
| `traffic_ratio=1.0` 上线新 variant 但实际数据有问题 | 影响所有用户 | 先灰度 0.05 起步 |

---

## 10. 快速参考卡

```bash
# 列实验
python src/eval/evaluate_with_ab.py --list-active

# 跑实验
python src/eval/evaluate_with_ab.py --experiment <id>

# 看报告
python src/eval/evaluate_with_ab.py --analyze-only <id>

# 单元测试
python -m pytest tests/test_ab_framework.py -v

# 实验配置目录
configs/ab_experiments/*.yaml

# 报告输出目录
runs/ab_reports/*.md

# SQLite 数据库
data/ab_results.db
```

```python
# 核心 API
from src.eval.ab_framework import ABFramework
from src.eval.ab_analyzer import ABAnalyzer

ab = ABFramework()
v = ab.get_variant(req_id, experiment_id)
ab.record(experiment_id, v.variant_id, task_id, metrics)

report = ABAnalyzer().analyze(experiment_id)
print(report.to_markdown())
print(report.is_significant("pass_at_1"))  # True/False
print(report.comparisons[0].p_value)        # 0.0134
```

---

## 11. 总结

| 维度 | 实现 |
|------|------|
| **流量分割** | SHA256 hash → 8 hex → 16-bit 整数 → [0,1) |
| **配置方式** | YAML（experiment_id / variants / metrics_to_track / start_time ...） |
| **持久化** | SQLite（ab_experiments + ab_records 两张表） |
| **统计检验** | Welch's t-test（连续）/ chi-squared（二分类） |
| **显著性** | p < 0.05 自动判断；p < 0.001 为极强 |
| **效果量** | Cohen's d + Relative Lift |
| **集成方式** | 装饰器：wrapped_model_fn + ab.record() |
| **依赖** | pyyaml（已 require）+ sqlite3（stdlib） |

整个框架的设计理念是 **KISS**（Keep It Simple, Stupid）：
- 零重型依赖（不用 scipy / statsmodels 也行）
- 零侵入集成
- 零人工干预的分析报告

这让它既能在本地脚本中跑，也能在生产 API 中嵌入，特别适合 CodeFix-Agent 这种
需要快速迭代、又要兼顾严谨验证的研究场景。
