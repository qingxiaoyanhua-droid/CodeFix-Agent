# OpenTelemetry 可观测性模块
#
# 核心组件：
#   - otel_tracer.py: AgentTracer，零侵入 span 追踪层
#   - config.py: 配置常量（通过环境变量控制）
#
# 使用方式：
#   from src.core.observability import AgentTracer
#   tracer = AgentTracer(enable_otel=True)
#
# 环境变量：
#   ENABLE_OTEL=true|false          # 是否启用真实 OTel（默认 false，降级到 audit_log）
#   OTEL_SERVICE_NAME=codefix-agent  # 服务名
#   OTEL_EXPORTER_OTLP_ENDPOINT=...  # OTLP 导出端点（默认 http://localhost:4317）

from src.core.observability.otel_tracer import AgentTracer, get_tracer, ENABLE_OTEL

__all__ = [
    "AgentTracer",
    "get_tracer",
    "ENABLE_OTEL",
]
