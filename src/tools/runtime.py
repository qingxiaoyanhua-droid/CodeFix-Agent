"""Shared synchronous tool dispatch for local agents and MCP adapters.

Execution deadlines belong to the concrete tool (HTTP client, sandbox, etc.).
This dispatcher deliberately does not pretend that timing out a thread stops it.
"""
from __future__ import annotations

import copy
import inspect
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from jsonschema import Draft202012Validator

logger = logging.getLogger(__name__)


def callable_schema(func: Callable, legacy: dict | None = None) -> dict:
    """Build argument validation from a callable and old descriptive fields."""
    kinds = {"str": "string", "int": "integer", "float": "number",
             "bool": "boolean", "dict": "object", "list": "array"}
    properties, required = {}, []
    additional = False
    for name, parameter in inspect.signature(func).parameters.items():
        if parameter.kind == parameter.VAR_KEYWORD:
            additional = True
            continue
        if parameter.kind == parameter.VAR_POSITIONAL:
            continue
        annotation = parameter.annotation
        kind = kinds.get(getattr(annotation, "__name__", str(annotation)))
        description = (legacy or {}).get(name, "")
        if kind is None and isinstance(description, str):
            kind = kinds.get(description.split(":", 1)[0])
        properties[name] = {"type": kind} if kind else {}
        if parameter.default is inspect.Parameter.empty:
            required.append(name)
        elif parameter.default is None and kind:
            properties[name]["type"] = [kind, "null"]
    return {"type": "object", "properties": properties, "required": required,
            "additionalProperties": additional}


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict
    func: Callable
    read_only: bool = True
    idempotent: bool = False
    requires_approval: bool = False
    scope: str = "read"
    path_arguments: tuple[str, ...] = ()
    max_output_bytes: int = 1024 * 1024


@dataclass
class Invocation:
    tool_name: str
    success: bool = False
    result: Any = None
    error: str | None = None
    error_code: str | None = None
    should_retry: bool = False
    latency_ms: float = 0
    call_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    task_id: str = ""


class ToolRuntime:
    def __init__(self, guard=None):
        if guard is None:
            try:
                from ..core.security.tool_guard import ToolGuard
            except ImportError:
                from core.security.tool_guard import ToolGuard
            guard = ToolGuard()
        self.guard = guard
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec, *, replace=False):
        if spec.name in self._tools and not replace:
            raise ValueError(f"Tool already registered: {spec.name}")
        if not spec.name or not callable(spec.func):
            raise ValueError("Tool requires a name and callable implementation")
        if spec.max_output_bytes <= 0:
            raise ValueError("max_output_bytes must be positive")
        schema = copy.deepcopy(spec.input_schema)
        Draft202012Validator.check_schema(schema)
        if inspect.iscoroutinefunction(spec.func):
            raise ValueError("Async tools require an async adapter")
        stored = copy.copy(spec)
        stored.input_schema = schema
        self._tools[spec.name] = stored

    def schemas(self):
        return [{"name": s.name, "description": s.description,
                 "inputSchema": copy.deepcopy(s.input_schema)}
                for s in self._tools.values()]

    def execute(self, name: str, arguments: dict, *, task_id="", agent_id="unknown",
                context=None, workspace_root: str | None = None) -> Invocation:
        started = time.perf_counter()
        outcome = Invocation(name, task_id=task_id)

        def fail(code, message, retry=False):
            outcome.error_code, outcome.error = code, message
            outcome.should_retry = retry
            return outcome

        try:
            spec = self._tools.get(name)
            if spec is None:
                return fail("UnknownTool", f"Unknown tool: {name}")
            if not isinstance(arguments, dict):
                return fail("InvalidArguments", "Arguments must be an object")
            args = copy.deepcopy(arguments)
            validation = next(Draft202012Validator(spec.input_schema).iter_errors(args), None)
            if validation:
                return fail("InvalidArguments", validation.message)
            try:
                bound = inspect.signature(spec.func).bind(**args)
            except TypeError as exc:
                return fail("InvalidArguments", str(exc))
            bound.apply_defaults()
            if workspace_root is not None:
                root = Path(workspace_root).resolve()
                for key in spec.path_arguments:
                    value = bound.arguments.get(key)
                    if value in (None, ""):
                        continue
                    path = Path(value)
                    path = (root / path).resolve() if not path.is_absolute() else path.resolve()
                    if not path.is_relative_to(root):
                        return fail("PermissionDenied", f"{key} is outside the workspace")
                    args[key] = str(path)
            decision = self.guard.pre_check(name, args, scope=spec.scope,
                                            agent_id=agent_id, context=context)
            if not decision.allow:
                return fail("PermissionDenied", decision.reason or "Tool access denied")
            if decision.needs_approval:
                return fail("ApprovalRequired", "Tool is waiting for trusted approval")
            # Metadata cannot be bypassed by a permissive or unregistered guard.
            if spec.requires_approval:
                capability = self.guard.get_capability(name)
                if capability is None or not capability.requires_approval:
                    return fail("ApprovalRequired", "Tool approval policy is not configured")
            try:
                value = spec.func(**args)
            except TimeoutError as exc:
                return fail("Timeout", str(exc), spec.idempotent)
            except ConnectionError as exc:
                return fail("Unavailable", str(exc), spec.idempotent)
            except Exception as exc:
                return fail("ExecutionError", str(exc))
            if inspect.isawaitable(value):
                if inspect.iscoroutine(value):
                    value.close()
                return fail("ExecutionError", "Awaitable returned by synchronous tool")
            post = self.guard.post_check(name, value, agent_id=agent_id)
            if not post.allow:
                return fail("PermissionDenied", post.reason or "Tool output denied")
            if post.redacted_result is not None:
                value = post.redacted_result
            encoded = json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")
            if len(encoded) > spec.max_output_bytes:
                return fail("OutputLimitExceeded", "Tool result exceeds output budget")
            outcome.result = value
            if isinstance(value, dict) and value.get("success") is False:
                return fail("ToolFailed", str(value.get("error") or "Tool reported failure"))
            if getattr(value, "success", None) is False:
                return fail("ToolFailed", str(getattr(value, "error", None) or "Tool reported failure"))
            outcome.success = True
            return outcome
        except Exception as exc:
            return fail("DispatchError", str(exc))
        finally:
            outcome.latency_ms = (time.perf_counter() - started) * 1000
            # Do not log raw source, arguments or tool output.
            logger.info("tool_call task=%s call=%s tool=%s success=%s error=%s latency_ms=%.2f",
                        task_id, outcome.call_id, name, outcome.success,
                        outcome.error_code, outcome.latency_ms)
