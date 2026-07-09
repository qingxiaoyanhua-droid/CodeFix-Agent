# OpenTelemetry 集成指南
## CodeFix-Agent 可观测性实战手册

> 本文档说明如何在 CodeFix-Agent 项目中启用和配置 OpenTelemetry + Prometheus 可观测性能力。
> 面向 AgentOps / SRE / AI infra 岗位面试准备。

---

## 目录

- [1. 快速开始（一行命令启动）](#1-快速开始一行命令启动)
- [2. 架构概览](#2-架构概览)
- [3. 安装依赖](#3-安装依赖)
- [4. OpenTelemetry 配置详解](#4-opentelemetry-配置详解)
- [5. Prometheus 配置详解](#5-prometheus-配置详解)
- [6. 代码集成说明](#6-代码集成说明)
- [7. Grafana 可视化（可选）](#7-grafana-可视化可选)
- [8. 生产环境部署](#8-生产环境部署)
- [9. 面试话术指南](#9-面试话术指南)
- [10. 常见问题排查](#10-常见问题排查)

---

## 1. 快速开始（一行命令启动）

### 方式一：Docker Compose 一键启动（推荐）

```bash
# 克隆项目后，在项目根目录执行：
docker-compose up -d prometheus

# 访问 Prometheus UI
open http://localhost:9090

# 查看 targets 状态（应该看到 codefix-agent UP）
```

### 方式二：本地开发调试

```bash
# 1. 安装依赖
pip install opentelemetry-api \
            opentelemetry-sdk \
            opentelemetry-exporter-otlp \
            prometheus-client

# 2. 启动 API Server（OTEL Console 模式，打印 spans 到终端）
OTEL_ENABLED=true \
OTEL_EXPORTER=console \
python -m src.api.api_server --mode local

# 3. 另一个终端：查看 Prometheus metrics
curl http://localhost:8000/metrics | head -50
```

### 方式三：Prometheus + Grafana 完整栈

```bash
# 启动完整可观测性栈（Prometheus + Grafana）
docker-compose up -d prometheus grafana

# 访问 Grafana (admin / codefix123)
open http://localhost:3030
```

---

## 2. 架构概览

```
┌─────────────────────────────────────────────────────────┐
│                   CodeFix-Agent                          │
│                                                          │
│  /fix (HTTP POST)                                        │
│    │                                                     │
│    ▼                                                     │
│  ┌──────────────────────────────────────────────┐        │
│  │   OTELTracer.start_span("/fix")              │        │
│  │     ├─ trace_phase("bug_analysis")            │        │
│  │     ├─ trace_agent("CodeFixer")              │        │
│  │     │    └─ trace_llm("gpt-4o-mini")        │        │
│  │     ├─ trace_tool("compile")                 │        │
│  │     └─ trace_memory("retrieve")               │        │
│  └──────────────────────────────────────────────┘        │
│    │                                                     │
│    ├─► Console (dev: stdout spans)                     │
│    ├─► OTLP gRPC ──► Jaeger / Tempo (prod)            │
│    └─► PrometheusMetrics                                │
│             │                                           │
│             ▼                                           │
│    GET /metrics ───────────────────────────────────────►│
│    (prometheus_client generate_latest)                   │
└─────────────────────────────────────────────────────────┘
                              │
                              ▼
                   ┌──────────────────┐
                   │   Prometheus      │
                   │   (scrape 15s)    │
                   └────────┬─────────┘
                            │
              ┌─────────────┼─────────────┐
              ▼             ▼             ▼
         ┌─────────┐  ┌──────────┐  ┌──────────┐
         │ Grafana │  │ Alertmgr │  │ Remote   │
         │ Dashboards│ │ (future) │  │ Write    │
         └─────────┘  └──────────┘  └──────────┘
```

### 三套可观测性系统并行工作

| 系统 | 用途 | 数据类型 | 典型工具 |
|------|------|----------|----------|
| **Langfuse** | 产品级 trace + 评估 | Trace/Span + Eval | Langfuse Cloud |
| **OpenTelemetry** | 标准 vendor-neutral 追踪 | W3C Trace Context Spans | Jaeger, Tempo, Zipkin |
| **Prometheus** | 指标采集 + 告警 | Counter, Histogram, Gauge | Prometheus + Grafana |

> 三者可并行工作，互不冲突。

---

## 3. 安装依赖

```bash
pip install \
    opentelemetry-api \
    opentelemetry-sdk \
    opentelemetry-exporter-otlp \
    prometheus-client

# 如使用 HTTP 协议（部分环境不支持 gRPC）：
pip install opentelemetry-exporter-otlp-proto-http
```

### 完整 `requirements.txt` 追加

```txt
# ---- Observability ----
opentelemetry-api>=1.22.0
opentelemetry-sdk>=1.22.0
opentelemetry-exporter-otlp>=1.22.0
prometheus-client>=0.19.0
```

---

## 4. OpenTelemetry 配置详解

### 4.1 环境变量配置

| 环境变量 | 默认值 | 说明 |
|---------|--------|------|
| `OTEL_ENABLED` | `false` | 设为 `true` 启用 OTEL |
| `OTEL_SERVICE_NAME` | `codefix-agent` | 服务名（Span 中体现）|
| `OTEL_EXPORTER` | `console` | `console` \| `otlp` |
| `OTEL_EXPORTER_PROTOCOL` | `grpc` | `grpc` \| `http` |
| `OTEL_EXPORTER_ENDPOINT` | `localhost:4317` | OTLP 接收端地址 |
| `OTEL_SAMPLE_RATE` | `1.0` | 采样率 0.0-1.0 |
| `DEPLOYMENT_ENV` | `development` | 部署环境标签 |

### 4.2 推荐的开发配置（Console Exporter）

```bash
# .env.development
OTEL_ENABLED=true
OTEL_EXPORTER=console
OTEL_SERVICE_NAME=codefix-agent-dev
```

效果：每个 Span 打印到 stdout，颜色高亮，开发调试最方便。

### 4.3 推荐的生产配置（OTLP → Jaeger）

```bash
# .env.production
OTEL_ENABLED=true
OTEL_EXPORTER=otlp
OTEL_EXPORTER_PROTOCOL=grpc
OTEL_EXPORTER_ENDPOINT=http://jaeger-collector:4317
OTEL_SERVICE_NAME=codefix-agent
OTEL_SAMPLE_RATE=0.1   # 生产环境降低采样率
DEPLOYMENT_ENV=production
```

### 4.4 开发调试（OTLP →本地 Jaeger）

```bash
# 启动本地 Jaeger (all-in-one)
docker run -d --name jaeger \
  -p 16686:16686 \
  -p 4317:4317 \
  jaegertracing/all-in-one:1.55

# 配置 OTEL
export OTEL_ENABLED=true
export OTEL_EXPORTER=otlp
export OTEL_EXPORTER_PROTOCOL=grpc
export OTEL_EXPORTER_ENDPOINT=http://localhost:4317

# 访问 Jaeger UI
open http://localhost:16686
```

### 4.5 Span 嵌套层次（CodeFix 标准流程）

```
CodeFixTask (root span, kind=SERVER)
  ├─ Phase.bug_analysis (kind=INTERNAL)
  │    └─ LLM.call (kind=CLIENT)
  ├─ Phase.root_cause (kind=INTERNAL)
  │    └─ LLM.call (kind=CLIENT)
  ├─ Phase.fix (kind=INTERNAL)
  │    ├─ Agent.CodeFixer (kind=CLIENT)
  │    │    ├─ LLM.call (kind=CLIENT)
  │    │    ├─ Tool.compile (kind=INTERNAL)
  │    │    └─ Tool.test (kind=INTERNAL)
  │    └─ Agent.Reviewer (kind=CLIENT)
  │         ├─ LLM.call (kind=CLIENT)
  │         └─ Tool.test (kind=INTERNAL)
  └─ Phase.review (kind=INTERNAL)
       └─ LLM.call (kind=CLIENT)
```

### 4.6 代码中使用 OTEL Tracer

```python
from observability.otel_tracer import (
    OTELTracer, SpanAttrs, get_otel_tracer
)

# 在 FastAPI endpoint 中
@app.post("/fix")
def fix_bug(req: FixRequest):
    otel = get_otel_tracer()
    if otel:
        with otel.trace_phase("bug_analysis", round_num=0) as span:
            span.set_attribute(SpanAttrs.MODEL_NAME, "gpt-4o-mini")
            analysis = agent.analyze(bug)
            span.set_attribute("analysis.nodes", len(analysis))
```

---

## 5. Prometheus 配置详解

### 5.1 环境变量

| 环境变量 | 默认值 | 说明 |
|---------|--------|------|
| `PROMETHEUS_ENABLED` | `false` | 设为 `true` 启用 |
| `PROMETHEUS_PORT` | `9090` | 独立 metrics 端口 |
| `PROMETHEUS_METRICS_PATH` | `/metrics` | 端点路径 |
| `PROMETHEUS_NAMESPACE` | `codefix` | 指标前缀 |

### 5.2 核心指标说明

```promql
# Agent 调用次数（按 agent_type 和 success 标签）
rate(codefix_agent_invocations_total[5m])

# Agent 延迟 P50 / P95
histogram_quantile(0.50, rate(codefix_agent_latency_seconds_bucket[5m]))
histogram_quantile(0.95, rate(codefix_agent_latency_seconds_bucket[5m]))

# 活跃会话数
codefix_active_sessions_gauge

# Token 使用量
rate(codefix_llm_prompt_tokens_total[1h])
rate(codefix_llm_completion_tokens_total[1h])

# Bug 修复成功率（按 bug_type）
sum(rate(codefix_bug_fixes_total{success="true"}[5m])) by (bug_type)
/
sum(rate(codefix_bug_fixes_total[5m])) by (bug_type)

# LLM Cost
sum(rate(codefix_cost_usd_total[1h]))
```

### 5.3 查看指标

```bash
# 方式 1：curl 直接查看
curl -s http://localhost:8000/metrics | grep "^codefix"

# 方式 2：Prometheus UI
# 打开 http://localhost:9090 → Status → Targets → codefix-agent → UP

# 方式 3：PromQL 查询
# 在 Prometheus UI 的 "Graph" 标签输入 PromQL 查询
```

---

## 6. 代码集成说明

### 6.1 新增文件

| 文件路径 | 说明 |
|---------|------|
| `src/observability/otel_tracer.py` | OpenTelemetry tracer 实现 |
| `src/observability/prometheus_metrics.py` | Prometheus metrics 实现 |
| `prometheus.yml` | Prometheus 配置文件 |
| `docker-compose.yml` | 一键启动编排文件 |

### 6.2 API Server 集成点

```python
# src/api/api_server.py

# lifespan() 中初始化：
async def lifespan(app: FastAPI):
    # OTEL tracer
    _otel_tracer = init_otel_tracer(...)   # 在 lifespan startup 中
    yield
    shutdown_otel_tracer()                   # 在 lifespan shutdown 中

    # Prometheus metrics
    _prom = init_prometheus_metrics(...)
    app.include_router(_prom.router())       # 挂载 /metrics 路由

# /fix endpoint 中记录：
with otel.start_span("/fix") as span:
    span.set_attribute(SpanAttrs.SUCCESS, True)
    prom.record_agent_latency("CoTReActAgent", ...)
```

### 6.3 Langfuse 与 OTEL 并行工作

两套追踪系统各自独立，互不影响：

```python
# Langfuse: 通过 LangfuseTracer
langfuse_tracer = LangfuseTracer.from_env()

# OpenTelemetry: 通过 OTELTracer
otel_tracer = OTELTracer.from_env()

# 并行使用：
with langfuse_tracer.trace_agent("CodeFixer", ...):
    with otel_tracer.trace_agent("CodeFixer", ...):
        result = agent.execute()
        # 两个系统各自记录，互不干扰
```

---

## 7. Grafana 可视化（可选）

### 7.1 启动 Grafana

```bash
docker-compose up -d grafana
open http://localhost:3030  # admin / codefix123
```

### 7.2 添加 Prometheus 数据源

1. 打开 Grafana → Settings → Data Sources → Add data source
2. 选择 Prometheus
3. URL: `http://prometheus:9090`（容器内网）或 `http://localhost:9090`（宿主机）
4. Save & Test

### 7.3 推荐 Dashboard 面板

| Panel Name | PromQL | 类型 |
|-----------|--------|------|
| Request Rate | `sum(rate(codefix_agent_invocations_total[5m]))` | Stat |
| Success Rate | `sum(rate(codefix_agent_invocations_total{success="true"}[5m])) / sum(rate(codefix_agent_invocations_total[5m]))` | Gauge |
| Latency P50/P95/P99 | `histogram_quantile(0.50/0.95/0.99, rate(codefix_agent_latency_seconds_bucket[5m]))` | Line |
| Active Sessions | `codefix_active_sessions_gauge` | Stat |
| Token Cost/hr | `sum(rate(codefix_cost_usd_total[1h]))` | Stat |
| Memory Hit Rate | `codefix_memory_hit_rate{level="l2_reflection"}` | Gauge |

---

## 8. 生产环境部署

### 8.1 使用 OTEL Collector（推荐）

```
Client (OTLP) ──► OTel Collector ──► Prometheus (metrics)
                    │               Jaeger/Tempo (traces)
                    │               Loki (logs)
```

OTel Collector 配置文件 (`otel-collector/config.yml`):

```yaml
receivers:
  otlp:
    protocols:
      grpc:
        endpoint: 0.0.0.0:4317
      http:
        endpoint: 0.0.0.0:4318

processors:
  batch:
    timeout: 5s
  memory_limiter:
    check_interval: 5s

exporters:
  prometheus:
    endpoint: "0.0.0.0:8889"
    namespace: "codefix"
    const_labels:
      service: codefix-agent

  jaeger:
    endpoint: jaeger:14250
    tls:
      insecure: true

service:
  pipelines:
    traces:
      receivers: [otlp]
      processors: [batch, memory_limiter]
      exporters: [jaeger]
    metrics:
      receivers: [otlp]
      processors: [batch, memory_limiter]
      exporters: [prometheus]
```

### 8.2 Kubernetes 部署示例

```yaml
# k8s/deployment.yaml (部分)
env:
  - name: OTEL_ENABLED
    value: "true"
  - name: OTEL_EXPORTER
    value: "otlp"
  - name: OTEL_EXPORTER_ENDPOINT
    value: "http://otel-collector.observability.svc:4317"
  - name: OTEL_SERVICE_NAME
    value: "codefix-agent"
  - name: PROMETHEUS_ENABLED
    value: "true"
---
# k8s/svc-metrics.yaml
apiVersion: v1
kind: Service
metadata:
  name: codefix-agent-metrics
spec:
  ports:
    - port: 9090
      name: metrics
  selector:
    app: codefix-agent
```

---

## 9. 面试话术指南

### 9.1 开场：从业务问题引入

> "我在 CodeFix-Agent 项目中实现了一套完整的多层次可观测性体系。"

### 9.2 描述挑战

> "项目初期只有 Langfuse 做 trace，功能完整但不够标准化。我们需要接入公司内部的 Prometheus + Grafana 体系，也需要标准化的 trace 格式对接公司的 Jaeger。"

### 9.3 技术选型

> "我调研了 OpenTelemetry 标准，它的 SDK 和 API 是分离的，API 只定义接口，SDK 实现可插拔。我选了 opentelemetry-api + opentelemetry-sdk + opentelemetry-exporter-otlp 这三个 stable 包，没有用 instrumentation-* 等实验性包。"

### 9.4 实现细节

> "我实现了三套可观测性系统并行工作的架构：
> 1. Langfuse：面向产品，提供 eval 能力和 UI
> 2. OpenTelemetry：标准 W3C Trace Context，对接公司 Jaeger，spans 里记录 agent_type、model、round、token_usage、latency 等语义属性
> 3. Prometheus：Counter/Histogram/Gauge，对接公司 Prometheus + Grafana，暴露 agent_invocations_total、agent_latency_seconds 等指标"

### 9.5 遇到的问题

> "一个坑是：Python 的 opentelemetry-exporter-otlp 的 gRPC 模式在 Windows 上依赖问题。我加了 fallback 逻辑，用 HTTP 协议兜底。另一个是采样率控制——生产环境用 OTEL_SAMPLE_RATE=0.1 降低开销。"

### 9.6 具体代码改动

> "我在 api_server.py 的 lifespan() 里初始化 TracerProvider，用 FastAPI middleware 给 /metrics 路由挂载 Prometheus handler。核心 /fix endpoint 里用 context manager 创建根 span，用 SpanAttrs 常量类统一属性命名（符合 OTel Semantic Conventions）。"

### 9.7 结果

> "上线后，我们可以同时从 Grafana 看 QPS/延迟/成功率，从 Jaeger 看单次请求的完整 span 嵌套（bug_analysis → root_cause → fix → review），从 Langfuse 看 eval 数据。"

### 9.8 回答追问

**Q: 如何保证 tracing 不影响性能？**
> "BatchSpanProcessor 是异步的，spans 先写内存 buffer，批量发送。生产环境降低采样率到 10%。"

**Q: Span 的 attributes 设计思路？**
> "我遵循 OTel Semantic Conventions，用 SpanAttrs 常量类统一 key 命名，比如 agent.type、agent.round、token.total，便于跨服务关联和 Grafana 查询。"

**Q: 和 Langfuse 有什么区别和联系？**
> "Langfuse 是商业 SaaS，专注 AI eval 和 prompt 管理；OTel 是 vendor-neutral 标准，数据完全自主可控。两者用不同模型：Langfuse 用 SDK 的装饰器/上下文管理器，OTel 用标准 W3C Trace Context。业务上两者互补，Langfuse 给 PM 看评估结果，OTel 给 SRE 看系统性能。"

---

## 10. 常见问题排查

### Q1: Prometheus 显示 target DOWN

```bash
# 检查 /metrics 是否可达
curl http://localhost:8000/metrics

# 检查 prometheus.yml 路径
# Windows: host.docker.internal → 宿主机 IP
# Linux: 可能需要 bridge 网络
```

### Q2: OTEL spans 没有发送到 Jaeger

```bash
# 检查 endpoint 配置
echo $OTEL_EXPORTER_ENDPOINT

# 检查 gRPC 端口是否可达
nc -zv localhost 4317

# 切换到 HTTP 协议试试
OTEL_EXPORTER_PROTOCOL=http
```

### Q3: metrics endpoint 返回 404

确保 `app.include_router(metrics_router())` 在 lifespan 中被调用，且 `PROMETHEUS_ENABLED=true`。

### Q4: 指标名不一致

所有指标都有 `codefix_` 前缀（由 `namespace="codefix"` 控制），查询时注意加上前缀。

### Q5: Windows 环境 OTLP gRPC 不工作

```bash
# Windows 改用 HTTP 协议
OTEL_EXPORTER_PROTOCOL=http
OTEL_EXPORTER_ENDPOINT=http://localhost:4318
```

---

## 附录：关键文件索引

| 文件 | 作用 |
|------|------|
| `src/observability/otel_tracer.py` | OTel tracer + span + context |
| `src/observability/prometheus_metrics.py` | Prometheus metrics + FastAPI router |
| `src/api/api_server.py` | lifespan 初始化 + /fix 插桩 |
| `prometheus.yml` | Prometheus scrape 配置 |
| `docker-compose.yml` | 一键启动 Prometheus + Grafana |
| `docs/interview/OpenTelemetry集成指南.md` | 本文档 |
