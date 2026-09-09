"""Smoke test for RedisQueryCache."""
import sys
sys.path.insert(0, r'd:\VscodeProject\repobugfix_complete_project')

from src.core.cache import RedisQueryCache, make_stable_key

# 没有 Redis 时构造也成功（lazy client）
qcache = RedisQueryCache("redis://localhost:6379/0")

key = qcache.key("def add(a,b): return a-b", intent="bug_fix", model="qwen2.5-coder-1.5b")
assert key.startswith("codefix:qcache:"), f"key prefix failed: {key}"

# 不连 Redis 也能测 key 稳定性
key2 = qcache.key("def add(a,b): return a-b", intent="bug_fix", model="qwen2.5-coder-1.5b")
assert key == key2, "stable key failed"

print("OK: RedisQueryCache key stable")
print("key:", key)
