import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.sandbox.shell_sandbox import ShellSandbox


class ShellSandboxLimitsTest(unittest.TestCase):
    def setUp(self):
        self.sandbox = ShellSandbox(timeout=2, max_output_chars=4096, max_memory_mb=128)

    def tearDown(self):
        self.sandbox.cleanup()

    def execute(self, code):
        return self.sandbox._execute(
            [sys.executable, "-u", "-c", code], "python", time.perf_counter()
        )

    def test_normal_execution(self):
        result = self.sandbox.run("print('ok')", "python")
        self.assertTrue(result.success, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")

    def test_stdout_and_stderr_flood_stops_promptly(self):
        for stream in ("stdout", "stderr"):
            with self.subTest(stream=stream):
                result = self.execute(
                    f"import sys\ns = sys.{stream}\n"
                    "while True: s.write('x' * 8192); s.flush()"
                )
                self.assertEqual(result.error, "OutputLimitExceeded", result.stderr)
                self.assertLess(result.duration_ms, 2000)
                self.assertLessEqual(len(result.stdout) + len(result.stderr), 4200)

    def test_timeout_kills_child_process(self):
        marker = os.path.join(self.sandbox.work_dir, "late-child.txt")
        child = f"import time, pathlib; time.sleep(0.6); pathlib.Path({marker!r}).write_text('alive')"
        parent = ("import subprocess, sys, time\n"
                  f"subprocess.Popen([sys.executable, '-c', {child!r}])\n"
                  "time.sleep(5)")
        self.sandbox.timeout = 0.3
        result = self.execute(parent)
        self.assertEqual(result.error, "Timeout", result.stderr)
        time.sleep(0.7)
        self.assertFalse(os.path.exists(marker), "child survived sandbox timeout")

    def test_child_is_stopped_after_parent_exits(self):
        marker = os.path.join(self.sandbox.work_dir, "orphan-child.txt")
        child = f"import time, pathlib; time.sleep(0.6); pathlib.Path({marker!r}).write_text('alive')"
        parent = ("import subprocess, sys\n"
                  f"subprocess.Popen([sys.executable, '-c', {child!r}])\n"
                  "print('done')")
        result = self.execute(parent)
        self.assertTrue(result.success, result.stderr)
        time.sleep(0.7)
        self.assertFalse(os.path.exists(marker), "child survived sandbox completion")

    def test_memory_limit_rejects_large_allocation(self):
        result = self.execute("data = bytearray(256 * 1024 * 1024); print(len(data))")
        self.assertFalse(result.success)
        self.assertNotIn("268435456", result.stdout)


if __name__ == "__main__":
    unittest.main()
