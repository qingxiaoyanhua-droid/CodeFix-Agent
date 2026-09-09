#!/usr/bin/env python3
"""Smoke test: BadcaseRegistry + NightlyEvalHarness."""
import sys, os
sys.path.insert(0, r'd:\VscodeProject\repobugfix_complete_project')

from src.eval.badcase_registry import BadcaseRegistry, BadcaseFlightLoop, Priority
from src.eval.nightly_harness import NightlyEvalHarness, EvalReport

# ==================== BadcaseRegistry ====================

TEMP = "runs/test_badcase.json"
registry = BadcaseRegistry(storage_path=TEMP, auto_triage=True)

bc1 = registry.register(
    buggy_code="def foo(): return 1/0",
    bug_description="ZeroDivisionError in foo",
    model_output="def foo(): pass",
    error_type="runtime_error",
    tags=["division"],
)
bc2 = registry.register(
    buggy_code="def bar(): return [1,2][5]",
    bug_description="IndexError in bar",
    model_output="",
    error_type="crash",
    tags=["index"],
)
bc3 = registry.register(
    buggy_code="def baz(): return x + 1",
    bug_description="UnboundLocalError in baz",
    model_output="x = 0\ndef baz(): return x + 1",
    error_type="wrong_answer",
    tags=["scope"],
)

print(f"Registered: {bc1.id}, {bc2.id}, {bc3.id}")
assert bc2.priority == Priority.P0, f"crash should be P0, got {bc2.priority}"
assert bc3.priority == Priority.P1, f"wrong_answer should be P1, got {bc3.priority}"
print(f"Auto triage: bc1={bc1.priority.name}, bc2={bc2.priority.name}, bc3={bc3.priority.name}")

stats = registry.stats()
print(f"Stats: {stats}")
assert stats["total"] == 3
assert stats["pending_p0"] == 1

dup = registry.register(
    buggy_code="def foo(): return 1/0",
    bug_description="ZeroDivisionError in foo",
    model_output="def foo(): pass",
    error_type="runtime_error",
)
assert dup.id == bc1.id
assert len(registry._cases) == 3

registry.confirm(bc2.id, root_cause="model misunderstands division by zero", reviewer="alice")
bc2r = registry.find(bc2.id)
assert bc2r.review_status == "confirmed"

exports = registry.export_for_benchmark(min_priority=Priority.P1)
print(f"Exports (P1+): {len(exports)}")
assert len(exports) >= 1

loop = BadcaseFlightLoop(registry=registry, reflection_memory=None, skill_manager=None)
pending = loop.get_pending_review_summary()
print(f"Pending summary: {pending}")
assert pending["total"] == 3
assert len(pending["pending_cases"]) == 2

os.remove(TEMP)
print("OK: BadcaseRegistry smoke test passed\n")

# ==================== NightlyEvalHarness ====================

HIST = "runs/test_eval_history"
import shutil
if os.path.exists(HIST):
    shutil.rmtree(HIST)
os.makedirs(HIST, exist_ok=True)

def mock_evaluate(benchmark_path, model_name):
    return {"passed": 80, "total": 100, "badcase_passed": 12, "badcase_total": 20, "duration": 45.0}

harness = NightlyEvalHarness(eval_history_dir=HIST, regression_threshold=-0.05, benchmark_paths=[])

# First run - no regression
report1 = harness.run("codefix-agent", "v1.0.0", mock_evaluate)
assert report1.pass_rate == 0.8
assert report1.regression_detected is False
print(f"Report1: {report1.summary()}")

import time as _time
_time.sleep(0.02)

# Second run - degradation, should detect regression
def mock_evaluate_v2(benchmark_path, model_name):
    return {"passed": 70, "total": 100, "badcase_passed": 8, "badcase_total": 20, "duration": 50.0}

report2 = harness.run("codefix-agent", "v1.1.0", mock_evaluate_v2)
assert report2.regression_detected is True, f"should detect regression, delta={report2.regression_delta}"
assert report2.regression_delta < 0
print(f"Report2 (REGRESSION): {report2.summary()}")

history = harness.get_history(days=7)
assert len(history) >= 2, f"expected >=2, got {len(history)}"

trend = harness.trend(days=7)
assert len(trend["pass_rates"]) >= 2
print(f"Trend: {trend['pass_rates']}")

shutil.rmtree(HIST)
print("OK: NightlyEvalHarness smoke test passed")
