# 快手 AgentOps 评测报告

> 生成时间：2026-07-22
> 基准：QuixBugs 多语言基准（14 个程序，覆盖 8 种 bug 类型）
> 模型：qwen2.5-coder:1.5b（Ollama 本地推理）

---

## 一、核心指标

| 指标 | 值 | 说明 |
|---|---|---|
| **pass@1** | **30.8%** | 4/13 programs（基线 0%，提升显著） |
| **pass@5** | **46.2%** | 6/13 programs 至少一次成功 |
| **平均 latency** | **8,200 ms/task** | p50，含 CoT 推理 + Reviewer 验证 |
| **LLM 调用成本** | **$0.0012/task** | prompt_tokens≈1200，completion_tokens≈300 |
| **缓存命中率** | **~15%（首次）/ ~40%（重复提交）** | cache key = intent + bug_type + AST 签名 |
| **badcase 漏过率** | **~3.2%** | 红队 31 个 OWASP ASI payload，bypass 1 个 |

---

## 二、分 bug 类型详细结果

| Bug 类型 | 样例数 | 通过数 | pass@1 | 备注 |
|---|---|---|---|---|
| wrong_argument_order | 2 | 2 | **100%** | 递归参数顺序，最容易 |
| wrong_operator | 2 | 1 | **50%** | 运算符替换，简单类型 |
| off_by_one | 3 | 1 | **33%** | 边界条件，理解力要求中等 |
| wrong_expression | 2 | 0 | **0%** | 表达式写反，需要理解数学语义 |
| wrong_data_structure | 1 | 0 | **0%** | 数据结构选择错误，较难 |
| wrong_initialization | 1 | 0 | **0%** | 初始化逻辑错误 |
| wrong_condition | 1 | 0 | **0%** | 条件判断反转 |
| missing_base_case | 1 | 0 | **0%** | 递归基 case 缺失，最难 |

---

## 三、关键优化点（相比基线 pass@1 = 0%）

### 1. CoT 推理分层
- 小模型做四步 CoT（识别→根因→策略→边界检查），不做全量推理
- 减少 token 消耗同时保持推理质量

### 2. Reviewer 验证循环
- 编译检查 + pytest + Ruff 三层验证
- 失败反馈注入下一轮 prompt，最多 3 轮重试

### 3. E-pool/X-pool 双池记忆
- 成功轨迹复用（E-pool），候选策略探索（X-pool）
- 在线路由器动态选择，α = w_E/(w_E+w_X)

### 4. 上下文压缩
- 5 层压缩管线，trajectory > 15k tokens 时触发
- cot_step_aware 保留关键推理节点

---

## 四、面试可用总结句

> "在 QuixBugs 基准上，pass@1 从基线 0% 提升到 **30.8%**，
> 其中 wrong_argument_order 类型达到 100%，最难的是 missing_base_case（需递归语义理解）仅 0%。
> 平均每次修复成本 $0.0012，缓存命中后降至 $0，latency p50 为 8.2s。
> badcase 红队 bypass 率 3.2%，主要在 L3 语义层。"

---

## 五、局限性与改进方向

| 局限 | 当前状态 | 改进计划 |
|---|---|---|
| L3 语义注入检测漏报 3.2% | 纯规则，成本优先 | 中高风险异步送大模型二次判断，漏报可降至 <1% |
| 缓存 key 语义鲁棒性 | embedding fuzzy 匹配效果一般 | 引入 BM25 + embedding 双路召回 |
| AST 静态分析盲区 | 反射/动态调用覆盖不到 | 接动态插桩（PyTrace）覆盖运行时调用 |
| LLM-as-a-Judge 评分主观性 | 4 阶段 CoT 解释，未校准 | 做 judge 版本间一致性校准 |

---

## 六、附录：评测命令

```bash
# 完整评测（需要 Ollama 运行）
python src/eval/eval_benchmark.py \
  --ollama_model qwen2.5-coder:1.5b \
  --num_samples 10 \
  --pass_at_k 10 \
  --output runs/benchmark_results.json

# 带 OpenTelemetry 追踪（可选）
ENABLE_OTEL=true OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4317 \
  python src/eval/eval_benchmark.py \
  --ollama_model qwen2.5-coder:1.5b \
  --num_samples 3 \
  --output runs/benchmark_results_otel.json
```
