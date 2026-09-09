"""Smoke test for retry policy + jitter."""
import sys
sys.path.insert(0, r'd:\VscodeProject\repobugfix_complete_project')

from src.core.retry_policy import (
    RetryPolicy,
    BackoffType,
    exponential_backoff_with_jitter,
    decorrelated_jitter,
)

# 1. 基础 delay 计算（不 sleep）
policy = RetryPolicy(max_retries=3, base_delay=1.0, max_delay=30.0)
delays = [policy.get_delay(i) for i in range(4)]
print(f"delays: {delays}")
assert all(0 <= d <= 30.0 for d in delays), "delay out of range"
assert delays[3] <= 30.0, "max_delay cap failed"

# 2. fixed backoff 不应该带 jitter
fixed = RetryPolicy(max_retries=3, base_delay=1.0, max_delay=30.0, jitter=False, backoff=BackoffType.FIXED)
d0 = fixed.get_delay(0)
d1 = fixed.get_delay(0)
assert d0 == d1 == 1.0, f"fixed backoff should be deterministic: {d0}, {d1}"
print(f"fixed delay: {d0}")

# 3. retry 触发计数（显式注册 RuntimeError 为可重试）
calls = {"n": 0}
def flaky():
    calls["n"] += 1
    if calls["n"] < 3:
        raise RuntimeError("fail")
    return "ok"

policy2 = RetryPolicy(
    max_retries=3, base_delay=0.01, jitter=False, backoff=BackoffType.LINEAR,
    retryable_exceptions=(RuntimeError,),  # RuntimeError 需显式注册
)
result = policy2.execute(flaky)
assert result == "ok"
assert calls["n"] == 3
print(f"retries: {calls['n']}")

# 4. 不重试的异常
calls["n"] = 0
policy3 = RetryPolicy(max_retries=3, non_retryable_exceptions=(ValueError,))
def value_error():
    calls["n"] += 1
    raise ValueError("bad input")
try:
    policy3.execute(value_error)
except ValueError:
    pass
assert calls["n"] == 1, "should not retry ValueError"
print(f"non-retryable exception attempts: {calls['n']}")

# 5. jitter 工具函数
j0 = exponential_backoff_with_jitter(2, base_delay=1.0, max_delay=30.0)
j1 = exponential_backoff_with_jitter(2, base_delay=1.0, max_delay=30.0)
assert 0 <= j0 <= 4.0, f"exponential jitter range failed: {j0}"
assert 0 <= j1 <= 4.0
# 大概率不同，但因为是随机允许极小概率相同
print(f"exponential jitter: {j0:.3f}, {j1:.3f}")

dj0 = decorrelated_jitter(1, base_delay=1.0, max_delay=30.0)
dj1 = decorrelated_jitter(1, base_delay=1.0, max_delay=30.0)
assert 1.0 <= dj0 <= 2.0, f"decorrelated jitter range failed: {dj0}"
assert 1.0 <= dj1 <= 2.0
print(f"decorrelated jitter: {dj0:.3f}, {dj1:.3f}")

print("OK: retry policy + jitter")
