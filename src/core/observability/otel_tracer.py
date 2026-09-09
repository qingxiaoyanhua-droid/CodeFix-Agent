# OpenTelemetry 追踪层 - AgentOps 可观测性核心
# 零侵入设计，ENABLE_OTEL=false 时降级到现有 audit_log/alert_system

from __future__ import annotations

import os
import time
import logging
from typing import Dict, Any, Optional, List
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# ==================== 配置 ====================

ENABLE_OTEL = os.environ.get("ENABLE_OTEL", "false").lower() == "true"
OTEL_SERVICE_NAME = os.environ.get("OTEL_SERVICE_NAME", "codefix-agent")
OTEL_EXPORTER_OTLP_ENDPOINT = os.environ.get(
    "OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317"
)


# ==================== OTel 导入（可失败）====================

_OTEL_AVAILABLE = False
_TracerProvider = None
_Tracer = None
_trace = None

if ENABLE_OTEL:
    try:
        from opentelemetry import trace
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.resources import Resource, SERVICE_NAME
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

        _OTEL_AVAILABLE = True
        _trace = trace
    except ImportError:
        logger.warning("[AgentTracer] opentelemetry not installed, falling back to audit_log")


# ==================== Span 上下文 ====================

@dataclass
class SpanContext:
    """轻量 span 上下文，兼容 OTel 和降级模式"""
    name: str
    task_id: str
    round: int = 0
    start_time: float = field(default_factory=time.time)
    attributes: Dict[str, Any] = field(default_factory=dict)
    events: List[Dict[str, Any]] = field(default_factory=list)
    _otel_span: Any = None  # 真实 OTel span（启用时）

    def add_event(self, name: str, attributes: Optional[Dict[str, Any]] = None) -> None:
        self.events.append({
            "name": name,
            "timestamp": time.time(),
            "attributes": attributes or {},
        })

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value

    def end(self, end_time: Optional[float] = None) -> None:
        if end_time is None:
            end_time = time.time()
        self.attributes["duration_ms"] = (end_time - self.start_time) * 1000


# ==================== AgentTracer ====================

class AgentTracer:
    """
    OpenTelemetry 风格的零侵入追踪层。

    设计原则：
    - ENABLE_OTEL=false 时，完全降级到现有 audit_log/alert_system，性能零影响
    - ENABLE_OTEL=true 时，打真实 OTel span 并导出到 OTLP endpoint
    - 所有异常都被吞掉，保证主流程稳定

    核心 span 名称：
      - solver.generate     : Solver 生成代码
      - reviewer.validate   : Reviewer 审查代码
      - memory.retrieve     : 记忆检索
      - memory.write        : 记忆写入
      - impact.analyze       : 影响分析
      - regression.check     : 回归检查
      - orchestrator.phase  : 编排器各阶段

    使用方式（Orchestrator 内部）：
        tracer = AgentTracer(enable_otel=False)
        ctx = tracer.start_span("solver.generate", {"task_id": "t1", "round": 1})
        # ... 执行 solver ...
        tracer.add_span_event(ctx, "done", {"outcome": "success"})
        tracer.end_span(ctx)
    """

    def __init__(
        self,
        enable_otel: bool = ENABLE_OTEL,
        service_name: str = OTEL_SERVICE_NAME,
        otlp_endpoint: str = OTEL_EXPORTER_OTLP_ENDPOINT,
    ):
        self._enabled = False
        self._otel_tracer = None
        self._active_spans: List[SpanContext] = []

        # 尝试初始化 OTel
        if enable_otel and _OTEL_AVAILABLE:
            try:
                resource = Resource.create({SERVICE_NAME: service_name})
                provider = TracerProvider(resource=resource)
                exporter = OTLPSpanExporter(endpoint=otlp_endpoint, insecure=True)
                provider.add_span_processor(BatchSpanProcessor(exporter))
                _trace.set_tracer_provider(provider)
                self._otel_tracer = _trace.get_tracer(service_name)
                self._enabled = True
                logger.info(
                    f"[AgentTracer] OTel enabled (service={service_name}, "
                    f"endpoint={otlp_endpoint})"
                )
            except Exception as e:
                logger.warning(f"[AgentTracer] OTel init failed: {e}, falling back")
                self._enabled = False
        else:
            if enable_otel and not _OTEL_AVAILABLE:
                logger.info(
                    "[AgentTracer] ENABLE_OTEL=true but opentelemetry not installed, "
                    "falling back to audit_log"
                )
            else:
                logger.info("[AgentTracer] Running in fallback mode (audit_log + alert_system)")

        # 降级依赖：audit_log 和 alert_system
        self._audit_log = self._init_audit_log()
        self._alert_system = self._init_alert_system()

    def _init_audit_log(self):
        """懒加载 audit_log，降级模式必需"""
        try:
            from src.core.security.audit_log import AuditLog
            return AuditLog()
        except Exception:
            return None

    def _init_alert_system(self):
        """懒加载 alert_system，降级模式必需"""
        try:
            from src.core.alert_system import AlertManager
            return AlertManager()
        except Exception:
            return None

    # ==================== 核心 API ====================

    def start_span(
        self,
        name: str,
        attributes: Optional[Dict[str, Any]] = None,
    ) -> SpanContext:
        """
        开始一个 span。

        Args:
            name: span 名称（如 "solver.generate"）
            attributes: 初始属性（如 {"task_id": "t1", "round": 1}）

        Returns:
            SpanContext 对象，调用 end_span() 时传入
        """
        attrs = dict(attributes or {})
        task_id = attrs.get("task_id", "")

        ctx = SpanContext(
            name=name,
            task_id=task_id,
            round=attrs.get("round", 0),
            start_time=time.time(),
            attributes=attrs,
        )

        if self._enabled and self._otel_tracer:
            try:
                otel_span = self._otel_tracer.start_span(name)
                ctx._otel_span = otel_span
                for k, v in attrs.items():
                    otel_span.set_attribute(k, str(v) if v is not None else "")
            except Exception as e:
                logger.debug(f"[AgentTracer] OTel start_span failed: {e}")

        self._active_spans.append(ctx)
        return ctx

    def end_span(self, ctx: SpanContext) -> None:
        """
        结束一个 span。

        Args:
            ctx: start_span() 返回的 SpanContext
        """
        ctx.end()

        # OTel 模式：结束真实 span
        if self._enabled and ctx._otel_span:
            try:
                for event in ctx.events:
                    ctx._otel_span.add_event(
                        event["name"],
                        attributes=event.get("attributes", {}),
                    )
                ctx._otel_span.end()
            except Exception as e:
                logger.debug(f"[AgentTracer] OTel end_span failed: {e}")

        # 降级模式：写入 audit_log
        if not self._enabled and self._audit_log:
            try:
                self._audit_log.record(
                    event_type=None,
                    actor=ctx.name.split(".")[0],
                    action=f"span_{ctx.name}",
                    payload={
                        "task_id": ctx.task_id,
                        "round": ctx.round,
                        "duration_ms": ctx.attributes.get("duration_ms", 0),
                        "events": ctx.events,
                        **ctx.attributes,
                    },
                )
            except Exception as e:
                logger.debug(f"[AgentTracer] audit_log write failed: {e}")

        # 清理
        if ctx in self._active_spans:
            self._active_spans.remove(ctx)

    def add_span_event(
        self,
        ctx: SpanContext,
        name: str,
        attributes: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        在 span 上打一个事件。

        Args:
            ctx: span 上下文
            name: 事件名（如 "compile_error", "test_fail", "loop_detected"）
            attributes: 事件属性（如 {"error_type": "SyntaxError"}）
        """
        ctx.add_event(name, attributes or {})

        # OTel 模式
        if self._enabled and ctx._otel_span:
            try:
                ctx._otel_span.add_event(
                    name,
                    attributes={k: str(v) for k, v in (attributes or {}).items()},
                )
            except Exception:
                pass

        # 降级模式：关键事件触发告警
        if not self._enabled and name in ("compile_error", "test_fail", "loop_detected", "quarantine"):
            self._emit_alert(name, ctx, attributes)

    def _emit_alert(
        self,
        event_name: str,
        ctx: SpanContext,
        attributes: Optional[Dict[str, Any]],
    ) -> None:
        """关键事件触发告警（降级模式）"""
        if self._alert_system is None:
            return

        try:
            from src.core.alert_system import AlertLevel

            # 事件名映射到 AlertManager.emit API
            level_map = {
                "compile_error": AlertLevel.ERROR,
                "test_fail": AlertLevel.ERROR,
                "loop_detected": AlertLevel.WARN,
                "quarantine": AlertLevel.ERROR,
                "large_model_takeover": AlertLevel.INFO,
            }
            level = level_map.get(event_name, AlertLevel.INFO)

            self._alert_system.emit(
                level=level,
                source=f"AgentTracer:{ctx.name}",
                code=event_name.upper(),
                message=f"{event_name} in {ctx.name} (task={ctx.task_id})",
                context={
                    "task_id": ctx.task_id,
                    "round": ctx.round,
                    "attributes": attributes or {},
                },
            )
        except Exception:
            pass

    # ==================== 指标记录 ====================

    def record_tokens(
        self,
        task_id: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float = 0.0,
        model: str = "",
    ) -> None:
        """
        记录 token 消耗指标。

        用于 Langfuse-style 成本追踪，每个任务结束时汇总。
        """
        payload = {
            "task_id": task_id,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "cost_usd": cost_usd,
            "model": model,
        }

        if self._enabled:
            # OTel 模式下记录为 metrics（此处简化为 span event）
            logger.debug(f"[AgentTracer] tokens recorded: {payload}")
        else:
            # 降级：写入 audit_log
            if self._audit_log:
                try:
                    self._audit_log.record(
                        event_type=None,
                        actor="metrics",
                        action="token_usage",
                        payload=payload,
                    )
                except Exception:
                    pass

    def record_outcome(
        self,
        task_id: str,
        outcome: str,
        quality_score: float = 0.0,
        latency_ms: float = 0.0,
    ) -> None:
        """
        记录任务最终结果。

        用于生成质量报告和 A/B 实验对比。
        """
        payload = {
            "task_id": task_id,
            "outcome": outcome,
            "quality_score": quality_score,
            "latency_ms": latency_ms,
        }

        if self._enabled:
            logger.debug(f"[AgentTracer] outcome recorded: {payload}")
        else:
            if self._audit_log:
                try:
                    self._audit_log.record(
                        event_type=None,
                        actor="metrics",
                        action="task_outcome",
                        payload=payload,
                    )
                except Exception:
                    pass

    # ==================== 批量指标（用于评测报告）====================

    def get_metrics_summary(self) -> Dict[str, Any]:
        """
        获取当前 tracer 的指标汇总（用于评测报告）。

        Returns:
            {
                "otel_enabled": bool,
                "active_spans": int,
                "total_spans": int,
            }
        """
        return {
            "otel_enabled": self._enabled,
            "active_spans": len(self._active_spans),
        }


# ==================== 便捷函数 ====================

# 全局 tracer 实例（延迟初始化）
_global_tracer: Optional[AgentTracer] = None


def get_tracer() -> AgentTracer:
    """获取全局 tracer 实例（单例）"""
    global _global_tracer
    if _global_tracer is None:
        _global_tracer = AgentTracer()
    return _global_tracer
