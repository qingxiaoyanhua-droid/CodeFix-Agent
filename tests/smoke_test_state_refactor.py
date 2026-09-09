"""Quick smoke test for ContextCompressor + integration sanity."""

import sys
import os

# Ensure project root is importable
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "d:", "VscodeProject", "repobugfix_complete_project"))
# Alternative: add explicit path
PROJ = r"d:\VscodeProject\repobugfix_complete_project"
if PROJ not in sys.path:
    sys.path.insert(0, PROJ)

from src.core.memory.context_compressor import ContextCompressor, trajectory_tokens


def make_traj(n=20, with_errors=False):
    traj = []
    for i in range(n):
        step = {
            "agent": "solver" if i % 2 == 0 else "reviewer",
            "action": "solve" if i % 2 == 0 else "review",
            "round": i // 2,
            "timestamp": 1000.0 + i,
            "result": f"some result text " * 5,
        }
        if with_errors and i == n - 1:
            step["outcome"] = "failed"
            step["compile_error"] = "SyntaxError: invalid syntax"
        traj.append(step)
    return traj


def test_snip():
    c = ContextCompressor(snip_threshold=5, keep_tail=20, collapse_after=3, token_budget=32000)
    traj = make_traj(20)
    out = c.snip_compact(traj, threshold=5)
    assert len(out) < len(traj), f"snip should reduce length: {len(out)} vs {len(traj)}"
    print(f"  snip_compact: {len(traj)} -> {len(out)}")


def test_micro():
    c = ContextCompressor(snip_threshold=5, keep_tail=20, collapse_after=3, token_budget=32000)
    traj = make_traj(50)
    out = c.micro_compact(traj, keep_tail=10)
    # After micro_compact, middle items should be stripped down to {agent, action, compressed:True}
    middle_compressed = [s for s in out if s.get("compressed") is True]
    assert len(middle_compressed) > 0, "should have compressed middle items"
    # And the full middle items (with result field) should NOT be present
    middle_full = [s for s in out if s.get("result") and s.get("compressed") is not True]
    # Only head[0] and tail keep their result; middle should be gone
    assert all(s.get("result") is None or s.get("compressed") is True for s in out[1:-10]), \
        "middle entries should be stripped"
    print(f"  micro_compact: {len(traj)} -> {len(out)} (middle compressed count={len(middle_compressed)})")


def test_collapse():
    c = ContextCompressor(snip_threshold=5, keep_tail=20, collapse_after=3, token_budget=32000)
    traj = []
    # 5 consecutive "failed" outcomes from reviewer
    for i in range(5):
        traj.append({"agent": "reviewer", "action": "review", "outcome": "failed", "round": i})
    out = c.context_collapse(traj, collapse_after=3)
    assert any(s.get("type") == "collapsed" for s in out), "should collapse repeated outcome"
    print(f"  context_collapse: {len(traj)} -> {len(out)} (collapsed found)")


def test_auto():
    c = ContextCompressor(snip_threshold=5, keep_tail=20, collapse_after=3, token_budget=10)  # very low
    traj = make_traj(30)
    out = c.auto_compact(traj, llm_summarize_fn=None, token_budget=10)
    assert len(out) < len(traj), "auto should compact when over budget"
    print(f"  auto_compact: {len(traj)} -> {len(out)}")


def test_reactive():
    c = ContextCompressor(snip_threshold=5, keep_tail=20, collapse_after=3, token_budget=32000)
    traj = make_traj(20, with_errors=True)
    out = c.reactive_compact(traj, error_key="compile_error")
    # Should keep error step
    has_error = any(s.get("compile_error") for s in out)
    assert has_error, "reactive should keep compile_error step"
    print(f"  reactive_compact: {len(traj)} -> {len(out)} (error preserved)")


def test_compress_full():
    c = ContextCompressor(snip_threshold=5, keep_tail=20, collapse_after=3, token_budget=32000)
    traj = make_traj(30, with_errors=True)
    out = c.compress(traj, llm_summarize_fn=None, token_budget=32000)
    before_tokens = trajectory_tokens(traj)
    after_tokens = trajectory_tokens(out)
    print(f"  compress: {len(traj)} -> {len(out)} steps, tokens {before_tokens} -> {after_tokens}")
    assert len(out) <= len(traj)


def test_cot_step_aware():
    """L0: CoT 4 步结构感知压缩"""
    c = ContextCompressor()
    # 构造 3 个 round 的 CoT，每个 round 4 步 (L1/L2/L3/L4)
    traj = []
    for r in range(3):
        for stage in ["L1", "L2", "L3", "L4"]:
            step = {
                "agent": "solver",
                "action": f"cot_{stage}",
                "round": r,
                "stage_pool": stage,
                "outcome": "ok",
                "result": f"step {stage} result content " * 10,
            }
            # 第 2 轮第 2 步失败
            if r == 2 and stage == "L2":
                step["outcome"] = "failed"
                step["compile_error"] = "TypeError"
            traj.append(step)

    out = c.cot_step_aware_compact(traj)
    # 成功的 round 0, 1 应该被压缩成 marker
    has_cot_marker = any(s.get("cot_compressed") for s in out)
    # 失败的 round 2 应该保留失败步骤
    has_failed = any(s.get("outcome") == "failed" for s in out)

    assert has_cot_marker, "应该有 CoT 压缩 marker"
    assert has_failed, "应该保留失败 round 的步骤"
    assert len(out) < len(traj), "应该压缩"
    print(f"  cot_step_aware: {len(traj)} -> {len(out)} (CotMarker={has_cot_marker}, FailedKept={has_failed})")


def test_token_estimator():
    from src.core.memory.context_compressor import estimate_tokens
    en = estimate_tokens("hello world")
    zh = estimate_tokens("你好世界中文测试")
    print(f"  estimate_tokens(en='hello world')={en}, zh='你好世界中文测试'={zh}")
    assert en > 0 and zh > 0


if __name__ == "__main__":
    print("[smoke_test_state_refactor] testing ContextCompressor...")
    test_cot_step_aware()
    test_snip()
    test_micro()
    test_collapse()
    test_auto()
    test_reactive()
    test_compress_full()
    test_token_estimator()
    print("ALL OK")