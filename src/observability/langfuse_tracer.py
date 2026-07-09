#!/usr/bin/env python3
"""
Langfuse 全链路追踪模块
========================
为 CodeFix-Agent 提供端到端可观测性：
  - 每个 Agent 执行（LLM 调用）生成 trace
  - 每个 Phase 节点生成 span
  - 输入/输出/延迟/token 消耗 全量记录
  - 支持嵌套 trace（Orchestrator → Agent → LLM）

安装：pip install langfuse langchain-core

环境变量：
  LANGFUSE_PUBLIC_KEY=...
  LANGFUSE_SECRET_KEY=...
  LANGFUSE_HOST=https://cloud.langfuse.com  # 或自托管地址
"""

from __future__ import annotations

import os
import time
import json
import logging
from dataclasses import dataclass, field
from typing import Dict, Optional, Any, List, Callable
from functools import wraps
from contextlib import contextmanager
from datetime import datetime

logger = logging.getLogger(__name__)


# ==================== 依赖检查 ====================

LANGFUSE_AVAILABLE = False
try:
    from langfuse import Langfuse
    from langfuse.api.resources.commons.commons import TraceKind
    from langfuse.api.resources.observations.observations import ObservationKind
    LANGFUSE_AVAILABLE = True
except ImportError:
    logger.warning("langfuse 未安装，跳过追踪。pip install langfuse 开启。")


# ==================== 配置 ====================

@dataclass
class LangfuseConfig:
    """Langfuse 连接配置"""
    public_key: str = ""
    secret_key: str = ""
    host: str = "https://cloud.langfuse.com"
    enabled: bool = True          # 全局开关
    sample_rate: float = 1.0     # 采样率（0.0-1.0）

    @classmethod
    def from_env(cls) -> "LangfuseConfig":
        return cls(
            public_key=os.getenv("LANGFUSE_PUBLIC_KEY", ""),
            secret_key=os.getenv("LANGFUSE_SECRET_KEY", ""),
            host=os.getenv("LANGFUSE_HOST", "https://cloud.langfuse.com"),
            enabled=os.getenv("LANGFUSE_ENABLED", "true").lower() == "true",
            sample_rate=float(os.getenv("LANGFUSE_SAMPLE_RATE", "1.0")),
        )


# ==================== Token/Usage 统计 ====================

@dataclass
class UsageStats:
    """Token 消耗统计"""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    prompt_cost_usd: float = 0.0
    completion_cost_usd: float = 0.0
    total_cost_usd: float = 0.0
    model: str = ""

    def to_dict(self) -> Dict:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "prompt_cost_usd": self.prompt_cost_usd,
            "completion_cost_usd": self.completion_cost_usd,
            "total_cost_usd": self.total_cost_usd,
            "model": self.model,
        }

    @classmethod
    def from_openai_response(cls, response: Any, model: str = "") -> "UsageStats":
        """从 OpenAI API 响应提取 usage"""
        usage = getattr(response, "usage", None) or {}
        return cls(
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=usage.get("completion_tokens", 0),
            total_tokens=usage.get("total_tokens", 0),
            model=model or getattr(response, "model", ""),
        )


# ==================== Span/Event 记录 ====================

@dataclass
class SpanRecord:
    """追踪记录（内存版，可序列化为 JSON）"""
    name: str
    trace_id: str
    span_id: str
    parent_span_id: str = ""
    kind: str = "agent"          # agent | llm | tool | phase

    # 时间
    start_time: float = 0.0
    end_time: float = 0.0
    duration_ms: float = 0.0

    # 内容
    input: Optional[Dict] = None
    output: Optional[Dict] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    # LLM 专有
    usage: Optional[UsageStats] = None
    model: str = ""
    status: str = "success"      # success | error

    def to_dict(self) -> Dict:
        return {
            "name": self.name,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "kind": self.kind,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "duration_ms": self.duration_ms,
            "input": self.input,
            "output": self.output,
            "metadata": self.metadata,
            "usage": self.usage.to_dict() if self.usage else None,
            "model": self.model,
            "status": self.status,
        }


# ==================== LangfuseTracer ====================

class LangfuseTracer:
    """
    全链路追踪器

    使用方式：

    ```python
    tracer = LangfuseTracer.from_env()

    # 方式 1：上下文管理器（自动 start/end）
    with tracer.start_span("CodeFixer.round_1") as span:
        span.input = {"buggy_code": "..."}
        result = codefixer.fix(bug)
        span.output = {"fixed_code": result}
        span.usage = UsageStats(prompt_tokens=100, completion_tokens=50)

    # 方式 2：装饰器
    @tracer.trace_llm("gpt-4o")
    def call_llm(prompt):
        return openai.chat.completions.create(...)

    # 方式 3：追踪整个任务
    with tracer.start_trace(task_id="bug-001", metadata={"bug_type": "off_by_one"}):
        orchestrator.run()
    ```
    """

    def __init__(self, config: LangfuseConfig):
        self.config = config
        self._lf = None
        self._current_trace = None
        self._trace_stack: List[Any] = []       # 嵌套 trace 栈

        if config.enabled and LANGFUSE_AVAILABLE:
            self._init_langfuse()

    def _init_langfuse(self):
        if not self.config.public_key or not self.config.secret_key:
            logger.warning("[Langfuse] 未配置 key，跳过初始化")
            self.config.enabled = False
            return

        try:
            self._lf = Langfuse(
                public_key=self.config.public_key,
                secret_key=self.config.secret_key,
                host=self.config.host,
            )
            logger.info(f"[Langfuse] 初始化成功: {self.config.host}")
        except Exception as e:
            logger.error(f"[Langfuse] 初始化失败: {e}")
            self.config.enabled = False

    @classmethod
    def from_env(cls) -> "LangfuseTracer":
        return cls(LangfuseConfig.from_env())

    # ==================== Trace 管理 ====================

    def start_trace(
        self,
        task_id: str,
        name: str = "task",
        metadata: Optional[Dict] = None,
        user_id: str = "",
    ):
        """
        开始一个根 trace（对应一个完整的 bug 修复任务）

        Returns: SpanContext manager
        """
        if not self.config.enabled:
            return _NoOpContext()

        import uuid
        trace_id = task_id or uuid.uuid4().hex[:16]

        try:
            self._current_trace = self._lf.trace(
                name=name,
                id=trace_id,
                user_id=user_id,
                metadata=metadata or {},
            )
            self._trace_stack.append(self._current_trace)
            logger.debug(f"[Langfuse] Start trace {trace_id}")
        except Exception as e:
            logger.error(f"[Langfuse] start_trace failed: {e}")
            self._current_trace = None

        return _TraceContext(self, trace_id)

    def end_trace(self, trace_id: str, status: str = "success"):
        """结束一个 trace"""
        if not self.config.enabled or not self._current_trace:
            return

        try:
            self._current_trace.update(
                metadata={"final_status": status}
            )
            self._trace_stack.pop()
            if self._trace_stack:
                self._current_trace = self._trace_stack[-1]
            else:
                self._current_trace = None
            logger.debug(f"[Langfuse] End trace {trace_id}")
        except Exception as e:
            logger.error(f"[Langfuse] end_trace failed: {e}")

    # ==================== Span 管理 ====================

    def start_span(
        self,
        name: str,
        span_type: str = "agent",
        parent_span_id: str = "",
        metadata: Optional[Dict] = None,
        input_data: Optional[Dict] = None,
    ) -> "_SpanContext":
        """
        开始一个 span（对应一个 Phase 或 Agent 执行）

        span_type: agent | llm | tool | phase | loop_detect | memory
        """
        if not self.config.enabled:
            return _NoOpSpan()

        import uuid
        span_id = uuid.uuid4().hex[:12]
        span = _SpanContext(
            tracer=self,
            name=name,
            span_id=span_id,
            parent_span_id=parent_span_id,
            span_type=span_type,
            metadata=metadata or {},
            input_data=input_data,
        )
        span.__enter__()
        return span

    def _log_span(self, record: SpanRecord):
        """内部：真正发送到 Langfuse"""
        if not self.config.enabled or not self._lf:
            return

        try:
            obs_kwargs = {
                "name": record.name,
                "start_time": datetime.fromtimestamp(record.start_time),
                "end_time": datetime.fromtimestamp(record.end_time),
                "metadata": record.metadata,
            }

            if record.kind == "llm":
                obs_kwargs["kind"] = ObservationKind.LLM
                obs_kwargs["input"] = record.input
                obs_kwargs["output"] = record.output
                obs_kwargs["model"] = record.model
                if record.usage:
                    obs_kwargs["usage"] = {
                        "prompt_tokens": record.usage.prompt_tokens,
                        "completion_tokens": record.usage.completion_tokens,
                        "total_tokens": record.usage.total_tokens,
                    }
                    obs_kwargs["prompt_tokens"] = record.usage.prompt_tokens
                    obs_kwargs["completion_tokens"] = record.usage.completion_tokens
                obs_kwargs["status"] = record.status
            elif record.kind in ("agent", "phase"):
                obs_kwargs["kind"] = ObservationKind.AGENT
                obs_kwargs["input"] = record.input
                obs_kwargs["output"] = record.output
                obs_kwargs["status"] = record.status
            else:
                obs_kwargs["kind"] = ObservationKind.TOOL
                obs_kwargs["input"] = record.input
                obs_kwargs["output"] = record.output
                obs_kwargs["status"] = record.status

            self._current_trace.log(**obs_kwargs)

        except Exception as e:
            logger.error(f"[Langfuse] _log_span failed: {e}")

    # ==================== 便捷方法 ====================

    def trace_agent(
        self,
        agent_name: str,
        round_num: int = 0,
    ) -> _SpanContext:
        """追踪一个 Agent 执行"""
        return self.start_span(
            name=f"Agent.{agent_name}.round_{round_num}",
            span_type="agent",
            metadata={"agent": agent_name, "round": round_num},
        )

    def trace_phase(
        self,
        phase: str,
        round_num: int = 0,
    ) -> _SpanContext:
        """追踪一个 Phase"""
        return self.start_span(
            name=f"Phase.{phase}.round_{round_num}",
            span_type="phase",
            metadata={"phase": phase, "round": round_num},
        )

    def trace_llm(
        self,
        model: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: float = 0.0,
    ) -> _SpanContext:
        """追踪一次 LLM 调用"""
        span = self.start_span(
            name=f"LLM.{model}",
            span_type="llm",
            metadata={"model": model},
        )
        span.usage = UsageStats(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            total_cost_usd=cost_usd,
            model=model,
        )
        return span

    def trace_tool(
        self,
        tool_name: str,
        round_num: int = 0,
    ) -> _SpanContext:
        """追踪一次工具调用"""
        return self.start_span(
            name=f"Tool.{tool_name}.round_{round_num}",
            span_type="tool",
            metadata={"tool": tool_name, "round": round_num},
        )

    def trace_loop_detect(
        self,
        dimension: str,
        count: int,
        round_num: int,
    ) -> _SpanContext:
        """追踪循环检测"""
        return self.start_span(
            name=f"LoopDetect.{dimension}",
            span_type="loop_detect",
            metadata={"dimension": dimension, "count": count, "round": round_num},
        )

    def trace_memory(
        self,
        operation: str,     # retrieve | write | checkpoint
        stage: str = "",
        hit_rate: float = 0.0,
    ) -> _SpanContext:
        """追踪记忆操作"""
        return self.start_span(
            name=f"Memory.{operation}",
            span_type="memory",
            metadata={"operation": operation, "stage": stage, "hit_rate": hit_rate},
        )


# ==================== Context Managers ====================

class _NoOpContext:
    """空实现（Langfuse 未启用时使用）"""
    def __enter__(self): return self
    def __exit__(self, *a): pass


class _TraceContext:
    def __init__(self, tracer: LangfuseTracer, trace_id: str):
        self._tracer = tracer
        self._trace_id = trace_id
    def __enter__(self): return self
    def __exit__(self, *a):
        self._tracer.end_trace(self._trace_id)


class _SpanContext:
    """
    Span 上下文管理器

    用法：
        span = tracer.start_span("CodeFixer")
        span.input = {"code": "..."}
        result = do_work()
        span.output = {"result": result}
        span.usage = UsageStats(...)
        span.__exit__()  # 自动发送
    """

    def __init__(
        self,
        tracer: LangfuseTracer,
        name: str,
        span_id: str,
        parent_span_id: str = "",
        span_type: str = "agent",
        metadata: Optional[Dict] = None,
        input_data: Optional[Dict] = None,
    ):
        self._tracer = tracer
        self.name = name
        self.span_id = span_id
        self.parent_span_id = parent_span_id
        self.span_type = span_type
        self.metadata = metadata or {}
        self.input = input_data
        self.output: Optional[Dict] = None
        self.usage: Optional[UsageStats] = None
        self.model: str = ""
        self.status: str = "success"
        self._start_time: float = 0.0
        self._end_time: float = 0.0

    def __enter__(self):
        self._start_time = time.time()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._end_time = time.time()
        duration_ms = (self._end_time - self._start_time) * 1000

        if exc_type is not None:
            self.status = "error"
            self.metadata["error"] = str(exc_val)

        record = SpanRecord(
            name=self.name,
            trace_id=getattr(self._tracer._current_trace, "id", ""),
            span_id=self.span_id,
            parent_span_id=self.parent_span_id,
            kind=self.span_type,
            start_time=self._start_time,
            end_time=self._end_time,
            duration_ms=duration_ms,
            input=self.input,
            output=self.output,
            metadata=self.metadata,
            usage=self.usage,
            model=self.model,
            status=self.status,
        )
        self._tracer._log_span(record)

    def set_error(self, error: str):
        self.status = "error"
        self.metadata["error"] = error

    def set_input(self, data: Dict):
        self.input = data

    def set_output(self, data: Dict):
        self.output = data


# ==================== 装饰器 ====================

def traced(
    name: str = "",
    span_type: str = "agent",
):
    """
    装饰器：为函数添加自动追踪

    用法：
        @traced("CodeFixer.execute")
        def execute(self, context):
            ...
    """
    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(self, *args, **kwargs):
            tracer = getattr(self, "tracer", None)
            if tracer is None:
                return func(self, *args, **kwargs)

            span_name = name or f"{self.__class__.__name__}.{func.__name__}"
            with tracer.start_span(span_name, span_type=span_type) as span:
                try:
                    result = func(self, *args, **kwargs)
                    span.output = {"result": str(result)[:500]}
                    return result
                except Exception as e:
                    span.set_error(str(e))
                    raise
        return wrapper
    return decorator


# ==================== 使用示例 ====================

if __name__ == "__main__":
    # 初始化（会自动读取环境变量）
    tracer = LangfuseTracer.from_env()

    # 1. 追踪整个任务
    with tracer.start_trace(task_id="bug-001", name="CodeFixTask", metadata={"bug_type": "null_pointer"}):
        # 2. 追踪 Phase
        with tracer.trace_phase("ASTParse", round_num=0) as span:
            span.input = {"file": "main.py"}
            span.output = {"ast_nodes": 42}

        # 3. 追踪 Agent
        with tracer.trace_agent("CodeFixer", round_num=0) as span:
            span.input = {"buggy_code": "x = null + 1"}
            span.usage = UsageStats(prompt_tokens=500, completion_tokens=200, model="gpt-4o-mini")
            span.output = {"fixed_code": "if x is not None: ..."}

        # 4. 追踪 LLM
        with tracer.trace_llm("gpt-4o-mini", prompt_tokens=500, completion_tokens=200) as span:
            span.input = {"prompt": "Fix the bug..."}
            span.output = {"response": "Here is the fix..."}

        # 5. 追踪工具
        with tracer.trace_tool("compile", round_num=0) as span:
            span.input = {"file": "main.py"}
            span.output = {"success": True, "duration_ms": 150}

        # 6. 追踪循环检测
        with tracer.trace_loop_detect("code_change", count=3, round_num=2) as span:
            span.output = {"action": "abort", "reason": "code change ratio < 5%"}

        # 7. 追踪记忆
        with tracer.trace_memory("retrieve", stage="L2", hit_rate=0.7) as span:
            span.input = {"query": "null pointer fix patterns"}
            span.output = {"memories": [{"code": "...", "similarity": 0.85}]}

    print("Langfuse 追踪示例完成")
