#!/usr/bin/env python3
"""
Smoke Test for A/B Framework
============================
快速验证 ab_framework.py 和 ab_analyzer.py 可正常导入、配置解析、路由分流。

运行方式：
    python tests/test_ab_framework.py
"""

import sys
import os
import tempfile
import shutil
from pathlib import Path

# 添加项目路径
_inner = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_inner))

import logging
logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
logger = logging.getLogger("ab_test")


def test_yaml_parsing():
    """测试 YAML 配置解析"""
    print("\n[Test 1] YAML 解析")
    from src.eval.ab_framework import (
        ABFramework,
        ExperimentStatus,
        TrafficSplitMode,
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        # 创建测试 YAML
        yaml_content = """
name: 测试实验
description: 单元测试
status: running
traffic_split_mode: hash
traffic_ratio: 1.0
min_sample_size: 20
metrics_to_track:
  - pass_at_1
  - latency_ms
variants:
  - variant_id: control
    description: baseline
    traffic_ratio: 0.5
    is_control: true
    params:
      temperature: 0.5
    prompt_suffix: ""
  - variant_id: treatment
    description: new
    traffic_ratio: 0.5
    is_control: false
    prompt_suffix: test suffix
    params:
      temperature: 0.8
"""
        yaml_path = tmpdir / "test_exp.yaml"
        yaml_path.write_text(yaml_content, encoding="utf-8")

        ab = ABFramework(
            experiments_dir=str(tmpdir),
            db_path=str(tmpdir / "test.db"),
            auto_load=True,
        )

        exp = ab.get_experiment("test_exp")
        assert exp is not None, "Failed to load experiment"
        assert exp.name == "测试实验"
        assert exp.status == ExperimentStatus.RUNNING
        assert exp.traffic_split_mode == TrafficSplitMode.HASH
        assert len(exp.variants) == 2
        assert exp.variants[0].is_control
        assert exp.variants[1].prompt_suffix == "test suffix"

        print(f"  [OK] Loaded experiment: {exp.experiment_id}")
        print(f"  [OK] Variants: {[v.variant_id for v in exp.variants]}")
        print(f"  [OK] Status: {exp.status.value}")
        print(f"  [OK] is_control: {[v.is_control for v in exp.variants]}")


def test_traffic_splitting():
    """测试流量分割是否均匀"""
    print("\n[Test 2] 流量分割")
    from src.eval.ab_framework import ABFramework

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        yaml_content = """
name: split test
status: running
variants:
  - variant_id: control
    traffic_ratio: 0.5
    is_control: true
  - variant_id: treatment
    traffic_ratio: 0.5
    is_control: false
"""
        (tmpdir / "split_test.yaml").write_text(yaml_content, encoding="utf-8")

        ab = ABFramework(
            experiments_dir=str(tmpdir),
            db_path=str(tmpdir / "test.db"),
            auto_load=True,
        )

        counts = {"control": 0, "treatment": 0}
        n_requests = 1000
        for i in range(n_requests):
            v = ab.get_variant(f"req_{i}", "split_test")
            counts[v.variant_id] += 1

        ctrl_ratio = counts["control"] / n_requests
        treat_ratio = counts["treatment"] / n_requests

        print(f"  Request count: {n_requests}")
        print(f"  control: {ctrl_ratio:.3f}")
        print(f"  treatment: {treat_ratio:.3f}")

        # 期望 ±3% 容差
        assert 0.47 < ctrl_ratio < 0.53, f"control ratio out of range: {ctrl_ratio}"
        assert 0.47 < treat_ratio < 0.53, f"treatment ratio out of range: {treat_ratio}"
        print(f"  [OK] Split is balanced (+/-3%)")


def test_determinism():
    """测试同一 request_id 永远路由到同一 variant"""
    print("\n[Test 3] 路由确定性")
    from src.eval.ab_framework import ABFramework

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        yaml_content = """
name: determinism
status: running
variants:
  - variant_id: a
    traffic_ratio: 0.5
  - variant_id: b
    traffic_ratio: 0.5
"""
        (tmpdir / "det.yaml").write_text(yaml_content, encoding="utf-8")

        ab = ABFramework(
            experiments_dir=str(tmpdir),
            db_path=str(tmpdir / "test.db"),
            auto_load=True,
        )

        # 同一 request_id 多次调用，结果应一致
        first = ab.get_variant("fixed_request_id", "det")
        for _ in range(10):
            v = ab.get_variant("fixed_request_id", "det")
            assert v.variant_id == first.variant_id, "Determinism broken!"

        print(f"  Request 'fixed_request_id' -> variant='{first.variant_id}'")
        print(f"  [OK] Determinism verified (10/10 consistent)")


def test_record_and_analyze():
    """测试完整 record + analyze 流程"""
    print("\n[Test 4] 记录 + 分析")
    from src.eval.ab_framework import ABFramework
    from src.eval.ab_analyzer import ABAnalyzer

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        db_path = str(tmpdir / "test.db")

        yaml_content = """
name: analyze test
status: running
min_sample_size: 20
metrics_to_track: [pass_at_1, latency_ms]
variants:
  - variant_id: control
    traffic_ratio: 0.5
    is_control: true
  - variant_id: treatment
    traffic_ratio: 0.5
    is_control: false
"""
        (tmpdir / "analyze_test.yaml").write_text(yaml_content, encoding="utf-8")

        ab = ABFramework(
            experiments_dir=str(tmpdir),
            db_path=db_path,
            auto_load=True,
        )

        import random
        random.seed(42)

        # 模拟 50 个请求，treatment 的 pass_at_1 显著更高
        for i in range(50):
            r = random.random()
            if r < 0.3:
                v = ab.get_variant(f"task_{i}", "analyze_test")
            else:
                v = None

            if v is None:
                # 跳过
                continue

            passed = (1.0 if random.random() < (0.55 if v.variant_id == "control" else 0.85) else 0.0)
            latency = random.gauss(150, 20) if v.variant_id == "control" else random.gauss(120, 15)

            ab.record(
                experiment_id="analyze_test",
                variant_id=v.variant_id,
                task_id=f"task_{i}",
                metrics={"pass_at_1": passed, "latency_ms": latency},
            )

        # 运行分析
        analyzer = ABAnalyzer(db_path=db_path)
        report = analyzer.analyze("analyze_test", min_samples=15)

        print(f"  Records: {report.total_records}")
        print(f"  Variants: {[vs.variant_id for vs in report.variant_stats]}")
        print(f"  Overall significant: {report.overall_significant}")

        # 找到 pass_at_1 的对比
        pass_at_1_comp = next(
            (c for c in report.comparisons if c.metric == "pass_at_1"), None
        )
        assert pass_at_1_comp is not None, "pass_at_1 not compared"

        print(f"  pass_at_1: control={pass_at_1_comp.control_stats['mean']:.3f}, "
              f"treatment={pass_at_1_comp.treatment_stats['mean']:.3f}")
        print(f"  Lift: {pass_at_1_comp.relative_lift:+.1%}")
        print(f"  p-value: {pass_at_1_comp.p_value:.4f}")
        print(f"  Cohen's d: {pass_at_1_comp.cohen_d:.3f}")

        # 检查 report 可以序列化为 markdown
        md = report.to_markdown()
        assert "# A/B 实验分析报告" in md
        assert "执行摘要" in md
        print(f"  [OK] Markdown report generated ({len(md)} chars)")
        print(f"  [OK] Recommendation: {report.recommendation[:80]}")


def test_extract_metrics():
    """测试标准指标提取"""
    print("\n[Test 5] extract_standard_metrics")
    from src.eval.ab_framework import extract_standard_metrics

    # 模拟各种 result 格式
    formats = [
        {"success": True, "time_ms": 100.5, "quality_score": 0.85},
        {"passed": True, "test_passed": True, "latency_ms": 200},
        {"test_passed": False, "total_time_ms": 300.0, "score": 0.5},
        {"error": "fail", "token_count": 1500},
    ]

    for i, fmt in enumerate(formats):
        metrics = extract_standard_metrics(fmt)
        print(f"  Format {i+1}: {list(fmt.keys())[:3]} -> {list(metrics.keys())}")

    # 第一个格式应该有 pass_at_1
    m = extract_standard_metrics({"success": True})
    assert m.get("pass_at_1") == 1.0

    print(f"  [OK] Metric extraction works across formats")


def main():
    print("=" * 60)
    print(" A/B FRAMEWORK SMOKE TESTS")
    print("=" * 60)

    try:
        test_yaml_parsing()
        test_traffic_splitting()
        test_determinism()
        test_record_and_analyze()
        test_extract_metrics()

        print("\n" + "=" * 60)
        print(" [PASS] ALL TESTS PASSED")
        print("=" * 60)
        return 0

    except AssertionError as e:
        print(f"\n[FAIL] Assertion failed: {e}")
        return 1
    except Exception as e:
        print(f"\n[ERROR] {e}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
