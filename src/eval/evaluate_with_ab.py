#!/usr/bin/env python3
"""
A/B-Integrated Evaluation Pipeline for CodeFix-Agent
==================================================
将 A/B 实验框架注入到现有评测流程，保持向后兼容：

  - 现有评测入口（eval_benchmark.py / evaluate_on_benchmark.py / eval_local.py）
    不需要修改。
  - 通过新入口 evaluate_with_ab.py 启动实验评测，自动读取实验配置、
    路由每个 task 到对应 variant、收集指标、实验结束后生成报告。

设计要点：
  1. 注入式集成：原评测入口保持不变，仅在评测期间挂载 A/B 上下文
  2. 兼容多种结果格式：自动从 common result 字段中提取标准指标
  3. 支持三种路由来源：task_id / case_id / request_id，由 framework 自动 hash
  4. 实验结束后自动调用 ab_analyzer 生成 Markdown 报告

使用方式：

    # 1. 在所有活跃实验上运行 QuixBugs 评测
    python evaluate_with_ab.py --experiment cot_prompt_variants

    # 2. 指定评测集
    python evaluate_with_ab.py --experiment model_routing --benchmark quixbugs

    # 3. 列出当前活跃实验
    python evaluate_with_ab.py --list-active

    # 4. 分析已有结果（不重新评测）
    python evaluate_with_ab.py --analyze-only cot_prompt_variants
"""

from __future__ import annotations

import os
import sys
import json
import time
import argparse
import logging
from pathlib import Path
from datetime import datetime
from typing import List, Dict, Optional, Any, Callable

# 添加项目路径
_inner_root = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_inner_root))

from src.eval.ab_framework import (
    ABFramework,
    Variant,
    Experiment,
    ExperimentStatus,
    extract_standard_metrics,
    create_cot_prompt_variant,
)
from src.eval.ab_analyzer import ABAnalyzer, ABAnalysisReport

logger = logging.getLogger(__name__)


# ==================== Variant 参数注入工具 ====================

def apply_variant_to_prompt(base_prompt: str, variant: Variant) -> str:
    """把 variant 的 prompt_prefix / prompt_suffix 注入到 prompt"""
    parts = []
    if variant.prompt_prefix:
        parts.append(variant.prompt_prefix)
    parts.append(base_prompt)
    if variant.prompt_suffix:
        parts.append(variant.prompt_suffix)
    return "\n\n".join(parts)


def apply_variant_to_system_prompt(base_system_prompt: str, variant: Variant) -> str:
    """把 variant 的 prompt_suffix 追加到 system prompt"""
    if variant.prompt_suffix:
        return create_cot_prompt_variant(base_system_prompt, variant.prompt_suffix)
    return base_system_prompt


def build_variant_prompt_strategy(
    base_user_prompt: str,
    base_system_prompt: str,
    variant: Optional[Variant],
) -> tuple:
    """
    根据 variant 返回 (user_prompt, system_prompt)。

    如果 variant is None → 直接返回 base。
    """
    if variant is None:
        return base_user_prompt, base_system_prompt

    return (
        apply_variant_to_prompt(base_user_prompt, variant),
        apply_variant_to_system_prompt(base_system_prompt, variant),
    )


def apply_variant_to_memory_strategy(memory_agent, variant: Optional[Variant]):
    """
    根据 variant 的 memory_strategy 调整 MemoryAgent 的行为。

    可注入的策略：
      - default:        完整四层
      - l2_only:        只用 L2
      - l2_plus_rag:    L2 + RAG（对照基准）
      - full_recall:    L2 + L3 + E-pool + RAG
    """
    if variant is None or variant.memory_strategy == "default":
        return

    strategy = variant.memory_strategy
    params = variant.params

    # 兼容不同 MemoryAgent 的字段名（MemoryAgent vs ReflectionMemory）
    if hasattr(memory_agent, 'enable_l2'):
        # cot_react_agent 中的 ReflectionMemory
        memory_agent.enable_l2 = params.get("enable_l2", True)
        memory_agent.enable_l3 = params.get("enable_l3", False)
        memory_agent.enable_rag = params.get("enable_rag", False)
        memory_agent.l2_top_k = params.get("l2_top_k", 2)
        return

    if hasattr(memory_agent, 'memory_strategy'):
        # 已经支持策略模式
        memory_agent.memory_strategy = strategy
        if hasattr(memory_agent, '_strategy_params'):
            memory_agent._strategy_params = params
        return

    # 回退：使用 duck-typing，注入 SearchConfig 字段（如果存在）
    logger.debug(
        f"[AB] memory_agent doesn't expose strategy knobs; "
        f"strategy={strategy} skipped for this run"
    )


# ==================== 评测运行器 ====================

class ABEvaluationRunner:
    """
    A/B 评测运行器：包装现有的 evaluate_model 流程，注入 A/B 路由与记录。

    Usage:
        runner = ABEvaluationRunner(
            ab_framework=ab,
            experiment_id="cot_prompt_variants",
            benchmark="quixbugs",
        )
        runner.run()
        runner.analyze()  # 生成报告

    该类是"装饰器"模式 —— 内部还是调用 evaluate_model(model_fn)，
    唯一的区别是 model_fn 在调用前根据 variant 注入 prompt / model 参数。
    """

    def __init__(
        self,
        ab_framework: ABFramework,
        experiment_id: str,
        benchmark: str = "quixbugs",
        router: Optional[Any] = None,
        report_dir: str = "runs/ab_reports",
    ):
        self.ab = ab_framework
        self.experiment_id = experiment_id
        self.benchmark = benchmark
        self.router = router  # 可选：传入已构造的 OnlineRouter（用于 model_routing 实验）
        self.report_dir = Path(report_dir)
        self.report_dir.mkdir(parents=True, exist_ok=True)

        # 运行统计
        self._total = 0
        self._skipped_no_exp = 0
        self._by_variant: Dict[str, int] = {}

    def route(self, request_id: str) -> Optional[Variant]:
        """路由请求到 variant"""
        return self.ab.get_variant(request_id, self.experiment_id)

    def build_wrapped_model_fn(
        self,
        base_model_fn: Callable,
    ) -> Callable:
        """
        包装 base_model_fn → wrapped_fn(buggy_code, bug_desc) -> str

        wrapped_fn 会：
          1. 根据 request_id (= task_name + bug_type) 路由到 variant
          2. 根据 variant 修改 prompt
          3. 调用 base_model_fn 执行
          4. 自动记录结果到 ABFramework

        这是一个高阶函数，完全兼容 evaluate_on_benchmark.py 的 evaluate_model 接口。
        """
        # 缓存已选择 task_name → variant（同一 task 只 route 一次）
        _variant_cache: Dict[str, Optional[Variant]] = {}

        def _request_id(task_name: str, bug_type: str) -> str:
            """根据 task_name + bug_type 生成稳定的 request_id"""
            return f"{self.benchmark}::{task_name}::{bug_type}"

        def _variant_for(req_id: str) -> Optional[Variant]:
            if req_id not in _variant_cache:
                _variant_cache[req_id] = self.route(req_id)
            return _variant_cache[req_id]

        def wrapped_model_fn(buggy_code: str, bug_desc: str) -> str:
            """
            A/B 包装后的模型调用：
              1. 路由
              2. 注入 prompt
              3. 调用底模
              4. 记录
            """
            # 提取 task_name（如果有 bug_desc 携带）— 退化为简单 hash
            import hashlib
            task_name = hashlib.md5(buggy_code.encode()).hexdigest()[:8]

            req_id = _request_id(task_name, bug_desc[:50])
            variant = _variant_for(req_id)

            # 应用 variant 参数
            user_prompt, system_prompt = build_variant_prompt_strategy(
                base_user_prompt=f"Bug: {bug_desc}\n\nFix the bug.",
                base_system_prompt="",  # 由 base_model_fn 自己注入
                variant=variant,
            )

            t0 = time.time()
            try:
                # 不同 model_fn 的签名约定不同 —— 大多数接收 (prompt, **kw)
                if base_model_fn.__code__.co_varnames and 'prompt' in base_model_fn.__code__.co_varnames:
                    output = base_model_fn(prompt=user_prompt, system_prompt=system_prompt)
                else:
                    output = base_model_fn(buggy_code, bug_desc)
                    if variant and (variant.prompt_suffix or variant.prompt_prefix):
                        # 重新调用，注入 prompt
                        output = base_model_fn(
                            prompt=user_prompt,
                            system_prompt=system_prompt,
                        )
            except Exception as e:
                logger.error(f"[AB] model call failed for {req_id}: {e}")
                output = ""

            elapsed_ms = (time.time() - t0) * 1000

            # 记录指标（执行评测在 evaluate_model 内部完成，
            # 此处只记录路由和原始 latency，实际 pass@1 等由专门 hook 处理）
            vid = variant.variant_id if variant else "no_experiment"
            if variant is not None:
                self.ab.record(
                    experiment_id=self.experiment_id,
                    variant_id=vid,
                    task_id=req_id,
                    metrics={"latency_ms": elapsed_ms},
                    metadata={"bug_desc_preview": bug_desc[:80]},
                )
                self._by_variant[vid] = self._by_variant.get(vid, 0) + 1
            else:
                self._skipped_no_exp += 1

            self._total += 1
            return output

        return wrapped_model_fn

    def run_with_evaluator(
        self,
        base_model_fn: Callable,
        evaluate_model_fn: Callable,
        evaluate_model_kwargs: Optional[Dict] = None,
    ) -> Dict[str, Any]:
        """
        在指定评测运行器（evaluate_model）中注入 A/B 包装。

        Args:
            base_model_fn: 原始模型函数
            evaluate_model_fn: evaluate_model 函数（来自 evaluate_on_benchmark.py）
            evaluate_model_kwargs: 传给 evaluate_model_fn 的 kwargs

        Returns:
            BenchmarkResult，包含 by_variant 字段统计各分组结果
        """
        evaluate_model_kwargs = evaluate_model_kwargs or {}
        evaluate_model_kwargs.setdefault("benchmark", self.benchmark)

        wrapped = self.build_wrapped_model_fn(base_model_fn)
        result = evaluate_model_fn(wrapped, **evaluate_model_kwargs)

        # 后处理：按 variant 重新统计 BenchmarkResult.results
        if hasattr(result, "results"):
            self._attach_variant_to_results(result.results)

        return {
            "benchmark_result": result,
            "ab_summary": {
                "total_routed": self._total,
                "skipped_no_experiment": self._skipped_no_exp,
                "by_variant": self._by_variant,
            }
        }

    def _attach_variant_to_results(self, results: List[Any]):
        """把 variant 信息附到 BenchmarkResult 的每条记录"""
        for r in results:
            task = getattr(r, "program", None)
            bug_type = getattr(r, "bug_type", None)
            if task and bug_type:
                import hashlib
                task_hash = hashlib.md5(task.encode()).hexdigest()[:8]
                req_id = f"{self.benchmark}::{task_hash}::{bug_type}"
                v = self.route(req_id)
                if v is not None:
                    # 通过 metadata 记录
                    if not hasattr(r, "metadata") or r.metadata is None:
                        r.metadata = {}
                    r.metadata["variant_id"] = v.variant_id

    def record_evaluation_result(
        self,
        task_id: str,
        passed: bool,
        metrics_extra: Optional[Dict[str, float]] = None,
    ) -> Optional[str]:
        """外部评测完成后，调用此接口记录完整结果"""
        variant = self.route(task_id)
        if variant is None:
            return None

        metrics = {"pass_at_1": 1.0 if passed else 0.0}
        metrics.update(metrics_extra or {})

        return self.ab.record(
            experiment_id=self.experiment_id,
            variant_id=variant.variant_id,
            task_id=task_id,
            metrics=metrics,
            metadata={"recorded_via": "manual_hook"},
        )

    def analyze(
        self,
        min_samples: Optional[int] = None,
        save: bool = True,
    ) -> ABAnalysisReport:
        """分析实验结果"""
        analyzer = ABAnalyzer(db_path=self.ab.db_path)
        report = analyzer.analyze(
            self.experiment_id,
            min_samples=min_samples,
        )

        if save:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = self.report_dir / f"ab_report_{self.experiment_id}_{ts}.md"
            report.save(str(path))
            logger.info(
                f"[AB Evaluation] Report saved to {path}\n"
                f"  Overall significant: {report.overall_significant}\n"
                f"  Total records: {report.total_records}"
            )

            # 同时保存最新报告（固定文件名）
            latest_path = self.report_dir / f"ab_report_{self.experiment_id}_latest.md"
            report.save(str(latest_path))

        return report

    def summary(self) -> str:
        """返回运行摘要"""
        lines = [
            f"[AB Evaluation Runner] experiment={self.experiment_id}",
            f"  Total routed: {self._total}",
            f"  Skipped (no experiment active): {self._skipped_no_exp}",
            f"  By variant: {self._by_variant}",
        ]

        # 显示当前 variant 分布
        counts = self.ab.get_variant_counts(self.experiment_id)
        lines.append(f"  Records persisted:")
        for vid, cnt in counts.items():
            lines.append(f"    - {vid}: {cnt}")

        return "\n".join(lines)


# ==================== 命令行入口 ====================

def list_active():
    """列出当前所有活跃实验"""
    ab = ABFramework(experiments_dir="configs/ab_experiments")
    active = ab.list_active_experiments()

    print(f"[AB] {len(active)} active experiments:")
    if not active:
        print("  (no active experiments, list all below)")
        for exp in ab.get_all_experiments():
            print(f"  - {exp.experiment_id} ({exp.status.value}): {exp.name}")
        print("\nActivate an experiment by setting status='running' in the YAML:")
        print("  configs/ab_experiments/<experiment_id>.yaml")
        return

    for exp in active:
        print(f"  [ACTIVE] {exp.experiment_id}: {exp.name}")
        print(f"    Status: {exp.status.value} | Variants: {len(exp.variants)}")
        for v in exp.variants:
            ctrl = " [control]" if v.is_control else ""
            print(f"      - {v.variant_id}{ctrl} (ratio={v.traffic_ratio})")


def analyze_only(experiment_id: str):
    """分析已有结果（不重新评测）"""
    ab = ABFramework(experiments_dir="configs/ab_experiments")
    runner = ABEvaluationRunner(ab, experiment_id)
    report = runner.analyze()
    print(report.to_markdown())


def run_evaluation(
    experiment_id: str,
    benchmark: str = "quixbugs",
    model_fn_factory: Optional[Callable] = None,
    evaluate_model_fn: Optional[Callable] = None,
):
    """对所有 active 实验运行评测"""
    ab = ABFramework(experiments_dir="configs/ab_experiments")

    # 校验实验存在
    exp = ab.get_experiment(experiment_id)
    if exp is None:
        logger.error(f"[AB] experiment not found: {experiment_id}")
        return None

    # 校验实验状态
    if not exp.is_active():
        logger.warning(
            f"[AB] experiment {experiment_id} is not active "
            f"(status={exp.status.value})"
        )
        logger.info("Activate it first by editing its YAML file")

    runner = ABEvaluationRunner(
        ab_framework=ab,
        experiment_id=experiment_id,
        benchmark=benchmark,
    )

    # 包装 evaluate_model_fn
    evaluate_model_fn = evaluate_model_fn or default_evaluate_model
    model_fn_factory = model_fn_factory or default_model_factory

    base_model_fn = model_fn_factory()
    result = runner.run_with_evaluator(
        base_model_fn=base_model_fn,
        evaluate_model_fn=evaluate_model_fn,
        evaluate_model_kwargs={"benchmark": benchmark, "n_samples": 1},
    )

    print(runner.summary())

    # 自动分析
    report = runner.analyze()
    print("\n" + report.to_markdown())

    return result, report


def default_model_factory():
    """默认模型工厂（用户实际使用时替换为真实模型）"""
    def _dummy(buggy_code, bug_desc, **kw):
        return f"<fixed_code>\n```python\n{buggy_code}\n```\n</fixed_code>"
    return _dummy


def default_evaluate_model(model_fn, benchmark="quixbugs", n_samples=1):
    """默认评测函数（代理到 evaluate_on_benchmark.py）"""
    try:
        from src.eval.evaluate_on_benchmark import evaluate_model
        return evaluate_model(model_fn, benchmark=benchmark, n_samples=n_samples)
    except ImportError:
        # 离线环境回退
        return {"results": [], "note": "evaluate_model import failed"}


def main():
    parser = argparse.ArgumentParser(
        description="A/B-integrated evaluation for CodeFix-Agent",
    )
    parser.add_argument("--experiment", type=str, help="Experiment ID to run")
    parser.add_argument("--benchmark", type=str, default="quixbugs",
                        help="Benchmark name (default: quixbugs)")
    parser.add_argument("--list-active", action="store_true",
                        help="List currently active experiments")
    parser.add_argument("--analyze-only", type=str,
                        help="Analyze existing results without re-running eval")
    parser.add_argument("--experiments-dir", type=str,
                        default="configs/ab_experiments",
                        help="Directory containing experiment YAML files")
    parser.add_argument("--db-path", type=str,
                        default="data/ab_results.db",
                        help="SQLite path for AB results")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    if args.list_active:
        list_active()
        return

    if args.analyze_only:
        analyze_only(args.analyze_only)
        return

    if args.experiment:
        run_evaluation(
            experiment_id=args.experiment,
            benchmark=args.benchmark,
        )
        return

    # 默认行为：列出所有实验
    parser.print_help()
    print("\n\nExample usage:")
    print("  python evaluate_with_ab.py --list-active")
    print("  python evaluate_with_ab.py --experiment cot_prompt_variants")
    print("  python evaluate_with_ab.py --analyze-only cot_prompt_variants")


if __name__ == "__main__":
    main()
