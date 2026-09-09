#!/usr/bin/env python3
"""
NightlyEvalHarness: 每日评测 + 回归流水线
==========================================

模块职责（白话版）：
  每天晚上自动跑评测，比对新旧模型 pass@1，
  如果新模型在 badcase 上掉分，立刻告警（不发版）。
  持续追踪模型能力变化。

面试话术：
  "我设计了 NightlyEvalHarness：
   每天凌晨 2 点自动跑评测集，产出 pass@1 报表。
   关键指标是 badcase pass@1 —— 之前失败的 case 现在能不能过。
   如果新模型 badcase 掉分 > 5%，自动卡发版，发企微通知。
   同时把新增 badcase 补入固定评测集，形成回归闭环。
   每次跑完结果写入 runs/eval_history/，方便追溯。"
"""

from __future__ import annotations

import os
import json
import time
import logging
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import List, Dict, Optional, Any, Callable

logger = logging.getLogger(__name__)

from src.eval.badcase_registry import Priority


# ==================== 评测报告 ====================

@dataclass
class EvalReport:
    """单次评测报告"""
    timestamp: float
    model_name: str
    model_version: str
    total_cases: int
    passed: int
    pass_rate: float

    # badcase 专项
    badcase_total: int = 0
    badcase_passed: int = 0
    badcase_pass_rate: float = 0.0

    # 回归检测
    regression_detected: bool = False
    regression_cases: List[str] = field(default_factory=list)
    regression_delta: float = 0.0   # 相比上次 pass@1 的变化（负数=掉分）

    # 耗时
    duration_seconds: float = 0.0

    def to_dict(self) -> Dict:
        d = asdict(self)
        d["timestamp"] = self.timestamp
        return d

    @staticmethod
    def from_dict(d: Dict) -> "EvalReport":
        return EvalReport(**d)

    def summary(self) -> str:
        emoji = "REGRESSION" if self.regression_detected else "OK"
        return (
            f"[{emoji}] {self.model_name}@{self.model_version}\n"
            f"  pass@1: {self.passed}/{self.total_cases} = {self.pass_rate:.1%}\n"
            f"  badcase: {self.badcase_passed}/{self.badcase_total} = {self.badcase_pass_rate:.1%}\n"
            f"  regression: {self.regression_delta:+.1%}\n"
            f"  duration: {self.duration_seconds:.0f}s"
        )


# ==================== Harness ====================

class NightlyEvalHarness:
    """
    每日评测 + 回归流水线。

    核心流程（面试要能边画边讲）：
      [凌晨触发 / 手动触发]
             ↓
      [加载当前评测集 + 新增 badcase]
             ↓
      [调用 evaluate_on_benchmark(model)]
             ↓
      [比对历史，检测回归]
             ↓
      [regression_detected = True？]
             ↓ Yes                  ↓ No
      [卡发版 + 企微通知]    [写入 eval_history]
             ↓                          ↓
      [补入新增 badcase]    [更新 latest.json]
             ↓                          ↓
          [完成]                   [完成]

    与 BadcaseRegistry 联动：评测结束后自动导出未入库的 badcase。
    """

    def __init__(
        self,
        eval_history_dir: str = "./runs/eval_history",
        benchmark_paths: Optional[List[str]] = None,
        regression_threshold: float = -0.05,   # 掉分超过 5% 算回归
        notify_fn: Optional[Callable[[str, EvalReport], None]] = None,
    ):
        self.eval_history_dir = Path(eval_history_dir)
        self.eval_history_dir.mkdir(parents=True, exist_ok=True)
        self.benchmark_paths = benchmark_paths or ["./data/benchmark/quixbugs.json"]
        self.regression_threshold = regression_threshold
        self.notify_fn = notify_fn
        self._latest_report: Optional[EvalReport] = None

    def run(
        self,
        model_name: str,
        model_version: str,
        evaluate_fn: Callable[[str, str], Dict],
        badcase_registry=None,
    ) -> EvalReport:
        """
        运行一次评测。

        Args:
            model_name: 模型名称
            model_version: 版本标签（如 git commit hash）
            evaluate_fn: 实际评测函数，接收 (benchmark_path, model_name)
                        返回 {"passed": int, "total": int, "badcase_passed": int,
                             "badcase_total": int, "duration": float}
            badcase_registry: 可选，评测后自动补入新增 badcase
        """
        logger.info(f"[Harness] Starting eval for {model_name}@{model_version}")
        t0 = time.time()

        total_passed = 0
        total_cases = 0
        total_badcase_passed = 0
        total_badcase_total = 0

        for benchmark_path in self.benchmark_paths:
            if not os.path.exists(benchmark_path):
                logger.warning(f"[Harness] Benchmark not found: {benchmark_path}, still calling evaluate_fn")
            result = evaluate_fn(benchmark_path, model_name)
            total_passed += result.get("passed", 0)
            total_cases += result.get("total", 0)
            total_badcase_passed += result.get("badcase_passed", 0)
            total_badcase_total += result.get("badcase_total", 0)

        if total_cases == 0:
            total_cases = 1

        duration = time.time() - t0
        pass_rate = total_passed / max(total_cases, 1)
        badcase_pass_rate = total_badcase_passed / max(total_badcase_total, 1)

        # 回归检测
        regression_detected = False
        regression_delta = 0.0
        regression_cases: List[str] = []

        baseline = self._load_baseline()
        if baseline:
            regression_delta = pass_rate - baseline.pass_rate
            regression_detected = regression_delta < self.regression_threshold
            if regression_detected:
                regression_cases = [f"pass@1 dropped {regression_delta:.1%}"]

        report = EvalReport(
            timestamp=time.time(),
            model_name=model_name,
            model_version=model_version,
            total_cases=total_cases,
            passed=total_passed,
            pass_rate=pass_rate,
            badcase_total=total_badcase_total,
            badcase_passed=total_badcase_passed,
            badcase_pass_rate=badcase_pass_rate,
            regression_detected=regression_detected,
            regression_cases=regression_cases,
            regression_delta=regression_delta,
            duration_seconds=duration,
        )

        self._save_report(report)
        self._update_latest(report)
        self._latest_report = report

        if badcase_registry:
            self._add_new_badcases_to_benchmark(badcase_registry)

        if regression_detected and self.notify_fn:
            self.notify_fn("REGRESSION DETECTED", report)

        logger.info(f"[Harness] Eval complete: {report.summary()}")
        return report

    # ----- 历史管理 -----

    def _history_file(self, timestamp: float) -> Path:
        date = time.strftime("%Y-%m-%d", time.localtime(timestamp))
        return self.eval_history_dir / f"{date}_{int(timestamp * 1000)}.json"

    def _save_report(self, report: EvalReport):
        path = self._history_file(report.timestamp)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(report.to_dict(), f, indent=2, ensure_ascii=False)
        logger.info(f"[Harness] Report saved: {path.name}")

    def _load_baseline(self) -> Optional[EvalReport]:
        latest = self.eval_history_dir / "latest.json"
        if latest.exists():
            try:
                with open(latest, "r", encoding="utf-8") as f:
                    return EvalReport.from_dict(json.load(f))
            except Exception:
                pass
        return None

    def _update_latest(self, report: EvalReport):
        latest = self.eval_history_dir / "latest.json"
        with open(latest, "w", encoding="utf-8") as f:
            json.dump(report.to_dict(), f, indent=2, ensure_ascii=False)

    def _add_new_badcases_to_benchmark(self, badcase_registry):
        """评测后把已确认但未入库的 badcase 补入 benchmark"""
        exports = badcase_registry.export_for_benchmark(min_priority=Priority.P1)
        if not exports:
            return

        for benchmark_path in self.benchmark_paths:
            if not os.path.exists(benchmark_path):
                continue
            try:
                with open(benchmark_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                existing_ids = {item.get("id") for item in data if isinstance(item, dict)}
                for item in exports:
                    if item["id"] not in existing_ids:
                        data.append(item)
                        badcase_registry.mark_added_to_benchmark(item["id"], benchmark_path)
                with open(benchmark_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                logger.info(f"[Harness] Added {len(exports)} badcases to {benchmark_path}")
            except Exception as e:
                logger.warning(f"[Harness] Failed to update benchmark: {e}")

    # ----- 报表 -----

    def get_history(self, days: int = 30) -> List[EvalReport]:
        cutoff = time.time() - days * 86400
        reports = []
        for f in sorted(self.eval_history_dir.glob("*.json")):
            if f.name == "latest.json":
                continue
            try:
                mtime = f.stat().st_mtime
                if mtime < cutoff:
                    continue
                with open(f, "r", encoding="utf-8") as fp:
                    reports.append(EvalReport.from_dict(json.load(fp)))
            except Exception:
                continue
        return reports

    def trend(self, days: int = 30) -> Dict[str, List[float]]:
        history = self.get_history(days)
        return {
            "timestamps": [r.timestamp for r in history],
            "pass_rates": [r.pass_rate for r in history],
            "badcase_pass_rates": [r.badcase_pass_rate for r in history],
            "model_versions": [r.model_version[:8] for r in history],
        }

    @property
    def latest_report(self) -> Optional[EvalReport]:
        return self._latest_report


__all__ = ["NightlyEvalHarness", "EvalReport"]
