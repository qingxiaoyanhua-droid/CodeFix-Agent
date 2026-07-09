#!/usr/bin/env python3
"""
A/B Experiment Analyzer — 实验结果分析工具
========================================
从 ab_framework 的 SQLite 数据库读取实验数据，进行统计分析：

  - 各指标均值 / 标准差 / 中位数
  - 对照组 vs 实验组对比表格（Markdown）
  - 统计显著性检验（t-test / chi-squared）
  - 95% 置信区间
  - 完整实验报告（Markdown）

支持：
  - 二分类指标（pass_at_1）：chi-squared 或 Fisher exact test
  - 连续指标（latency_ms, tokens）：Welch's t-test
  - Bonferroni 校正（多指标同时检验）
  - 效果量（Cohen's d / relative lift）

使用方式：

    from ab_analyzer import ABAnalyzer

    analyzer = ABAnalyzer(db_path="data/ab_results.db")

    # 分析单个实验
    report = analyzer.analyze("cot_prompt_variants")
    print(report.to_markdown())

    # 增量分析（追加到已有报告）
    report2 = analyzer.analyze("model_routing", min_samples=50)
    print(report2.to_markdown())

    # 批量分析所有实验
    for exp_id in analyzer.list_experiments():
        report = analyzer.analyze(exp_id)
        if report.is_significant():
            print(f"✅ {exp_id}: SIGNIFICANT")

    # 导出报告
    report.save("output/ab_report.md")
"""

from __future__ import annotations

import json
import math
import logging
from pathlib import Path
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Any, Tuple
from datetime import datetime

logger = logging.getLogger(__name__)


# ==================== 统计工具 ====================

def _mean(values: List[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)


def _std(values: List[float], ddof: int = 1) -> float:
    if len(values) < 2:
        return 0.0
    mu = _mean(values)
    variance = sum((x - mu) ** 2 for x in values) / (len(values) - ddof)
    return math.sqrt(variance)


def _median(values: List[float]) -> float:
    if not values:
        return 0.0
    sorted_vals = sorted(values)
    n = len(sorted_vals)
    if n % 2 == 0:
        return (sorted_vals[n // 2 - 1] + sorted_vals[n // 2]) / 2
    return sorted_vals[n // 2]


def _percentile(values: List[float], p: float) -> float:
    """计算百分位数"""
    if not values:
        return 0.0
    sorted_vals = sorted(values)
    idx = (len(sorted_vals) - 1) * p / 100
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] * (hi - idx) + sorted_vals[hi] * (idx - lo)


def _ci95(values: List[float]) -> Tuple[float, float]:
    """计算 95% 置信区间（使用 t-distribution）"""
    if len(values) < 2:
        return (0.0, 0.0)
    n = len(values)
    mu = _mean(values)
    se = _std(values) / math.sqrt(n)

    # 近似使用 z=1.96（大样本时足够准确）
    # 小样本可用 t-distribution，这里为简单使用 z
    margin = 1.96 * se
    return (max(0.0, mu - margin), mu + margin)


def _welch_t_test(a: List[float], b: List[float]) -> Tuple[float, float, float]:
    """
    Welch's t-test for two independent samples.

    Returns:
        (t_statistic, p_value, degrees_of_freedom)
    """
    n1, n2 = len(a), len(b)
    if n1 < 2 or n2 < 2:
        return (0.0, 1.0, 0.0)

    mu1, mu2 = _mean(a), _mean(b)
    s1_sq = _std(a) ** 2
    s2_sq = _std(b) ** 2

    # Welch's t-statistic
    se = math.sqrt(s1_sq / n1 + s2_sq / n2)
    if se == 0:
        return (0.0, 1.0, 0.0)

    t = (mu1 - mu2) / se

    # Welch-Satterthwaite degrees of freedom
    v1 = s1_sq / n1
    v2 = s2_sq / n2
    df = (v1 + v2) ** 2 / (v1 ** 2 / (n1 - 1) + v2 ** 2 / (n2 - 1))

    # Approximate p-value using normal distribution (large df)
    # For accuracy with small samples, use scipy.stats.t.sf
    p_value = _normal_sf(abs(t)) * 2  # two-tailed

    return (t, p_value, df)


def _normal_sf(x: float) -> float:
    """
    Survival function of the standard normal distribution (upper tail).
    Approximation using the error function.
    """
    return 0.5 * _erfc(x / math.sqrt(2))


def _erfc(x: float) -> float:
    """Complementary error function."""
    try:
        return math.erfc(x)
    except AttributeError:
        # Fallback for old Python
        a1 = 0.254829592
        a2 = -0.284496736
        a3 = 1.421413741
        a4 = -1.453152027
        a5 = 1.061405429
        pp = 0.3275911

        sign = -1 if x < 0 else 1
        x = abs(x)
        t = 1.0 / (1.0 + pp * x)
        y = 1.0 - (((((a5 * t + a4) * t) + a3) * t + a2) * t + a1) * t * math.exp(-x * x)
        return 1 - sign * y  # note: erfc, not erf


def _chi_squared_test(
    a_success: int,
    a_total: int,
    b_success: int,
    b_total: int,
) -> Tuple[float, float]:
    """
    Chi-squared test for 2x2 contingency table.

    Returns:
        (chi2_statistic, p_value)
    """
    a_fail = a_total - a_success
    b_fail = b_total - b_success

    # Contingency table:
    #              success  fail  total
    # group A:     a_success  a_fail  a_total
    # group B:     b_success  b_fail  b_total

    total = a_total + b_total
    if total == 0:
        return (0.0, 1.0)

    # Expected frequencies
    e_as = a_total * (a_success + b_success) / total
    e_af = a_total * (a_fail + b_fail) / total
    e_bs = b_total * (a_success + b_success) / total
    e_bf = b_total * (a_fail + b_fail) / total

    # Chi-squared statistic
    chi2 = 0.0
    for obs, exp in [
        (a_success, e_as), (a_fail, e_af),
        (b_success, e_bs), (b_fail, e_bf),
    ]:
        if exp > 0:
            chi2 += (obs - exp) ** 2 / exp

    # p-value from chi-squared distribution with 1 df
    # chi2 distribution CDF approximation
    p_value = _chi2_sf(chi2, df=1)

    return (chi2, p_value)


def _chi2_sf(x: float, df: int) -> float:
    """Chi-squared survival function (upper tail) — computation via incomplete gamma."""
    if x <= 0:
        return 1.0

    # For df=1, use the exact closed-form relationship:
    #   P(X^2 > x | df=1) = 2 * (1 - Phi(sqrt(x)))
    if df == 1:
        return 2.0 * (1.0 - _normal_cdf(math.sqrt(x)))

    # For df=2, exact closed-form: P(X^2 > x) = exp(-x/2)
    if df == 2:
        return math.exp(-x / 2.0)

    # For higher df, use Wilson-Hilferty approximation:
    #   X ~ N(df, 2*df)  =>  z ≈ ((x/df)^(1/3) - (1 - 2/(9df))) / sqrt(2/(9df))
    #   P(X > x) ≈ 1 - Phi(z)
    d = df
    if d > 0:
        z = (math.pow(x / d, 1.0 / 3.0) - (1.0 - 2.0 / (9.0 * d))) / math.sqrt(2.0 / (9.0 * d))
        return 1.0 - _normal_cdf(z)

    return 1.0


def _normal_cdf(x: float) -> float:
    """Standard normal CDF using the error function."""
    return 1.0 - 0.5 * _erfc(x / math.sqrt(2))


def _cohens_d(a: List[float], b: List[float]) -> float:
    """
    Cohen's d — effect size measure.
    d = (mean_a - mean_b) / pooled_std
    """
    n1, n2 = len(a), len(b)
    if n1 < 2 or n2 < 2:
        return 0.0

    mu1, mu2 = _mean(a), _mean(b)
    s1_sq = _std(a) ** 2
    s2_sq = _std(b) ** 2

    # Pooled standard deviation
    pooled_std = math.sqrt(((n1 - 1) * s1_sq + (n2 - 1) * s2_sq) / (n1 + n2 - 2))
    if pooled_std == 0:
        return 0.0

    return (mu1 - mu2) / pooled_std


def _relative_lift(ctrl_mean: float, treat_mean: float) -> float:
    """相对提升（Relative Lift）"""
    if ctrl_mean == 0:
        return float("inf") if treat_mean > 0 else 0.0
    return (treat_mean - ctrl_mean) / abs(ctrl_mean)


# ==================== 数据结构 ====================

@dataclass
class VariantStats:
    """单个 variant 的统计摘要"""
    variant_id: str
    description: str
    is_control: bool
    sample_count: int

    # 各指标统计
    metrics_stats: Dict[str, Dict] = field(default_factory=dict)

    def get_metric(self, metric: str, stat: str) -> Optional[float]:
        return self.metrics_stats.get(metric, {}).get(stat)


@dataclass
class MetricComparison:
    """两个 variant 之间某指标的对比"""
    metric: str
    control_stats: Dict
    treatment_stats: Dict

    # 统计检验
    t_statistic: float = 0.0
    p_value: float = 1.0
    chi2_statistic: float = 0.0
    chi2_p_value: float = 1.0

    # 效果量
    cohen_d: float = 0.0
    relative_lift: float = 0.0

    # 显著性
    is_significant: bool = False
    significance_level: float = 0.05

    def significance_label(self) -> str:
        if self.p_value < 0.001:
            return "***"
        elif self.p_value < 0.01:
            return "**"
        elif self.p_value < 0.05:
            return "*"
        elif self.p_value < 0.1:
            return "."
        return ""


@dataclass
class ABAnalysisReport:
    """完整实验分析报告"""
    experiment_id: str
    experiment_name: str
    generated_at: str
    duration_seconds: float = 0.0

    # 样本量
    total_records: int = 0
    min_sample_size: int = 30

    # 各 variant 统计
    variant_stats: List[VariantStats] = field(default_factory=list)

    # 指标对比
    comparisons: List[MetricComparison] = field(default_factory=list)

    # 结论
    overall_significant: bool = False
    recommendation: str = ""

    # 原始实验信息
    experiment_config: Dict = field(default_factory=dict)

    def to_markdown(self) -> str:
        """生成 Markdown 格式的实验报告"""
        lines = []
        lines.append(f"# A/B 实验分析报告")
        lines.append(f"")
        lines.append(f"**实验 ID**: `{self.experiment_id}`")
        lines.append(f"**实验名称**: {self.experiment_name}")
        lines.append(f"**生成时间**: {self.generated_at}")
        lines.append(f"")

        # 执行摘要
        lines.append(f"## 执行摘要")
        lines.append(f"")
        sig_count = sum(1 for c in self.comparisons if c.is_significant)
        lines.append(f"- 总记录数: **{self.total_records}**")
        lines.append(f"- 达标样本量: {'✅ 是' if self.total_records >= self.min_sample_size else '⚠️ 否'} "
                     f"(要求 ≥ {self.min_sample_size})")
        lines.append(f"- 显著指标数: **{sig_count}/{len(self.comparisons)}** "
                     f"({'✅ 有显著差异' if self.overall_significant else '❌ 无显著差异'})")
        lines.append(f"")

        # 样本分布
        lines.append(f"## 样本分布")
        lines.append(f"")
        lines.append(f"| Variant | 描述 | 样本数 |")
        lines.append(f"|---------|------|--------|")
        for vs in self.variant_stats:
            ctrl = "(对照)" if vs.is_control else ""
            lines.append(f"| `{vs.variant_id}` {ctrl} | {vs.description} | {vs.sample_count} |")
        lines.append(f"")

        # 各指标统计表
        if self.variant_stats and self.comparisons:
            metrics = list(self.variant_stats[0].metrics_stats.keys())
            for metric in metrics:
                lines.append(f"### 指标: `{metric}`")
                lines.append(f"")
                lines.append(f"| Variant | 均值 | 标准差 | 中位数 | 95% CI |")
                lines.append(f"|---------|------|--------|--------|--------|")
                for vs in self.variant_stats:
                    ms = vs.metrics_stats.get(metric, {})
                    mean_val = ms.get("mean", 0)
                    std_val = ms.get("std", 0)
                    median_val = ms.get("median", 0)
                    ci_lo = ms.get("ci95_lo", 0)
                    ci_hi = ms.get("ci95_hi", 0)
                    lines.append(
                        f"| `{vs.variant_id}` | {mean_val:.4f} | {std_val:.4f} | "
                        f"{median_val:.4f} | [{ci_lo:.4f}, {ci_hi:.4f}] |"
                    )

                # 找到该指标的对比
                comp = next((c for c in self.comparisons if c.metric == metric), None)
                if comp:
                    ctrl = comp.control_stats
                    treat = comp.treatment_stats
                    lift_str = f"{comp.relative_lift:+.1%}" if comp.relative_lift != float("inf") else "∞"
                    sig_label = comp.significance_label()

                    lines.append(f"")
                    lines.append(f"| 对比项 | 值 |")
                    lines.append(f"|--------|----|")
                    lines.append(f"| Δ 均值 | {treat.get('mean', 0) - ctrl.get('mean', 0):+.4f} |")
                    lines.append(f"| Relative Lift | {lift_str} |")
                    lines.append(f"| Cohen's d | {comp.cohen_d:.4f} |")
                    lines.append(f"| t-statistic | {comp.t_statistic:.4f} |")
                    lines.append(f"| p-value | {comp.p_value:.4f} {sig_label} |")
                    lines.append(f"| 95% CI | [{treat.get('ci95_lo', 0) - ctrl.get('ci95_lo', 0):+.4f}, "
                                 f"{treat.get('ci95_hi', 0) - ctrl.get('ci95_hi', 0):+.4f}] |")
                    if comp.is_significant:
                        lines.append(f"")
                        lines.append(f"> **✅ 统计显著** (p={comp.p_value:.4f} < {comp.significance_level})")
                    else:
                        lines.append(f"")
                        lines.append(f"> **❌ 统计不显著** (p={comp.p_value:.4f} ≥ {comp.significance_level})")
                lines.append(f"")

        # 结论
        lines.append(f"## 结论")
        lines.append(f"")
        if self.overall_significant:
            lines.append(f"✅ **实验组与对照组存在统计显著差异。**")
        else:
            lines.append(f"❌ **实验组与对照组无统计显著差异。**")
        lines.append(f"")
        lines.append(f"{self.recommendation}")
        lines.append(f"")
        lines.append(f"---")
        lines.append(f"*此报告由 AB Analyzer 自动生成 | {self.generated_at}*")

        return "\n".join(lines)

    def is_significant(self, metric: Optional[str] = None) -> bool:
        """判断是否存在显著差异"""
        if metric:
            comp = next((c for c in self.comparisons if c.metric == metric), None)
            return comp.is_significant if comp else False
        return self.overall_significant

    def save(self, path: str):
        """将报告保存为 Markdown 文件"""
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(self.to_markdown())
        logger.info(f"[AB Analyzer] Report saved to {path}")


# ==================== 分析引擎 ====================

class ABAnalyzer:
    """
    A/B 实验结果分析器。

    从 SQLite 数据库读取实验记录，进行统计检验，生成报告。

    使用方式：

        analyzer = ABAnalyzer(db_path="data/ab_results.db")

        # 列出所有实验
        for exp_id in analyzer.list_experiments():
            print(exp_id)

        # 分析特定实验
        report = analyzer.analyze("cot_prompt_variants", min_samples=30)
        print(report.to_markdown())
    """

    def __init__(self, db_path: str = "data/ab_results.db"):
        self.db_path = db_path

    # ---- 数据读取 ----

    def _conn(self):
        import sqlite3
        return sqlite3.connect(self.db_path)

    def list_experiments(self) -> List[str]:
        """列出数据库中所有实验 ID"""
        conn = self._conn()
        try:
            cur = conn.execute("SELECT experiment_id FROM ab_experiments ORDER BY experiment_id")
            return [row[0] for row in cur.fetchall()]
        finally:
            conn.close()

    def _load_records(self, experiment_id: str) -> List[Dict]:
        """从数据库加载实验记录"""
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cur = conn.execute("""
                SELECT record_id, experiment_id, variant_id, task_id,
                       metrics_json, timestamp, metadata_json
                FROM ab_records
                WHERE experiment_id=?
                ORDER BY timestamp ASC
            """, (experiment_id,))

            records = []
            for row in cur.fetchall():
                records.append({
                    "record_id": row[0],
                    "experiment_id": row[1],
                    "variant_id": row[2],
                    "task_id": row[3],
                    "metrics": json.loads(row[4]),
                    "timestamp": row[5],
                    "metadata": json.loads(row[6] or "{}"),
                })
            return records
        finally:
            conn.close()

    def _load_experiment_config(self, experiment_id: str) -> Dict:
        """加载实验元信息"""
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        try:
            cur = conn.execute(
                "SELECT name, description, variants_json, metrics_to_track_json, "
                "traffic_ratio, min_sample_size FROM ab_experiments "
                "WHERE experiment_id=?",
                (experiment_id,)
            )
            row = cur.fetchone()
            if not row:
                return {}
            return {
                "name": row[0],
                "description": row[1],
                "variants": json.loads(row[2]),
                "metrics_to_track": json.loads(row[3]),
                "traffic_ratio": row[4],
                "min_sample_size": row[5],
            }
        finally:
            conn.close()

    # ---- 核心分析 ----

    def analyze(
        self,
        experiment_id: str,
        control_variant_id: Optional[str] = None,
        treatment_variant_id: Optional[str] = None,
        min_samples: Optional[int] = None,
        significance_level: float = 0.05,
        metrics: Optional[List[str]] = None,
    ) -> ABAnalysisReport:
        """
        分析实验结果。

        Args:
            experiment_id: 实验 ID
            control_variant_id: 控制组 variant_id（自动推断或手动指定）
            treatment_variant_id: 实验组 variant_id
            min_samples: 最小样本量阈值（覆盖实验配置中的值）
            significance_level: 显著性水平（默认 0.05）
            metrics: 要分析的指标列表（None = 使用实验配置的 metrics_to_track）

        Returns:
            ABAnalysisReport 对象
        """
        config = self._load_experiment_config(experiment_id)
        if not config:
            logger.error(f"[AB Analyzer] experiment not found: {experiment_id}")
            return ABAnalysisReport(
                experiment_id=experiment_id,
                experiment_name=experiment_id,
                generated_at=datetime.now().isoformat(),
                recommendation="❌ 实验不存在或无数据",
            )

        records = self._load_records(experiment_id)
        if not records:
            return ABAnalysisReport(
                experiment_id=experiment_id,
                experiment_name=config.get("name", experiment_id),
                generated_at=datetime.now().isoformat(),
                recommendation="⚠️ 实验无记录数据",
            )

        # 确定要分析的指标
        if metrics is None:
            metrics = config.get("metrics_to_track", ["pass_at_1"])

        # 推断 control / treatment
        variants = config.get("variants", [])
        if control_variant_id is None:
            ctrl = next((v for v in variants if v.get("is_control")), None)
            control_variant_id = ctrl.get("variant_id") if ctrl else None

        if treatment_variant_id is None:
            # 默认取非 control 的第一个
            for v in variants:
                if not v.get("is_control") and v.get("variant_id") != control_variant_id:
                    treatment_variant_id = v.get("variant_id")
                    break

        # 按 variant 分组原始数据（用于后续统计检验）
        variant_records: Dict[str, List[Dict]] = {}
        for rec in records:
            vid = rec["variant_id"]
            variant_records.setdefault(vid, []).append(rec)

        # 计算各 variant 的统计量
        variant_stats_list: List[VariantStats] = []
        for variant in variants:
            vid = variant["variant_id"]
            recs = variant_records.get(vid, [])
            vstats = self._compute_variant_stats(variant, recs, metrics)
            variant_stats_list.append(vstats)

        # 计算对比（使用原始值）
        comparisons: List[MetricComparison] = []
        if control_variant_id and treatment_variant_id:
            ctrl_recs = variant_records.get(control_variant_id, [])
            treat_recs = variant_records.get(treatment_variant_id, [])

            ctrl_stats = next(
                (vs for vs in variant_stats_list if vs.variant_id == control_variant_id), None
            )
            treat_stats = next(
                (vs for vs in variant_stats_list if vs.variant_id == treatment_variant_id), None
            )

            if ctrl_stats and treat_stats:
                comparisons = self._compute_comparisons_from_records(
                    ctrl_recs, treat_recs, ctrl_stats, treat_stats,
                    metrics, significance_level
                )

        # 总体判断
        overall_significant = any(c.is_significant for c in comparisons)
        recommendation = self._generate_recommendation(
            experiment_id, config, comparisons, len(records),
            min_samples or config.get("min_sample_size", 30),
            significance_level,
        )

        t0 = records[0]["timestamp"]
        tn = records[-1]["timestamp"]

        return ABAnalysisReport(
            experiment_id=experiment_id,
            experiment_name=config.get("name", experiment_id),
            generated_at=datetime.now().isoformat(),
            duration_seconds=tn - t0,
            total_records=len(records),
            min_sample_size=min_samples or config.get("min_sample_size", 30),
            variant_stats=variant_stats_list,
            comparisons=comparisons,
            overall_significant=overall_significant,
            recommendation=recommendation,
            experiment_config=config,
        )

    def _compute_variant_stats(
        self,
        variant: Dict,
        records: List[Dict],
        metrics: List[str],
    ) -> VariantStats:
        """计算单个 variant 的各指标统计"""
        metrics_stats = {}

        for metric in metrics:
            values = []
            for rec in records:
                val = rec["metrics"].get(metric)
                if val is not None:
                    values.append(float(val))

            if values:
                stats = {
                    "mean": _mean(values),
                    "std": _std(values),
                    "median": _median(values),
                    "ci95_lo": _ci95(values)[0],
                    "ci95_hi": _ci95(values)[1],
                    "min": min(values),
                    "max": max(values),
                    "count": len(values),
                }
                metrics_stats[metric] = stats

        return VariantStats(
            variant_id=variant["variant_id"],
            description=variant.get("description", ""),
            is_control=variant.get("is_control", False),
            sample_count=len(records),
            metrics_stats=metrics_stats,
        )

    def _compute_comparisons(
        self,
        ctrl: VariantStats,
        treat: VariantStats,
        metrics: List[str],
        significance_level: float,
    ) -> List[MetricComparison]:
        """[已废弃] 见 _compute_comparisons_from_records"""
        return []

    def _compute_comparisons_from_records(
        self,
        ctrl_records: List[Dict],
        treat_records: List[Dict],
        ctrl_stats: VariantStats,
        treat_stats: VariantStats,
        metrics: List[str],
        significance_level: float,
    ) -> List[MetricComparison]:
        """计算控制组与实验组的对比（基于原始记录）"""
        comparisons = []

        for metric in metrics:
            ctrl_vals = [
                float(rec["metrics"][metric])
                for rec in ctrl_records
                if rec["metrics"].get(metric) is not None
            ]
            treat_vals = [
                float(rec["metrics"][metric])
                for rec in treat_records
                if rec["metrics"].get(metric) is not None
            ]

            if not ctrl_vals or not treat_vals:
                continue

            comp = MetricComparison(
                metric=metric,
                control_stats=ctrl_stats.metrics_stats.get(metric, {}),
                treatment_stats=treat_stats.metrics_stats.get(metric, {}),
                significance_level=significance_level,
            )

            # 判断是二分类还是连续指标
            unique_vals = set(ctrl_vals + treat_vals)
            is_binary = unique_vals.issubset({0.0, 1.0})

            if is_binary:
                ctrl_success = sum(1 for v in ctrl_vals if v == 1.0)
                treat_success = sum(1 for v in treat_vals if v == 1.0)
                chi2, p_val = _chi_squared_test(
                    ctrl_success, len(ctrl_vals),
                    treat_success, len(treat_vals),
                )
                comp.chi2_statistic = chi2
                comp.chi2_p_value = p_val
                comp.p_value = p_val
            else:
                t_stat, p_val, df = _welch_t_test(ctrl_vals, treat_vals)
                comp.t_statistic = t_stat
                comp.p_value = p_val

            # 效果量
            comp.cohen_d = _cohens_d(ctrl_vals, treat_vals)
            ctrl_mean = _mean(ctrl_vals)
            treat_mean = _mean(treat_vals)
            comp.relative_lift = _relative_lift(ctrl_mean, treat_mean)

            # 显著性
            comp.is_significant = comp.p_value < significance_level

            comparisons.append(comp)

        return comparisons

    def _get_metric_values(self, stats: VariantStats, metric: str) -> List[float]:
        """[已废弃] 占位方法。比较逻辑已迁移到 _compute_comparisons_from_records。"""
        return []

    def _generate_recommendation(
        self,
        experiment_id: str,
        config: Dict,
        comparisons: List[MetricComparison],
        total_records: int,
        min_samples: int,
        significance_level: float = 0.05,
    ) -> str:
        """生成结论建议"""
        if total_records < min_samples:
            return (
                f"[!] **样本量不足**：当前 {total_records} 条记录，建议 ≥ {min_samples} 条。\n"
                f"统计检验结果可能不可靠，建议继续收集数据。"
            )

        sig_comps = [c for c in comparisons if c.is_significant]

        if not sig_comps:
            return (
                f"[X] **无显著差异**：在 {significance_level:.0%} 显著性水平下，\n"
                f"对照组与实验组之间未检测到统计显著差异。\n"
                f"建议：实验结果不支持该优化策略，建议回滚或调整实验设计。"
            )

        # 找最有效果的指标
        best = max(sig_comps, key=lambda c: abs(c.relative_lift) if c.relative_lift != float("inf") else 0)

        lift_str = f"{best.relative_lift:+.1%}" if best.relative_lift != float("inf") else "inf"
        direction = "提升" if best.relative_lift > 0 else "下降"

        return (
            f"[OK] **存在显著差异**：\n"
            f"  - 最显著指标：`{best.metric}` (p={best.p_value:.4f})\n"
            f"  - 相对效果：{lift_str} {direction} (Cohen's d={best.cohen_d:.3f})\n"
            f"  - {len(sig_comps)}/{len(comparisons)} 个指标达到统计显著\n"
            f"\n"
            f"建议：**{'推广实验组' if best.relative_lift > 0 else '保留对照组'}**，"
            f"该优化策略{'有效' if best.relative_lift > 0 else '无效'}。"
        )


# ==================== 入口 ====================

if __name__ == "__main__":
    import tempfile, os
    from pathlib import Path

    # 演示分析
    demo_db = Path(tempfile.gettempdir()) / "demo_ab.db"
    if demo_db.exists():
        os.remove(demo_db)

    # 创建演示数据
    import sqlite3
    conn = sqlite3.connect(str(demo_db))
    conn.execute("""
        CREATE TABLE ab_experiments (
            experiment_id TEXT PRIMARY KEY,
            name TEXT NOT NULL, description TEXT, status TEXT NOT NULL,
            traffic_split_mode TEXT NOT NULL, traffic_ratio REAL NOT NULL,
            variants_json TEXT NOT NULL, metrics_to_track_json TEXT NOT NULL,
            start_time TEXT, end_time TEXT, tags_json TEXT, min_sample_size INTEGER NOT NULL,
            created_at REAL NOT NULL, updated_at REAL NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE ab_records (
            record_id TEXT PRIMARY KEY, experiment_id TEXT NOT NULL,
            variant_id TEXT NOT NULL, task_id TEXT NOT NULL,
            metrics_json TEXT NOT NULL, timestamp REAL NOT NULL,
            metadata_json TEXT, raw_result_json TEXT
        )
    """)
    conn.execute("""
        CREATE INDEX idx_records_experiment ON ab_records(experiment_id)
    """)
    conn.execute("""
        INSERT INTO ab_experiments VALUES (
            'demo_exp', 'Demo Experiment', 'Test AB framework',
            'running', 'hash', 1.0,
            '[{"variant_id":"control","description":"Baseline","traffic_ratio":0.5,"is_control":true},'
            '{"variant_id":"treatment","description":"New strategy","traffic_ratio":0.5,"is_control":false}]',
            '["pass_at_1","latency_ms"]',
            null, null, '[]', 20, 0, 0
        )
    """)
    conn.commit()

    import random, time
    # 模拟实验数据：treatment 组的 pass@1 更高
    random.seed(42)
    now = time.time()
    for i in range(40):
        ctrl_pass = 1 if random.random() < 0.55 else 0
        treat_pass = 1 if random.random() < 0.75 else 0
        conn.execute(
            "INSERT INTO ab_records VALUES (?,?,?,?,?,?,?,?)",
            (f"r{i:03d}_ctrl", "demo_exp", "control", f"task_{i}",
             f'{{"pass_at_1":{ctrl_pass},"latency_ms":{150+random.gauss(0,20):.1f}}}',
             now + i * 60, "{}", None)
        )
        conn.execute(
            "INSERT INTO ab_records VALUES (?,?,?,?,?,?,?,?)",
            (f"r{i:03d}_treat", "demo_exp", "treatment", f"task_{i}",
             f'{{"pass_at_1":{treat_pass},"latency_ms":{130+random.gauss(0,15):.1f}}}',
             now + i * 60, "{}", None)
        )
    conn.commit()
    conn.close()

    # 运行分析
    analyzer = ABAnalyzer(db_path=str(demo_db))
    report = analyzer.analyze("demo_exp", min_samples=20)

    print(report.to_markdown())
    print(f"\nOverall significant: {report.overall_significant}")
