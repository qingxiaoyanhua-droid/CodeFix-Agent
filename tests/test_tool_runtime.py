import asyncio
import json
import sys
from pathlib import Path

import pytest

from src.tools.runtime import ToolRuntime, ToolSpec
from src.core.tool_selector import ToolSelector
from src.core.security.tool_guard import ToolGuard, ToolCapability


def spec(fn, **kwargs):
    return ToolSpec("probe", "Test tool", {"type": "object",
        "properties": {"n": {"type": "integer"}}, "required": ["n"],
        "additionalProperties": False}, fn, **kwargs)


def test_validation_duplicate_and_business_failure():
    calls = []
    runtime = ToolRuntime()
    runtime.register(spec(lambda n: calls.append(n) or {"success": False, "error": "bad"}))
    with pytest.raises(ValueError):
        runtime.register(spec(lambda n: n))
    for args in ({}, {"n": True}, {"n": "1"}, {"n": 1, "extra": 2}, None):
        assert runtime.execute("probe", args).error_code == "InvalidArguments"
    assert not calls
    result = runtime.execute("probe", {"n": 1})
    assert result.error_code == "ToolFailed" and not result.should_retry
    assert calls == [1]


def test_approval_blocks_then_trusted_callback_allows():
    guard = ToolGuard()
    guard.register_tool("probe", ToolCapability("probe", requires_approval=True))
    calls = []
    runtime = ToolRuntime(guard)
    runtime.register(spec(lambda n: calls.append(n), requires_approval=True))
    assert runtime.execute("probe", {"n": 1}).error_code == "ApprovalRequired"
    assert calls == []
    guard.approval_fn = lambda decision, context: context == "trusted"
    assert runtime.execute("probe", {"n": 1}, context="trusted").success
    assert calls == [1]


def test_guard_failure_is_closed():
    guard = ToolGuard()
    guard.get_capability = lambda name: (_ for _ in ()).throw(RuntimeError("broken"))
    runtime = ToolRuntime(guard)
    runtime.register(spec(lambda n: pytest.fail("must not execute")))
    assert not runtime.execute("probe", {"n": 1}).success


def test_retry_requires_idempotency_and_transient_failure():
    def unavailable(n):
        raise ConnectionError("temporary")
    runtime = ToolRuntime()
    runtime.register(spec(unavailable))
    assert not runtime.execute("probe", {"n": 1}).should_retry
    runtime.register(spec(unavailable, idempotent=True), replace=True)
    assert runtime.execute("probe", {"n": 1}).should_retry


def test_selector_preserves_metadata_and_failure():
    selector = ToolSelector()
    definition = selector.registry.get("rag_retrieve")
    intents = definition.applicable_intents[:]
    selector.register_tool("rag_retrieve", lambda query: {"success": False, "error": "offline"})
    assert selector.registry.get("rag_retrieve").applicable_intents == intents
    result = selector.execute("rag_retrieve", {"query": "test"})
    assert not result.success and result.error_code == "ToolFailed"
    assert not result.should_retry
    assert selector.execute("rag_retrieve", {}).error_code == "InvalidArguments"


def test_output_limit_and_workspace_escape(tmp_path):
    runtime = ToolRuntime()
    runtime.register(spec(lambda n: "x" * n, max_output_bytes=10))
    assert runtime.execute("probe", {"n": 20}).error_code == "OutputLimitExceeded"
    runtime.register(ToolSpec("read", "read", {"type": "object"},
        lambda path="../outside": pytest.fail("must not execute"), path_arguments=("path",)))
    assert runtime.execute("read", {}, workspace_root=str(tmp_path)).error_code == "PermissionDenied"


def test_ast_registry_dispatch():
    from src.tools.ast_tool import ToolRegistry, BaseTool, ToolSchema
    class Probe(BaseTool):
        def get_schema(self):
            return ToolSchema("probe", "probe", {"type": "object"}, {})
        def execute(self, **kwargs):
            return {"success": False, "error": "failed"}
    registry = ToolRegistry()
    registry.register(Probe())
    assert registry.execute("probe", {}).error_code == "ToolFailed"


def test_real_ast_dispatch(tmp_path):
    from src.tools.ast_tool import ToolRegistry
    registry = ToolRegistry()
    result = registry.execute("callgraph_trace", {"func_name": "missing", "repo_path": str(tmp_path)})
    assert result.success, result.error
    assert "suggestion" in result.result


def test_real_mcp_stdio(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    (tmp_path / "hello.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "sample.py").write_text(
        "def target():\n    return 1\ndef caller():\n    return target()\n", encoding="utf-8")

    async def scenario():
        params = StdioServerParameters(command=sys.executable,
            args=["-m", "src.mcp.cli", "--stdio", "--workspace-root", str(tmp_path)],
            cwd=str(Path(__file__).resolve().parents[1]))
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                tools = await session.list_tools()
                names = {tool.name for tool in tools.tools}
                assert {"read_file", "get_diff", "mcp_analyze_impact"} <= names
                result = await session.call_tool("read_file", {"path": "hello.txt"})
                assert not result.isError
                assert json.loads(result.content[0].text)["content"] == "hello"
                impact = await session.call_tool("mcp_analyze_impact", {
                    "repo_path": str(tmp_path), "function_name": "target"})
                assert not impact.isError, impact.content
                assert json.loads(impact.content[0].text)["has_impact"]
                for name, args in [("read_file", {}), ("read_file", {"path": "../outside"}),
                                   ("read_file", {"path": "missing"}), ("unknown", {})]:
                    failed = await session.call_tool(name, args)
                    assert failed.isError
    asyncio.run(asyncio.wait_for(scenario(), 30))
