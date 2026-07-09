#!/usr/bin/env python3
"""
OpenTelemetry Tracer for CodeFix-Agent
======================================
基于 opentelemetry-api 和 opentelemetry-sdk 实现全链路追踪，
将现有的 Langfuse tracer 能力以 OTLP 格式输出，
同时支持 gRPC 和 HTTP 两种协议，并自动导出 spans 到控制台（开发调试用）。

功能：
  - Trace（span 嵌套：bug_analysis → root_cause → fix → review）
  - Span attributes：agent_type、model、round、token_usage、latency 等
  - 可配置 OTLP exporter（gRPC / HTTP）
  - 与 Langfuse tracer 并行工作（不冲突）
  - Console exporter（开发调试用，默认关闭）

安装：
    pip install opentelemetry-api \
                opentelemetry-sdk \
                opentelemetry-exporter-otlp

环境变量：
    OTEL_ENABLED=true
    OTEL_SERVICE_NAME=codefix-agent
    OTEL_EXPORTER=console   # console | otlp
    OTEL_EXPORTER_PROTOCOL=grpc  # grpc | http/protobuf
    OTEL_EXPORTER_ENDPOINT=http://localhost:4317   # gRPC:4317  HTTP:4318
    OTEL_SAMPLE_RATE=1.0    # 0.0-1.0
"""

from __future__ import annotations

import os
import time
import logging
from dataclasses import dataclass, field
from typing import Dict, Optional, Any, Callable
from functools import wraps
from contextlib import contextmanager

logger = logging.getLogger(__name__)


# ==================== 依赖检查 ====================

OTEL_AVAILABLE = False
try:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import (
        BatchSpanProcessor,
        ConsoleSpanExporter,
    )
    from opentelemetry.sdk.resources import Resource, SERVICE_NAME
    from opentelemetry.semconv.resource import ResourceAttributes
    from opentelemetry.trace import Status, StatusCode, SpanKind
    from opentelemetry.trace.propagation import set_span_in_context
    OTEL_AVAILABLE = True
except ImportError:
    logger.warning(
        "OpenTelemetry packages not installed. "
        "Run: pip install opentelemetry-api opentelemetry-sdk opentelemetry-exporter-otlp"
    )

OTLP_AVAILABLE = False
try:
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanGrpcExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanHttpExporter
    OTLP_AVAILABLE = True
except ImportError:
    logger.warning(
        "opentelemetry-exporter-otlp not installed. "
        "Run: pip install opentelemetry-exporter-otlp"
    )


# ==================== 配置 ====================

@dataclass
class OTelConfig:
    """OpenTelemetry 连接配置"""
    enabled: bool = True
    service_name: str = "codefix-agent"
    exporter: str = "console"          # console | otlp
    protocol: str = "grpc"              # grpc | http
    endpoint: str = "http://localhost:4317"
    sample_rate: float = 1.0            # 0.0-1.0
    console_colors: bool = True         # 控制台输出是否带颜色

    @classmethod
    def from_env(cls) -> "OTelConfig":
        enabled = os.getenv("OTEL_ENABLED", "false").lower() == "true"
        exporter = os.getenv("OTEL_EXPORTER", "console")
        protocol = os.getenv("OTEL_EXPORTER_PROTOCOL", "grpc")
        endpoint = os.getenv("OTEL_EXPORTER_ENDPOINT", "http://localhost:4317")
        if protocol == "http":
            endpoint = os.getenv("OTEL_EXPORTER_ENDPOINT", "http://localhost:4318")
        return cls(
            enabled=enabled,
            service_name=os.getenv("OTEL_SERVICE_NAME", "codefix-agent"),
            exporter=exporter,
            protocol=protocol,
            endpoint=endpoint,
            sample_rate=float(os.getenv("OTEL_SAMPLE_RATE", "1.0")),
        )


# ==================== Token/Usage 统计（与 Langfuse 保持一致） ====================

@dataclass
class UsageStats:
    """Token 消耗统计（OTEL 版本）"""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    prompt_cost_usd: float = 0.0
    completion_cost_usd: float = 0.0
    total_cost_usd: float = 0.0
    model: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "prompt_cost_usd": self.prompt_cost_usd,
            "completion_cost_usd": self.completion_cost_usd,
            "total_cost_usd": self.total_cost_usd,
            "model": self.model,
        }


# ==================== Span 属性 Keys（语义约定） ====================

class SpanAttrs:
    """OTEL Span 标准属性 keys（符合 OpenTelemetry Semantic Conventions）"""
    SERVICE_NAME          = "service.name"
    AGENT_TYPE            = "agent.type"               # e.g. "CodeFixer", "Solver", "Reviewer"
    AGENT_NAME            = "agent.name"               # e.g. "CodeFixer"
    AGENT_ROUND           = "agent.round"              # int: 第几轮
    AGENT_PHASE           = "agent.phase"              # e.g. "bug_analysis", "root_cause", "fix", "review"
    MODEL_NAME            = "model.name"               # e.g. "gpt-4o-mini", "qwen2.5-coder:1.5b"
    MODEL_PROVIDER        = "model.provider"           # e.g. "openai", "ollama", "anthropic"
    TOKEN_PROMPT          = "token.prompt"
    TOKEN_COMPLETION      = "token.completion"
    TOKEN_TOTAL           = "token.total"
    COST_USD              = "cost.usd"
    LATENCY_MS            = "latency.ms"
    TASK_ID               = "task.id"
    SESSION_ID            = "session.id"
    BUG_TYPE              = "bug.type"
    LANGUAGE              = "language"
    ITERATION             = "iteration"
    ITERATIONS_TOTAL     = "iterations.total"
    MEMORY_L2_HIT         = "memory.l2_hit"
    MEMORY_L3_HIT         = "memory.l3_hit"
    MEMORY_RAG_HIT        = "memory.rag_hit"
    SKILL_EXTRACTED       = "skill.extracted"
    SUCCESS               = "success"
    ERROR_MESSAGE         = "error.message"
    ERROR_TYPE            = "error.type"


# ==================== OTELTracer ====================

class OTELTracer:
    """
    OpenTelemetry 全链路追踪器

    功能：
      - 基于 OpenTelemetry SDK 实现标准 W3C Trace Context
      - 支持 Console / OTLP-gRPC / OTLP-HTTP 三种导出方式
      - 与 LangfuseTracer 并行工作（不冲突，各自独立）
      - 提供上下文管理器 + 装饰器两种使用方式
      - 符合 OpenTelemetry Semantic Conventions 属性命名

    Span 嵌套层次（CodeFix Agent 标准流程）：
        CodeFixTask (root span)
          ├─ bug_analysis
          │    └─ LLM.call
          ├─ root_cause
          │    └─ LLM.call
          ├─ fix
          │    ├─ CodeFixer (Agent span)
          │    │    ├─ LLM.call
          │    │    └─ Tool.call
          │    └─ Reviewer (Agent span)
          │         ├─ LLM.call
          │         └─ Tool.call
          └─ review

    使用示例：
        ```python
        otel = OTELTracer.from_env()

        # 方式 1：上下文管理器
        with otel.start_span("CodeFixTask", phase="fix") as span:
            span.set_attribute(SpanAttrs.MODEL_NAME, "gpt-4o-mini")
            span.set_attribute(SpanAttrs.AGENT_ROUND, 0)
            result = agent.fix(bug)
            span.set_attribute(SpanAttrs.SUCCESS, result.success)

        # 方式 2：装饰器
        @otel.trace("agent_execute")
        def execute_agent(agent, context):
            return agent.run(context)

        # 方式 3：追踪 LLM 调用
        with otel.trace_llm("gpt-4o-mini", prompt_tokens=500, completion_tokens=200) as span:
            response = call_openai(...)
            span.set_output({"response": response})
        ```
    """

    _instance: Optional["OTELTracer"] = None

    def __init__(self, config: OTelConfig):
        self.config = config
        self._provider: Optional[Any] = None
        self._tracer: Optional[Any] = None
        self._current_span: Optional[Any] = None
        self._span_stack: list = []

        if config.enabled and OTEL_AVAILABLE:
            self._init_provider()

        OTELTracer._instance = self

    def _init_provider(self):
        """初始化 TracerProvider 并注册 exporter"""
        try:
            resource = Resource.create({
                SERVICE_NAME: self.config.service_name,
                ResourceAttributes.SERVICE_VERSION: "1.0.0",
                ResourceAttributes.DEPLOYMENT_ENVIRONMENT: os.getenv("DEPLOYMENT_ENV", "development"),
            })

            self._provider = TracerProvider(resource=resource)

            if self.config.exporter == "console":
                exporter = ConsoleSpanExporter()
                logger.info("[OTEL] Using ConsoleSpanExporter (dev mode)")
            elif self.config.exporter == "otlp":
                exporter = self._build_otlp_exporter()
                logger.info(
                    f"[OTEL] Using OTLP exporter: {self.config.protocol} -> {self.config.endpoint}"
                )
            else:
                logger.warning(f"[OTEL] Unknown exporter '{self.config.exporter}', using console")
                exporter = ConsoleSpanExporter()

            self._provider.add_span_processor(BatchSpanProcessor(exporter))
            trace.set_tracer_provider(self._provider)
            self._tracer = trace.get_tracer(self.config.service_name)

            logger.info(f"[OTEL] TracerProvider initialized: service={self.config.service_name}")

        except Exception as e:
            logger.error(f"[OTEL] Failed to initialize TracerProvider: {e}")
            self.config.enabled = False

    def _build_otlp_exporter(self):
        """根据配置构建 OTLP exporter（gRPC 或 HTTP）"""
        if not OTLP_AVAILABLE:
            raise ImportError(
                "opentelemetry-exporter-otlp not installed. "
                "Run: pip install opentelemetry-exporter-otlp"
            )

        if self.config.protocol == "grpc":
            exporter = OTLPSpanGrpcExporter(
                endpoint=self.config.endpoint,
                insecure=True,  # 开发环境跳过 TLS，生产环境设为 False 并配置证书
            )
        else:
            endpoint = self.config.endpoint
            if not endpoint.startswith("http"):
                endpoint = f"http://{endpoint}"
            if self.config.protocol == "http":
                exporter = OTLPSpanHttpExporter(endpoint=endpoint)
            else:
                raise ValueError(f"Unknown OTLP protocol: {self.config.protocol}")

        return exporter

    @classmethod
    def from_env(cls) -> "OTELTracer":
        """从环境变量创建 OTELTracer 实例"""
        config = OTelConfig.from_env()
        return cls(config)

    @classmethod
    def get_instance(cls) -> Optional["OTELTracer"]:
        """获取全局单例实例（未初始化时返回 None）"""
        return cls._instance

    # ==================== 生命周期 ====================

    def shutdown(self, timeout: float = 5.0):
        """优雅关闭 tracer provider（应用退出时调用）"""
        if self._provider is not None:
            try:
                self._provider.shutdown(timeout=timeout)
                logger.info("[OTEL] TracerProvider shutdown complete")
            except Exception as e:
                logger.warning(f"[OTEL] Error during shutdown: {e}")

    # ==================== Span 管理 ====================

    def start_span(
        self,
        name: str,
        kind: str = "agent",
        phase: str = "",
        parent_span: Optional[Any] = None,
        attributes: Optional[Dict[str, Any]] = None,
    ) -> "_OTelSpan":
        """
        开始一个 span（对应一个 Phase 或 Agent 执行）

        kind: agent | llm | tool | phase | loop_detect | memory | task
        phase: bug_analysis | root_cause | fix | review | ...
        """
        if not self.config.enabled or not self._tracer:
            return _NoOpOtelSpan()

        kind_map = {
            "agent":    SpanKind.CLIENT,
            "llm":      SpanKind.CLIENT,
            "tool":     SpanKind.INTERNAL,
            "phase":    SpanKind.INTERNAL,
            "loop_detect": SpanKind.INTERNAL,
            "memory":   SpanKind.INTERNAL,
            "task":     SpanKind.SERVER,
        }
        otel_kind = kind_map.get(kind, SpanKind.INTERNAL)

        span_name = name
        if phase:
            span_name = f"{phase}.{name}"

        try:
            span = self._tracer.start_span(
                name=span_name,
                kind=otel_kind,
                context=parent_span,
            )

            attrs = attributes or {}
            if kind:
                attrs[SpanAttrs.AGENT_TYPE] = kind
            if phase:
                attrs[SpanAttrs.AGENT_PHASE] = phase

            for key, value in attrs.items():
                if value is not None:
                    span.set_attribute(key, value)

            wrapped = _OTelSpan(span=span, tracer=self, name=name, kind=kind, phase=phase)
            self._span_stack.append(wrapped)
            return wrapped

        except Exception as e:
            logger.error(f"[OTEL] start_span failed: {e}")
            return _NoOpOtelSpan()

    def end_span(self, span: "_OTelSpan"):
        """结束一个 span"""
        if not self.config.enabled or not self._tracer:
            return
        try:
            span.end()
            if self._span_stack and self._span_stack[-1] is span:
                self._span_stack.pop()
        except Exception as e:
            logger.error(f"[OTEL] end_span failed: {e}")

    # ==================== 便捷方法 ====================

    def trace_task(
        self,
        task_id: str,
        session_id: str = "",
        bug_type: str = "",
        language: str = "python",
    ) -> "_OTelSpan":
        """追踪整个 bug 修复任务（根 span）"""
        return self.start_span(
            name=f"CodeFixTask.{task_id}",
            kind="task",
            phase="",
            attributes={
                SpanAttrs.TASK_ID: task_id,
                SpanAttrs.SESSION_ID: session_id,
                SpanAttrs.BUG_TYPE: bug_type,
                SpanAttrs.LANGUAGE: language,
            },
        )

    def trace_phase(
        self,
        phase: str,
        round_num: int = 0,
        session_id: str = "",
    ) -> "_OTelSpan":
        """
        追踪一个 Phase

        phase: bug_analysis | root_cause | fix | review
        """
        return self.start_span(
            name=f"Phase.{phase}.round_{round_num}",
            kind="phase",
            phase=phase,
            attributes={
                SpanAttrs.AGENT_PHASE: phase,
                SpanAttrs.AGENT_ROUND: round_num,
                SpanAttrs.SESSION_ID: session_id,
            },
        )

    def trace_agent(
        self,
        agent_name: str,
        round_num: int = 0,
        phase: str = "fix",
        model: str = "",
    ) -> "_OTelSpan":
        """追踪一个 Agent 执行"""
        return self.start_span(
            name=f"Agent.{agent_name}.round_{round_num}",
            kind="agent",
            phase=phase,
            attributes={
                SpanAttrs.AGENT_NAME: agent_name,
                SpanAttrs.AGENT_TYPE: "agent",
                SpanAttrs.AGENT_ROUND: round_num,
                SpanAttrs.MODEL_NAME: model,
            },
        )

    def trace_llm(
        self,
        model: str,
        provider: str = "",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: float = 0.0,
        round_num: int = 0,
    ) -> "_OTelSpan":
        """追踪一次 LLM 调用"""
        span = self.start_span(
            name=f"LLM.{model}",
            kind="llm",
            phase="",
            attributes={
                SpanAttrs.MODEL_NAME: model,
                SpanAttrs.MODEL_PROVIDER: provider,
                SpanAttrs.AGENT_ROUND: round_num,
                SpanAttrs.TOKEN_PROMPT: prompt_tokens,
                SpanAttrs.TOKEN_COMPLETION: completion_tokens,
                SpanAttrs.TOKEN_TOTAL: prompt_tokens + completion_tokens,
                SpanAttrs.COST_USD: cost_usd,
            },
        )
        return span

    def trace_tool(
        self,
        tool_name: str,
        round_num: int = 0,
        phase: str = "",
    ) -> "_OTelSpan":
        """追踪一次工具调用"""
        return self.start_span(
            name=f"Tool.{tool_name}.round_{round_num}",
            kind="tool",
            phase=phase,
            attributes={
                "tool.name": tool_name,
                SpanAttrs.AGENT_ROUND: round_num,
            },
        )

    def trace_loop_detect(
        self,
        dimension: str,
        count: int,
        round_num: int,
    ) -> "_OTelSpan":
        """追踪循环检测"""
        return self.start_span(
            name=f"LoopDetect.{dimension}",
            kind="loop_detect",
            phase="",
            attributes={
                "loop.dimension": dimension,
                "loop.count": count,
                SpanAttrs.AGENT_ROUND: round_num,
            },
        )

    def trace_memory(
        self,
        operation: str,
        stage: str = "",
        hit_rate: float = 0.0,
    ) -> "_OTelSpan":
        """追踪记忆操作"""
        return self.start_span(
            name=f"Memory.{operation}",
            kind="memory",
            phase="",
            attributes={
                "memory.operation": operation,
                "memory.stage": stage,
                "memory.hit_rate": hit_rate,
            },
        )

    # ==================== 装饰器 ====================

    def trace(
        self,
        name: str = "",
        kind: str = "agent",
        phase: str = "",
    ) -> Callable:
        """
        装饰器：为函数添加自动追踪

        用法：
            @otel.trace("CodeFixer.execute")
            def execute(self, context):
                ...
        """
        def decorator(func: Callable) -> Callable:
            @wraps(func)
            def wrapper(*args, **kwargs):
                span_name = name or f"{func.__qualname__}"
                with self.start_span(span_name, kind=kind, phase=phase) as span:
                    try:
                        result = func(*args, **kwargs)
                        if result is not None:
                            span.set_attribute("result.type", type(result).__name__)
                        return result
                    except Exception as e:
                        span.set_error(str(e))
                        span.set_attribute(SpanAttrs.ERROR_TYPE, type(e).__name__)
                        raise
            return wrapper
        return decorator


# ==================== Span 上下文管理器 ====================

class _NoOpOtelSpan:
    """空实现（OTEL 未启用时使用）"""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def set_attribute(self, key: str, value: Any):
        pass

    def add_event(self, name: str, attributes: Optional[Dict] = None):
        pass

    def set_status(self, status: str):
        pass

    def set_error(self, error: str):
        pass

    def end(self):
        pass

    def get_span(self):
        return None


class _OTelSpan:
    """
    OpenTelemetry Span 上下文管理器

    用法：
        span = otel.start_span("CodeFixer")
        span.set_attribute(SpanAttrs.MODEL_NAME, "gpt-4o-mini")
        span.set_attribute(SpanAttrs.AGENT_ROUND, 0)
        result = do_work()
        span.set_attribute(SpanAttrs.SUCCESS, True)
        span.end()  # 或用 with 语句自动 end
    """

    def __init__(
        self,
        span: Any,
        tracer: OTELTracer,
        name: str,
        kind: str,
        phase: str,
    ):
        self._span = span
        self._tracer = tracer
        self.name = name
        self.kind = kind
        self.phase = phase
        self._start_time: float = 0.0
        self._end_time: float = 0.0
        self._entered: bool = False

    def __enter__(self):
        self._start_time = time.time()
        self._entered = True
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._end_time = time.time()
        duration_ms = (self._end_time - self._start_time) * 1000
        self._span.set_attribute(SpanAttrs.LATENCY_MS, duration_ms)

        if exc_type is not None:
            self.set_error(str(exc_val))
            self._span.set_status(Status(StatusCode.ERROR, str(exc_val)))
            self._span.record_exception(exc_val)
        else:
            self._span.set_status(Status(StatusCode.OK))

        self._span.end()
        if self._tracer._span_stack and self._tracer._span_stack[-1] is self:
            self._tracer._span_stack.pop()

    def set_attribute(self, key: str, value: Any):
        """设置 span 属性"""
        if value is None:
            return
        try:
            self._span.set_attribute(key, value)
        except Exception as e:
            logger.warning(f"[OTEL] set_attribute failed: {e}")

    def add_event(self, name: str, attributes: Optional[Dict[str, Any]] = None):
        """添加 span 事件（如 "cache_hit"、"retry"）"""
        try:
            from opentelemetry.trace import Event
            if attributes:
                self._span.add_event(name, attributes=attributes)
            else:
                self._span.add_event(name)
        except Exception as e:
            logger.warning(f"[OTEL] add_event failed: {e}")

    def set_status(self, status: str):
        """设置 span 状态：ok | error"""
        try:
            from opentelemetry.trace import Status, StatusCode
            if status == "ok":
                self._span.set_status(Status(StatusCode.OK))
            else:
                self._span.set_status(Status(StatusCode.ERROR, status))
        except Exception:
            pass

    def set_error(self, error: str):
        """标记 span 为错误状态"""
        self.set_attribute(SpanAttrs.ERROR_MESSAGE, error)
        self.set_attribute(SpanAttrs.SUCCESS, False)

    def end(self):
        """结束 span（上下文管理器会自动调用）"""
        if not self._entered:
            self._end_time = time.time()
            duration_ms = (self._end_time - self._start_time) * 1000
            self._span.set_attribute(SpanAttrs.LATENCY_MS, duration_ms)
            self._span.set_status(Status(StatusCode.OK))
            self._span.end()

    def get_span(self) -> Any:
        """获取底层 OTEL Span 对象（用于跨进程传播）"""
        return self._span

    def get_context(self) -> Any:
        """获取 SpanContext（用于 inject 到 HTTP headers）"""
        try:
            from opentelemetry.trace.propagation import set_span_in_context
            return self._span.get_span_context()
        except Exception:
            return None


# ==================== Context Propagator（跨服务传播） ====================

def inject_trace_context(carrier: Dict[str, str]) -> Dict[str, str]:
    """
    将当前 trace context 注入到 HTTP carrier（dict headers）中。
    用于 HTTP 客户端调用下游服务时传播 trace context。

    用法：
        headers = {}
        inject_trace_context(headers)
        resp = requests.get(url, headers=headers)
    """
    try:
        from opentelemetry.trace import get_current_span
        from opentelemetry.propagate import inject
        inject(carrier)
        return carrier
    except ImportError:
        return carrier


def extract_trace_context(carrier: Dict[str, str]) -> Any:
    """
    从 HTTP carrier 中提取 trace context。
    用于 HTTP 服务端接收请求时还原 trace context。
    """
    try:
        from opentelemetry.propagate import extract
        return extract(carrier)
    except ImportError:
        return None


# ==================== 全局 Tracer 实例管理 ====================

_otel_tracer_global: Optional[OTELTracer] = None


def init_otel_tracer(
    service_name: str = "codefix-agent",
    exporter: str = "console",
    protocol: str = "grpc",
    endpoint: str = "http://localhost:4317",
    enabled: bool = True,
) -> OTELTracer:
    """
    应用入口初始化 OTEL tracer（推荐在 main() 或 lifespan() 中调用一次）。

    Returns: OTELTracer instance
    """
    global _otel_tracer_global
    config = OTelConfig(
        enabled=enabled,
        service_name=service_name,
        exporter=exporter,
        protocol=protocol,
        endpoint=endpoint,
    )
    _otel_tracer_global = OTELTracer(config)
    return _otel_tracer_global


def get_otel_tracer() -> Optional[OTELTracer]:
    """获取全局 OTELTracer 实例"""
    global _otel_tracer_global
    if _otel_tracer_global is None:
        config = OTelConfig.from_env()
        if config.enabled:
            _otel_tracer_global = OTELTracer(config)
    return _otel_tracer_global


def shutdown_otel_tracer():
    """全局关闭 OTEL tracer（应用退出时调用）"""
    global _otel_tracer_global
    if _otel_tracer_global is not None:
        _otel_tracer_global.shutdown()
        _otel_tracer_global = None


# ==================== 使用示例 ====================

if __name__ == "__main__":
    import os
    os.environ["OTEL_ENABLED"] = "true"
    os.environ["OTEL_EXPORTER"] = "console"
    os.environ["OTEL_SERVICE_NAME"] = "codefix-agent"

    # 初始化
    otel = OTELTracer.from_env()

    # 1. 追踪整个任务（根 span）
    with otel.trace_task(
        task_id="bug-001",
        session_id="sess-abc123",
        bug_type="off_by_one",
        language="python",
    ) as root_span:
        root_span.set_attribute(SpanAttrs.ITERATIONS_TOTAL, 3)

        # 2. 追踪 Phase
        with otel.trace_phase("bug_analysis", round_num=0) as span:
            span.set_attribute("analysis.tool", "AST")
            span.add_event("AST_parsed", {"nodes": 42})

        # 3. 追踪 Agent
        with otel.trace_agent("CodeFixer", round_num=0, phase="fix", model="gpt-4o-mini") as span:
            span.set_attribute(SpanAttrs.ITERATION, 0)

            # 4. 追踪 LLM
            with otel.trace_llm(
                "gpt-4o-mini",
                provider="openai",
                prompt_tokens=500,
                completion_tokens=200,
                cost_usd=0.002,
                round_num=0,
            ) as llm_span:
                llm_span.set_attribute("llm.response_tokens", 200)
                llm_span.add_event("cache_hit", {"key": "reflection_001"})

        # 5. 追踪工具
        with otel.trace_tool("compile", round_num=0, phase="fix") as span:
            span.add_event("compile_start")
            span.set_attribute("tool.duration_ms", 150)

        # 6. 追踪循环检测
        with otel.trace_loop_detect("code_change", count=3, round_num=2) as span:
            span.set_attribute("loop.action", "abort")

        # 7. 追踪记忆
        with otel.trace_memory("retrieve", stage="L2", hit_rate=0.7) as span:
            span.set_attribute("memory.hits", 3)

    print("OpenTelemetry 追踪示例完成")
    print("提示：设置 OTEL_EXPORTER=otlp OTEL_EXPORTER_ENDPOINT=http://localhost:4317 启用 OTLP 导出")

    # 优雅关闭
    otel.shutdown()
