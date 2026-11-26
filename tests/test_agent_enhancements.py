import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from src.core.agent_process_metrics import AgentProcessMetrics
from src.eval.badcase_registry import (
    BadcaseFlightLoop,
    BadcaseRegistry,
    build_attempt_history,
)
from src.mcp.server import call_tool, get_tool_schemas
from src.mcp.tools.filesystem import build_progressive_context, glob_files, search_code


class AgentEnhancementTests(unittest.TestCase):
    def test_attempt_history_and_confirmed_benchmark_flow(self):
        execution = SimpleNamespace(
            success=False,
            error_type="test_failure",
            error_message="expected 3, got -1",
            failed_test="test_add",
            passed_tests=1,
            total_tests=2,
        )
        step = SimpleNamespace(step_id=1, step_name="analyze", content="operator is wrong")
        record = SimpleNamespace(
            iteration=1,
            cot_steps=[step],
            fixed_code="def add(a, b): return a - b",
            execution_result=execution,
            large_model_feedback=None,
            used_large_model=False,
            time_ms=12.5,
        )
        history = build_attempt_history(SimpleNamespace(iterations=[record]))
        parsed = json.loads(history)
        self.assertEqual(parsed["iteration"], 1)
        self.assertEqual(parsed["execution"]["failed_test"], "test_add")

        with tempfile.TemporaryDirectory() as tmp:
            registry_path = Path(tmp) / "registry.json"
            benchmark_path = Path(tmp) / "benchmark.json"
            triggers = []
            registry = BadcaseRegistry(str(registry_path), auto_triage=True)
            loop = BadcaseFlightLoop(
                registry,
                benchmark_path=str(benchmark_path),
                regression_trigger_fn=triggers.append,
            )
            badcase = loop.on_failure(
                buggy_code="def add(a, b): return a - b",
                bug_description="add returns the wrong result",
                model_output="def add(a, b): return a - b",
                error_type="wrong_answer",
                attempt_history=history,
            )
            confirmed = loop.on_review_confirmed(badcase.id, "wrong arithmetic operator")
            self.assertTrue(confirmed.added_to_benchmark)
            self.assertEqual(len(json.loads(benchmark_path.read_text(encoding="utf-8"))), 1)
            self.assertEqual(triggers, [str(benchmark_path)])

            registry.mark_fixed_by_code("def add(a, b): return a - b")
            loop.on_failure(
                buggy_code="def add(a, b): return a - b",
                bug_description="add regressed after prompt change",
                model_output="def add(a, b): return a - b",
                error_type="wrong_answer",
                failure_category="generation_error",
            )
            stats = registry.stats()
            self.assertEqual(stats["recurred_fixed_cases"], 1)
            self.assertEqual(stats["fixed_badcase_recurrence_rate"], 1.0)

    def test_repo_search_and_progressive_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "math_utils.py").write_text(
                "def add(a, b):\n    return a - b\n\ndef caller():\n    return add(1, 2)\n",
                encoding="utf-8",
            )
            files = glob_files(str(root), "**/*.py")
            self.assertEqual(files["total_files"], 1)
            matches = search_code(str(root), "add", include_globs=["*.py", "**/*.py"], regex=False)
            self.assertGreaterEqual(matches["total_matches"], 2)
            context = build_progressive_context(str(root), "add", level=2, include_globs=["**/*.py"])
            self.assertTrue(context["success"])
            self.assertIn("return a - b", context["excerpts"][0]["content"])

            schemas = {item["name"] for item in get_tool_schemas()}
            self.assertTrue({"glob_files", "search_code", "build_progressive_context"} <= schemas)
            self.assertTrue(call_tool("search_code", {"root_path": str(root), "pattern": "add"})["success"])

    def test_process_metrics(self):
        metrics = AgentProcessMetrics()
        metrics.record_tool_call("search_code", True, latency_ms=10, arguments={"pattern": "add"})
        metrics.record_tool_call("search_code", True, latency_ms=20, arguments={"pattern": "add"})
        metrics.record_tool_call("missing", False, invalid=True, error="not registered")
        metrics.record_task(True, rounds=2, large_model_calls=1, context_tokens=800, cost_usd=0.02)
        metrics.record_task(False, rounds=3, checkpoint_recovered=True, badcase_regression_passed=False)

        summary = metrics.summary()
        self.assertAlmostEqual(summary["tool_calls"]["repeat_rate"], 1 / 3)
        self.assertAlmostEqual(summary["tool_calls"]["invalid_rate"], 1 / 3)
        self.assertEqual(summary["tasks"]["avg_rounds"], 2.5)
        self.assertEqual(summary["tasks"]["large_model_escalation_rate"], 0.5)


if __name__ == "__main__":
    unittest.main()
