#!/usr/bin/env python3
"""
ShellSandbox: resource-limited code execution helper.

This is not an OS security boundary for hostile code. Use a container or VM
with filesystem and network isolation for untrusted workloads.

Security model (inspired by Claude Code's 7-layer safety):
  Layer 1: Whitelist of allowed languages
  Layer 2: Deny-list of dangerous patterns (shell + Python builtins)
  Layer 3: Subprocess isolation (separate process, fresh env)
  Layer 4: Temp directory with cleanup
  Layer 5: Resource limits (timeout, stdout/stderr size, memory)
  Layer 6: Exit code verification

Usage:
    from shell_sandbox import ShellSandbox

    sandbox = ShellSandbox(timeout=10, max_output_chars=10000)
    result = sandbox.run(code="print('hello')", language="python")
"""

from __future__ import annotations

import os
import re
import sys
import time
import json
import shutil
import tempfile
import subprocess
import hashlib
import signal
import threading
from dataclasses import dataclass, field
from typing import List, Optional, Literal
from pathlib import Path


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _JobLimits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _ExtendedJobLimits(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _JobLimits),
                    ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                  ctypes.c_void_p, wintypes.DWORD]
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


    class _WindowsJob:
        def __init__(self, max_memory_mb: int):
            self.handle = _kernel32.CreateJobObjectW(None, None)
            if not self.handle:
                raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
            limits = _ExtendedJobLimits()
            limits.BasicLimitInformation.LimitFlags = 0x2000 | 0x8 | 0x200
            limits.BasicLimitInformation.ActiveProcessLimit = 32
            limits.JobMemoryLimit = max_memory_mb * 1024 * 1024
            if not _kernel32.SetInformationJobObject(
                self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)
            ):
                error = ctypes.get_last_error()
                self.close()
                raise OSError(error, "SetInformationJobObject failed")

        def assign(self, proc):
            if not _kernel32.AssignProcessToJobObject(self.handle, proc._handle):
                raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject failed")

        def terminate(self):
            _kernel32.TerminateJobObject(self.handle, 1)

        def close(self):
            if self.handle:
                _kernel32.CloseHandle(self.handle)
                self.handle = None

# ==================== Danger Patterns ====================

_SHELL_DANGEROUS_PATTERNS = [
    r"rm\s+-rf\s+/",           # rm -rf /
    r":\(\)\{",                # Fork bomb
    r"\$\(.*rm",               # Command substitution with rm
    r">\s*/dev/sda",           # Direct disk write
    r"mkfs\.",                 # Format filesystem
    r"dd\s+if=.*of=/dev/",     # Raw disk write
    r"\|\s*sh",                # Pipe to shell
    r"wget.*\|.*sh",           # Download & execute
    r"curl.*\|.*sh",           # Curl & execute
    r"nc\s+-e\s+",             # Netcat reverse shell
    r"/etc/shadow",            # Read shadow
    r"chmod\s+777\s+/",        # Writable root
    r":(){ :|:& };:",          # Fork bomb bash
    r"nohup\s+.*\s+&\s*$",    # Background daemon (suspicious)
]

_PYTHON_DANGEROUS_BUILTINS = [
    r"\bexec\s*\(",            # Arbitrary code execution
    r"\beval\s*\(",            # Arbitrary code execution
    r"__import__\s*\(",        # Dynamic import
    r"open\s*\([^)]*[\"']/etc",  # Read /etc files
    r"open\s*\([^)]*[\"'][wr]",  # File write
    r"os\.system\s*\(",        # Shell command
    r"os\.popen\s*\(",         # Shell command
    r"subprocess\.Popen",      # Subprocess
    r"subprocess\.run.*shell\s*=\s*True",  # Shell=True
    r"pty\.spawn",             # Pseudo-terminal
    r"multiprocessing\.Process",  # Process spawn
    r"threading\.Thread",      # Thread spawn (allowed if short timeout)
    r"sys\.exit\s*\(",        # sys.exit
    r"os\._exit\s*\(",         # os._exit
    r"getattr\s*\(.*__",       # Get private attribute
    r"setattr\s*\(.*__",       # Set private attribute
    r"import\s+os\s*$",        # import os (only block if combined with system)
    r"import\s+subprocess",    # import subprocess
    r"import\s+pty",           # import pty
    r"__builtins__",           # Access builtins
    r"globals\s*\(\)",          # Access globals
    r"locals\s*\(\)",          # Access locals
]

_LANG_COMMANDS: dict[str, list[str]] = {
    "python":  [sys.executable, "-u", "{filepath}"],
    "python3": [sys.executable, "-u", "{filepath}"],
    "node":    ["node", "{filepath}"],
    "nodejs":  ["node", "{filepath}"],
    "c":       ["gcc", "-x", "c", "-o", "{binary}", "{filepath}", "2>&1"],
    "cpp":     ["g++", "-x", "c++", "-o", "{binary}", "{filepath}", "2>&1"],
    "go":      ["go", "run", "{filepath}"],
    "rust":    ["rustc", "{filepath}", "-o", "{binary}"],
    "java":    ["java", "{filepath}"],
    "javascript": ["node", "{filepath}"],
}

_LANG_EXTENSIONS: dict[str, str] = {
    "python":  "py",
    "python3": "py",
    "node":    "js",
    "nodejs":  "js",
    "c":       "c",
    "cpp":     "cpp",
    "go":      "go",
    "rust":    "rs",
    "java":    "java",
    "javascript": "js",
}

_COMPILE_LANGS = {"c", "cpp", "rust", "java"}


# ==================== Result Dataclass ====================

@dataclass
class SandboxResult:
    success: bool
    stdout: str
    stderr: str
    exit_code: int
    duration_ms: float
    language: str
    error: Optional[str] = None
    compile_error: bool = False


# ==================== Sandbox Class ====================

class ShellSandbox:
    """
    Resource-limited code execution using subprocess + temp directory.

    Security layers:
      1. Language whitelist
      2. Danger pattern detection (shell + Python builtins)
      3. Subprocess isolation (separate PID, fresh env)
      4. Temp directory with automatic cleanup
      5. Resource limits (timeout, output size, memory)
      6. Exit code verification

    Usage:
        sandbox = ShellSandbox(timeout=10, max_output_chars=10000)
        result = sandbox.run(code="print('hello')", language="python")
    """

    def __init__(
        self,
        timeout: float = 10.0,
        max_output_chars: int = 10000,
        max_memory_mb: int = 512,
        allowed_languages: Optional[List[str]] = None,
        work_dir: Optional[str] = None,
    ):
        self.timeout = timeout
        self.max_output_chars = max_output_chars
        self.max_memory_mb = max_memory_mb
        if timeout <= 0 or max_output_chars < 0 or max_memory_mb <= 0:
            raise ValueError("timeout and max_memory_mb must be positive; max_output_chars cannot be negative")

        self.allowed_languages = allowed_languages or [
            "python", "python3", "node", "c", "cpp", "javascript"
        ]
        self.work_dir = work_dir or tempfile.mkdtemp(prefix="sandbox_")

        # Compile compiled languages' results
        self._binary_cache: dict[str, str] = {}

        self._shell_re = [re.compile(p, re.IGNORECASE) for p in _SHELL_DANGEROUS_PATTERNS]
        self._py_re = [re.compile(p, re.IGNORECASE) for p in _PYTHON_DANGEROUS_BUILTINS]

    # ---- Public API ----

    def run(self, code: str, language: str, test_cases: Optional[List[dict]] = None) -> SandboxResult:
        """
        Execute `code` in the sandbox.

        Args:
            code: Source code to execute.
            language: One of supported languages (python, node, c, ...).
            test_cases: Optional list of test cases to run.

        Returns:
            SandboxResult with success, stdout, stderr, exit_code, duration_ms, error.
        """
        t0 = time.perf_counter()

        # Layer 1: Language whitelist
        lang = language.lower()
        if lang not in self.allowed_languages:
            return SandboxResult(
                success=False,
                stdout="",
                stderr=f"Language '{lang}' is not allowed. Allowed: {self.allowed_languages}",
                exit_code=-1,
                duration_ms=(time.perf_counter() - t0) * 1000,
                language=lang,
                error="LanguageNotAllowed",
            )

        # Layer 2: Danger pattern check
        blocked_reason = self._check_danger(code)
        if blocked_reason:
            return SandboxResult(
                success=False,
                stdout="",
                stderr=f"Dangerous pattern detected: {blocked_reason}",
                exit_code=-1,
                duration_ms=(time.perf_counter() - t0) * 1000,
                language=lang,
                error="DangerousPattern",
            )

        # Layer 3-6: Execute in subprocess
        if lang in _COMPILE_LANGS:
            return self._run_compiled(code, lang, t0)
        else:
            return self._run_interpreted(code, lang, t0)

    def cleanup(self):
        """Remove the sandbox working directory."""
        try:
            shutil.rmtree(self.work_dir, ignore_errors=True)
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.cleanup()

    # ---- Internal Execution ----

    def _run_interpreted(self, code: str, lang: str, t0: float) -> SandboxResult:
        ext = _LANG_EXTENSIONS.get(lang, "txt")
        filepath = os.path.join(self.work_dir, f"main.{ext}")

        try:
            with open(filepath, "w", encoding="utf-8", errors="replace") as f:
                f.write(code)
        except Exception as e:
            return SandboxResult(
                success=False,
                stdout="",
                stderr=f"Failed to write code: {e}",
                exit_code=-1,
                duration_ms=(time.perf_counter() - t0) * 1000,
                language=lang,
                error="WriteError",
            )

        cmd = [c.replace("{filepath}", filepath)
                for c in _LANG_COMMANDS.get(lang, [])]

        return self._execute(cmd, lang, t0, filepath=filepath)

    def _run_compiled(self, code: str, lang: str, t0: float) -> SandboxResult:
        ext = _LANG_EXTENSIONS.get(lang, "txt")
        source_path = os.path.join(self.work_dir, f"main.{ext}")
        binary_path = os.path.join(self.work_dir, f"main_{lang}_binary")

        try:
            with open(source_path, "w", encoding="utf-8", errors="replace") as f:
                f.write(code)
        except Exception as e:
            return SandboxResult(
                success=False, stdout="", stderr=f"Failed to write code: {e}",
                exit_code=-1, duration_ms=(time.perf_counter() - t0) * 1000,
                language=lang, error="WriteError",
            )

        # Compile step
        compile_cmd = [
            c.replace("{filepath}", source_path)
              .replace("{binary}", binary_path)
            for c in _LANG_COMMANDS.get(lang, [])
        ]

        compile_result = self._execute(compile_cmd, lang, t0, filepath=source_path)

        if compile_result.exit_code != 0:
            compile_result.compile_error = True
            return compile_result

        # Run step
        if lang in ("c", "cpp", "rust"):
            run_cmd = [binary_path]
        elif lang == "java":
            # java needs the class name, extract from code
            class_name = self._extract_java_class_name(code)
            run_cmd = ["java", "-cp", self.work_dir, class_name]
        else:
            run_cmd = [binary_path]

        return self._execute(run_cmd, lang, t0, filepath=binary_path)

    def _execute(
        self,
        cmd: List[str],
        lang: str,
        t0: float,
        filepath: Optional[str] = None,
    ) -> SandboxResult:
        """Execute command in subprocess with resource limits."""
        proc = None
        job = None
        streams = {"stdout": bytearray(), "stderr": bytearray()}
        output_lock = threading.Lock()
        output_limit = threading.Event()
        output_bytes = 0
        limit_bytes = self.max_output_chars

        def drain(pipe, name):
            nonlocal output_bytes
            try:
                while True:
                    chunk = os.read(pipe.fileno(), 4096)
                    if not chunk:
                        break
                    with output_lock:
                        remaining = max(0, limit_bytes - output_bytes)
                        streams[name].extend(chunk[:remaining])
                        output_bytes += len(chunk)
                        if output_bytes > limit_bytes:
                            output_limit.set()
            except OSError:
                pass

        def stop_tree():
            if job is not None:
                job.terminate()
            elif proc is not None and os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        def unix_limits():
            import resource
            memory_bytes = self.max_memory_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
            resource.setrlimit(resource.RLIMIT_FSIZE, (8 * 1024 * 1024, 8 * 1024 * 1024))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

        try:
            if os.name == "nt":
                job = _WindowsJob(self.max_memory_mb)
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self.work_dir,
                env=self._make_clean_env(),
                start_new_session=os.name != "nt",
                preexec_fn=unix_limits if os.name != "nt" else None,
            )
            if job is not None:
                job.assign(proc)
            readers = [threading.Thread(target=drain, args=(pipe, name), daemon=True)
                       for name, pipe in (("stdout", proc.stdout), ("stderr", proc.stderr))]
            for reader in readers:
                reader.start()

            error = None
            while proc.poll() is None:
                if output_limit.is_set():
                    error = "OutputLimitExceeded"
                    break
                if time.perf_counter() - t0 >= self.timeout:
                    error = "Timeout"
                    break
                time.sleep(0.02)
            stop_tree()
            proc.wait(timeout=2)
            for reader in readers:
                reader.join(timeout=1)
            if output_limit.is_set() and error is None:
                error = "OutputLimitExceeded"
            stdout = streams["stdout"].decode("utf-8", errors="replace")[:self.max_output_chars]
            stderr = streams["stderr"].decode("utf-8", errors="replace")[:self.max_output_chars]
            if error:
                stderr = (stderr + f"\n[{error}] Resource limit exceeded").strip()
            exit_code = proc.returncode if proc.returncode is not None else -1
        except FileNotFoundError as e:
            return SandboxResult(
                success=False,
                stdout="",
                stderr=f"Runtime not found: {e}. Is the language runtime installed?",
                exit_code=-1,
                duration_ms=(time.perf_counter() - t0) * 1000,
                language=lang,
                error="RuntimeNotFound",
            )
        except Exception as e:
            return SandboxResult(
                success=False,
                stdout="",
                stderr=str(e),
                exit_code=-1,
                duration_ms=(time.perf_counter() - t0) * 1000,
                language=lang,
                error="ExecutionError",
            )
        finally:
            if proc is not None:
                stop_tree()
                if proc.poll() is None:
                    proc.kill()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
            if job is not None:
                job.close()

        duration_ms = (time.perf_counter() - t0) * 1000
        success = exit_code == 0 and error is None

        return SandboxResult(
            success=success,
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
            duration_ms=duration_ms,
            language=lang,
            error=error,
        )

    # ---- Security Checks ----

    def _check_danger(self, code: str) -> Optional[str]:
        """Check code for dangerous patterns. Returns reason if blocked, None if safe."""
        # Shell patterns
        for pattern_re in self._shell_re:
            if pattern_re.search(code):
                return f"Shell dangerous pattern matched: {pattern_re.pattern}"

        # Python builtins
        for pattern_re in self._py_re:
            if pattern_re.search(code):
                return f"Python dangerous builtin: {pattern_re.pattern}"

        return None

    # ---- Environment ----

    def _make_clean_env(self) -> dict:
        """Create a clean environment for the subprocess."""
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": self.work_dir,
            "TMP": self.work_dir,
            "TEMP": self.work_dir,
            "LANG": "en_US.UTF-8",
            "LC_ALL": "en_US.UTF-8",
            # Strip dangerous variables
            "PYTHONPATH": "",
            "LD_PRELOAD": "",
            "LD_LIBRARY_PATH": "",
            "DYLD_INSERT_LIBRARIES": "",
            "DYLD_LIBRARY_PATH": "",
        }
        if os.name == "nt":
            env["SystemRoot"] = os.environ.get("SystemRoot", r"C:\Windows")
            env["WINDIR"] = os.environ.get("WINDIR", env["SystemRoot"])
        return env

    # ---- Helpers ----

    @staticmethod
    def _extract_java_class_name(code: str) -> str:
        match = re.search(r"public\s+class\s+(\w+)", code)
        return match.group(1) if match else "Main"

    def get_stats(self) -> dict:
        """Return sandbox statistics."""
        work_dir_size = 0
        try:
            for dirpath, _, filenames in os.walk(self.work_dir):
                for f in filenames:
                    fp = os.path.join(dirpath, f)
                    work_dir_size += os.path.getsize(fp)
        except Exception:
            pass
        return {
            "work_dir": self.work_dir,
            "work_dir_size_bytes": work_dir_size,
            "timeout": self.timeout,
            "max_output_chars": self.max_output_chars,
            "allowed_languages": self.allowed_languages,
        }


# ==================== Test Runner (with test case injection) ====================

class TestRunner:
    """
    Run code with injected test cases.

    Injects a test harness into the user's code and executes in the sandbox.
    Supports Python and JavaScript test cases.
    """

    def __init__(self, sandbox: Optional[ShellSandbox] = None, **sandbox_kwargs):
        self.sandbox = sandbox or ShellSandbox(**sandbox_kwargs)

    def run_tests(
        self,
        code: str,
        language: str,
        test_cases: List[dict],
    ) -> tuple[bool, str]:
        """
        Execute code with test cases.

        Args:
            code: User's source code.
            language: Programming language.
            test_cases: List of dicts with function, input, output keys.

        Returns:
            (passed, message)
        """
        lang = language.lower()

        if lang == "python":
            return self._run_python_tests(code, test_cases)
        elif lang in ("node", "nodejs", "javascript"):
            return self._run_js_tests(code, test_cases)
        else:
            # For compiled languages, embed tests in the source
            return self._run_embedded_tests(code, lang, test_cases)

    def _wrap_python_tests(self, code: str, test_cases: List[dict]) -> str:
        """Wrap user code with test assertions."""
        test_lines = ["\n# --- Auto-injected test harness ---"]
        for i, tc in enumerate(test_cases):
            fname = tc.get("function", "test")
            args = tc.get("input", [])
            expected = tc.get("output")
            args_repr = ", ".join(repr(a) for a in args)
            test_lines.append(
                f"    actual = {fname}({args_repr})\n"
                f"    assert actual == {expected!r}, "
                f"'Test {i+1} FAILED: {fname}({args_repr}) = {{actual}}, expected {expected!r}'"
            )
        test_lines.append("    print('ALL_TESTS_PASSED')")
        return code + "\n" + "\n".join(test_lines)

    def _run_python_tests(self, code: str, test_cases: List[dict]) -> tuple[bool, str]:
        wrapped = self._wrap_python_tests(code, test_cases)
        result = self.sandbox.run(wrapped, "python")
        return self._interpret_result(result)

    def _wrap_js_tests(self, code: str, test_cases: List[dict]) -> str:
        """Wrap user code with Node.js test assertions."""
        test_lines = ["\n// --- Auto-injected test harness ---"]
        for i, tc in enumerate(test_cases):
            fname = tc.get("function", "test")
            args = tc.get("input", [])
            expected = tc.get("output")
            args_str = ", ".join(json.dumps(a) for a in args)
            test_lines.append(
                f"    const actual = {fname}({args_str});\n"
                f"    if (actual !== {json.dumps(expected)}) {{\n"
                f"        console.error('Test {i+1} FAILED: {fname}({args_str}) = ' + JSON.stringify(actual) + ', expected {json.dumps(expected)}');\n"
                f"        process.exit(1);\n"
                f"    }}"
            )
        test_lines.append("console.log('ALL_TESTS_PASSED');")
        return code + "\n" + "\n".join(test_lines)

    def _run_js_tests(self, code: str, test_cases: List[dict]) -> tuple[bool, str]:
        wrapped = self._wrap_js_tests(code, test_cases)
        result = self.sandbox.run(wrapped, "node")
        return self._interpret_result(result)

    def _run_embedded_tests(self, code: str, language: str, test_cases: List[dict]) -> tuple[bool, str]:
        """For compiled languages, run as-is (user should embed tests)."""
        result = self.sandbox.run(code, language)
        return self._interpret_result(result)

    def _interpret_result(self, result: SandboxResult) -> tuple[bool, str]:
        """Interpret SandboxResult into (passed, message)."""
        if result.error == "DangerousPattern":
            return False, f"Security blocked: {result.stderr}"
        if result.error == "RuntimeNotFound":
            return False, f"Runtime not installed: {result.stderr}"
        if result.error:
            return False, f"Execution error: {result.stderr}"

        if result.exit_code != 0:
            return False, f"Runtime error (exit {result.exit_code}):\n{result.stderr}"

        if "ALL_TESTS_PASSED" in result.stdout:
            return True, ""

        if result.stderr:
            return False, result.stderr

        return True, ""

    def cleanup(self):
        self.sandbox.cleanup()


# ==================== Global default sandbox ====================

_default_sandbox: Optional[ShellSandbox] = None


def get_sandbox(
    timeout: float = 10.0,
    max_output_chars: int = 10000,
    allowed_languages: Optional[List[str]] = None,
) -> ShellSandbox:
    """Get or create the default sandbox instance."""
    global _default_sandbox
    if _default_sandbox is None:
        _default_sandbox = ShellSandbox(
            timeout=timeout,
            max_output_chars=max_output_chars,
            allowed_languages=allowed_languages,
        )
    return _default_sandbox


def reset_sandbox():
    """Reset the default sandbox (cleanup + recreate)."""
    global _default_sandbox
    if _default_sandbox:
        _default_sandbox.cleanup()
        _default_sandbox = None
