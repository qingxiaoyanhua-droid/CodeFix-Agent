#!/usr/bin/env python3
"""
Prometheus Metrics for CodeFix-Agent
===================================
基于 prometheus-client 实现 Prometheus metrics 端点，
暴露业务指标供 Prometheus 采集和 Grafana 可视化。

指标定义（符合 Prometheus 命名规范）：
  - Counter:   agent_invocations_total{agent_type, phase, success}
  - Histogram: agent_latency_seconds{agent_type, round}
  - Gauge:     token_usage_current{key_name}
  - Gauge:     active_sessions_gauge
  - Gauge:     memory_entries_gauge{level}
  - Counter:   llm_calls_total{model, provider}
  - Histogram: llm_latency_seconds{model}
  - Counter:   tool_calls_total{tool_name, success}
  - Gauge:     memory_hit_rate{level}

安装：
    pip install prometheus-client

环境变量：
    PROMETHEUS_ENABLED=true
    PROMETHEUS_PORT=8000   # metrics 端口（默认复用 server port）
"""

from __future__ import annotations

import os
import time
import logging
from typing import Optional, Dict, Any
from dataclasses import dataclass
from threading import Lock

logger = logging.getLogger(__name__)


# ==================== 依赖检查 ====================

PROMETHEUS_AVAILABLE = False
try:
    from prometheus_client import (
        Counter,
        Histogram,
        Gauge,
        CollectorRegistry,
        generate_latest,
        CONTENT_TYPE_LATEST,
        start_http_server,
        REGISTRY,
    )
    PROMETHEUS_AVAILABLE = True
except ImportError:
    logger.warning(
        "prometheus-client not installed. "
        "Run: pip install prometheus-client"
    )


# ==================== 配置 ====================

@dataclass
class PrometheusConfig:
    """Prometheus 配置"""
    enabled: bool = True
    port: int = 9090              # 独立 metrics 端口（与 FastAPI 服务端口分离）
    path: str = "/metrics"        # metrics 端点路径
    namespace: str = "codefix"    # 指标前缀：codefix_*

    # Histogram buckets（秒），覆盖 agent 延迟分布
    latency_buckets: tuple = (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0)

    @classmethod
    def from_env(cls) -> "PrometheusConfig":
        return cls(
            enabled=os.getenv("PROMETHEUS_ENABLED", "false").lower() == "true",
            port=int(os.getenv("PROMETHEUS_PORT", "9090")),
            path=os.getenv("PROMETHEUS_METRICS_PATH", "/metrics"),
            namespace=os.getenv("PROMETHEUS_NAMESPACE", "codefix"),
        )


# ==================== 指标定义 ====================

# 全局 registry（可替换为自定义 registry）
_registry: Optional[Any] = None

# Lazily-initialized metrics (avoid creating them before prometheus_client is available)
_metrics_initialized = False
_metrics: Dict[str, Any] = {}


def _init_metrics(registry: Any, namespace: str, buckets: tuple):
    """初始化所有 Prometheus 指标（只调用一次）"""
    global _metrics, _metrics_initialized
    if _metrics_initialized:
        return

    ns = namespace

    # ---- Agent 调用计数 ----
    _metrics["agent_invocations"] = Counter(
        "agent_invocations_total",
        "Total number of agent invocations",
        ["agent_type", "phase", "success"],
        registry=registry,
    )

    # ---- Agent 延迟 ----
    _metrics["agent_latency"] = Histogram(
        "agent_latency_seconds",
        "Agent execution latency in seconds",
        ["agent_type", "round"],
        buckets=buckets,
        registry=registry,
    )

    # ---- Token 使用量（Gauge：当前会话实时值）----
    _metrics["token_usage"] = Gauge(
        "token_usage_current",
        "Current token usage gauge by key name",
        ["key_name"],
        registry=registry,
    )

    # ---- 活跃会话数 ----
    _metrics["active_sessions"] = Gauge(
        "active_sessions_gauge",
        "Number of currently active sessions",
        [],
        registry=registry,
    )

    # ---- 内存层条目数 ----
    _metrics["memory_entries"] = Gauge(
        "memory_entries_gauge",
        "Number of entries in each memory layer",
        ["level"],
        registry=registry,
    )

    # ---- LLM 调用统计 ----
    _metrics["llm_calls"] = Counter(
        "llm_calls_total",
        "Total number of LLM API calls",
        ["model", "provider", "success"],
        registry=registry,
    )

    _metrics["llm_latency"] = Histogram(
        "llm_latency_seconds",
        "LLM API call latency in seconds",
        ["model"],
        buckets=buckets,
        registry=registry,
    )

    # ---- LLM Token 消耗 ----
    _metrics["llm_prompt_tokens"] = Counter(
        "llm_prompt_tokens_total",
        "Total prompt tokens consumed",
        ["model", "provider"],
        registry=registry,
    )

    _metrics["llm_completion_tokens"] = Counter(
        "llm_completion_tokens_total",
        "Total completion tokens generated",
        ["model", "provider"],
        registry=registry,
    )

    # ---- 工具调用统计 ----
    _metrics["tool_calls"] = Counter(
        "tool_calls_total",
        "Total number of tool calls",
        ["tool_name", "success"],
        registry=registry,
    )

    # ---- 记忆命中率 ----
    _metrics["memory_hit_rate"] = Gauge(
        "memory_hit_rate",
        "Memory hit rate by level",
        ["level"],
        registry=registry,
    )

    # ---- Session 请求计数 ----
    _metrics["session_requests"] = Counter(
        "session_requests_total",
        "Total session requests",
        ["session_id_hash"],
        registry=registry,
    )

    # ---- Bug 类型统计 ----
    _metrics["bug_fixes"] = Counter(
        "bug_fixes_total",
        "Total bug fix attempts",
        ["bug_type", "language", "success"],
        registry=registry,
    )

    # ---- 迭代次数统计 ----
    _metrics["iterations"] = Histogram(
        "agent_iterations",
        "Number of agent iterations per task",
        ["agent_type"],
        buckets=(1, 2, 3, 4, 5, 6, 7, 8, 9, 10),
        registry=registry,
    )

    # ---- Cost 统计 ----
    _metrics["cost_usd"] = Counter(
        "cost_usd_total",
        "Total cost in USD",
        ["model", "provider"],
        registry=registry,
    )

    _metrics_initialized = True


# ==================== PrometheusMetrics 类 ====================

class PrometheusMetrics:
    """
    Prometheus 指标收集器

    功能：
      - 暴露 /metrics 端点（通过 FastAPI router 或独立 HTTP server）
      - 提供线程安全的指标记录方法
      - 与 SessionManager.BusinessMetrics 互补（Prometheus 用于采集，BusinessMetrics 用于内存持久化）

    使用方式：

        metrics = PrometheusMetrics.from_env()

        # 记录 agent 调用
        metrics.record_agent_invocation("CodeFixer", phase="fix", success=True)
        metrics.record_agent_latency("CodeFixer", round=0, latency_seconds=1.23)

        # 记录 token 使用
        metrics.record_token_usage("gpt-4o-mini", prompt=500, completion=200)

        # 记录 LLM 调用
        metrics.record_llm_call("gpt-4o-mini", "openai", success=True, latency=0.5)
        metrics.record_llm_tokens("gpt-4o-mini", "openai", prompt=500, completion=200)

        # 获取 /metrics 输出
        metrics_output = metrics.get_metrics()

        # 在 FastAPI 中注册路由
        app.include_router(metrics.router())
    """

    _instance: Optional["PrometheusMetrics"] = None

    def __init__(
        self,
        config: PrometheusConfig,
        registry: Optional[Any] = None,
    ):
        self.config = config
        self._registry = registry or REGISTRY
        self._lock = Lock()
        self._http_server_started = False
        self._ns = config.namespace

        # LLM 调用聚合（用于计算 cost/prompt_tokens 等）
        self._llm_total_prompt_tokens: Dict[str, int] = {}
        self._llm_total_completion_tokens: Dict[str, int] = {}
        self._llm_total_cost: Dict[str, float] = {}

        if config.enabled and PROMETHEUS_AVAILABLE:
            _init_metrics(self._registry, config.namespace, config.latency_buckets)
            logger.info(
                f"[Prometheus] Initialized with namespace='{config.namespace}', "
                f"port={config.port}"
            )
        elif config.enabled:
            logger.warning("[Prometheus] prometheus-client not available, metrics disabled")

        PrometheusMetrics._instance = self

    @classmethod
    def from_env(cls, registry: Optional[Any] = None) -> "PrometheusMetrics":
        """从环境变量创建 PrometheusMetrics 实例"""
        config = PrometheusConfig.from_env()
        return cls(config, registry=registry)

    @classmethod
    def get_instance(cls) -> Optional["PrometheusMetrics"]:
        """获取全局单例实例"""
        return cls._instance

    # ==================== HTTP Server（可选，独立模式）====================

    def start_http_server(self) -> bool:
        """
        启动独立的 metrics HTTP server（可选，不影响 FastAPI 集成）。

        默认监听 9090 端口，Prometheus 从该端口抓取。
        如果与 FastAPI 共用端口，请使用 FastAPI router 方式。

        Returns: True if server started, False otherwise
        """
        if not self.config.enabled or not PROMETHEUS_AVAILABLE:
            return False
        if self._http_server_started:
            return True

        try:
            start_http_server(port=self.config.port, registry=self._registry)
            self._http_server_started = True
            logger.info(f"[Prometheus] HTTP server started on :{self.config.port}")
            return True
        except Exception as e:
            logger.error(f"[Prometheus] Failed to start HTTP server on :{self.config.port}: {e}")
            return False

    # ==================== 指标记录方法 ====================

    def record_agent_invocation(
        self,
        agent_type: str,
        phase: str = "",
        success: bool = True,
    ):
        """记录 Agent 调用计数"""
        if not self.config.enabled or not PROMETHEUS_AVAILABLE:
            return
        try:
            _metrics["agent_invocations"].labels(
                agent_type=agent_type,
                phase=phase,
                success=str(success).lower(),
            ).inc()
        except Exception as e:
            logger.warning(f"[Prometheus] record_agent_invocation failed: {e}")

    def record_agent_latency(
        self,
        agent_type: str,
        round: int = 0,
        latency_seconds: float = 0.0,
    ):
        """记录 Agent 执行延迟"""
        if not self.config.enabled or not PROMETHEUS_AVAILABLE:
            return
        try:
            _metrics["agent_latency"].labels(
                agent_type=agent_type,
                round=str(round),
            ).observe(latency_seconds)
        except Exception as e:
            logger.warning(f"[Prometheus] record_agent_latency failed: {e}")

    def record_token_usage(
        self,
        key_name: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
    ):
        """
        记录 token 使用量（Gauge：表示当前值，可用于监控实时 token 消耗）。

        key_name 通常为模型名称，如 "gpt-4o-mini", "qwen2.5-coder"
        """
        if not self.config.enabled or not PROMETHEUS_AVAILABLE:
            return
        try:
            _metrics["token_usage"].labels(key_name=key_name).set(
                prompt_tokens + completion_tokens
            )
        except Exception as e:
            logger.warning(f"[Prometheus] record_token_usage failed: {e}")

    def record_active_sessions(self, count: int):
        """记录当前活跃会话数"""
        if not self.config.enabled or not PROMETHEUS_AVAILABLE:
            return
        try:
            _metrics["active_sessions"].labels().set(count)
        except Exception as e:
            logger.warning(f"[Prometheus] record_active_sessions failed: {e}")

    def record_memory_entries(self, level: str, count: int):
        """记录各内存层条目数"""
        if not self.config.enabled or not PROMETHEUS_AVAILABLE:
            return
        try:
            _metrics["memory_entries"].labels(level=level).set(count)
        except Exception as e:
            logger.warning(f"[Prometheus] record_memory_entries failed: {e}")

    def record_llm_call(
        self,
        model: str,
        provider: str = "",
        success: bool = True,
        latency_seconds: float = 0.0,
    ):
        """记录 LLM API 调用"""
        if not self.config.enabled or not PROMETHEUS_AVAILABLE:
            return
        try:
            _metrics["llm_calls"].labels(
                model=model,
                provider=provider,
                success=str(success).lower(),
            ).inc()
            if latency_seconds > 0:
                _metrics["llm_latency"].labels(model=model).observe(latency_seconds)
        except Exception as e:
            logger.warning(f"[Prometheus] record_llm_call failed: {e}")

    def record_llm_tokens(
        self,
        model: str,
        provider: str = "",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: float = 0.0,
    ):
        """记录 LLM Token 消耗和 Cost"""
        if not self.config.enabled or not PROMETHEUS_AVAILABLE:
            return
        try:
            if prompt_tokens > 0:
                _metrics["llm_prompt_tokens"].labels(model=model, provider=provider).inc(prompt_tokens)
            if completion_tokens > 0:
                _metrics["llm_completion_tokens"].labels(model=model, provider=provider).inc(completion_tokens)
            if cost_usd > 0:
                _metrics["cost_usd"].labels(model=model, provider=provider).inc(cost_usd)
        except Exception as e:
            logger.warning(f"[Prometheus] record_llm_tokens failed: {e}")

    def record_tool_call(
        self,
        tool_name: str,
        success: bool = True,
    ):
        """记录工具调用"""
        if not self.config.enabled or not PROMETHEUS_AVAILABLE:
            return
        try:
            _metrics["tool_calls"].labels(
                tool_name=tool_name,
                success=str(success).lower(),
            ).inc()
        except Exception as e:
            logger.warning(f"[Prometheus] record_tool_call failed: {e}")

    def record_memory_hit_rate(
        self,
        level: str,  # l2_reflection | l3_skill | rag | e_pool | x_pool
        hit_rate: float,
    ):
        """记录记忆命中率"""
        if not self.config.enabled or not PROMETHEUS_AVAILABLE:
            return
        try:
            _metrics["memory_hit_rate"].labels(level=level).set(hit_rate)
        except Exception as e:
            logger.warning(f"[Prometheus] record_memory_hit_rate failed: {e}")

    def record_bug_fix(
        self,
        bug_type: str,
        language: str = "python",
        success: bool = True,
    ):
        """记录 Bug 修复尝试"""
        if not self.config.enabled or not PROMETHEUS_AVAILABLE:
            return
        try:
            _metrics["bug_fixes"].labels(
                bug_type=bug_type[:64],
                language=language,
                success=str(success).lower(),
            ).inc()
        except Exception as e:
            logger.warning(f"[Prometheus] record_bug_fix failed: {e}")

    def record_iterations(
        self,
        agent_type: str,
        iterations: int,
    ):
        """记录每次任务的迭代次数"""
        if not self.config.enabled or not PROMETHEUS_AVAILABLE:
            return
        try:
            _metrics["iterations"].labels(agent_type=agent_type).observe(iterations)
        except Exception as e:
            logger.warning(f"[Prometheus] record_iterations failed: {e}")

    # ==================== FastAPI 集成 ====================

    def router(self, path: Optional[str] = None, tags: Optional[list] = None):
        """
        返回 FastAPI Router，挂载 /metrics 端点。

        用法：
            from fastapi import FastAPI
            app = FastAPI()
            app.include_router(metrics.router())
        """
        if not PROMETHEUS_AVAILABLE:
            return None

        try:
            from fastapi import APIRouter, Response
            router = APIRouter(tags=tags or ["Observability"])
            metrics_path = path or self.config.path

            @router.get(metrics_path, include_in_schema=False)
            def metrics_endpoint():
                """
                Prometheus /metrics endpoint.
                Returns metrics in Prometheus text format.
                """
                return Response(
                    content=generate_latest(self._registry),
                    media_type=CONTENT_TYPE_LATEST,
                )

            return router

        except ImportError:
            logger.warning("[Prometheus] FastAPI not available, cannot create router")
            return None

    # ==================== 输出 ====================

    def get_metrics(self) -> bytes:
        """
        获取当前所有指标（Prometheus text format）。
        用于集成到 FastAPI /metrics 端点。
        """
        if not PROMETHEUS_AVAILABLE:
            return b"# prometheus-client not available"
        try:
            return generate_latest(self._registry)
        except Exception as e:
            logger.error(f"[Prometheus] get_metrics failed: {e}")
            return b"# error generating metrics"

    def get_content_type(self) -> str:
        """获取 Prometheus content type"""
        return CONTENT_TYPE_LATEST


# ==================== 全局实例管理 ====================

_prometheus_metrics_global: Optional[PrometheusMetrics] = None


def init_prometheus_metrics(
    port: int = 9090,
    namespace: str = "codefix",
    enabled: bool = True,
) -> PrometheusMetrics:
    """
    应用入口初始化 Prometheus metrics（推荐在 main() 或 lifespan() 中调用一次）。

    Returns: PrometheusMetrics instance
    """
    global _prometheus_metrics_global
    config = PrometheusConfig(
        enabled=enabled,
        port=port,
        namespace=namespace,
    )
    _prometheus_metrics_global = PrometheusMetrics(config)
    return _prometheus_metrics_global


def get_prometheus_metrics() -> Optional[PrometheusMetrics]:
    """获取全局 PrometheusMetrics 实例"""
    global _prometheus_metrics_global
    if _prometheus_metrics_global is None:
        config = PrometheusConfig.from_env()
        if config.enabled:
            _prometheus_metrics_global = PrometheusMetrics(config)
    return _prometheus_metrics_global


# ==================== SessionManager 桥接 ====================

def sync_session_metrics(session_manager: Any):
    """
    将 SessionManager 的 BusinessMetrics 同步到 Prometheus。

    可在定时任务或 /metrics 端点被调用前执行。
    """
    metrics = get_prometheus_metrics()
    if metrics is None:
        return

    try:
        biz = session_manager._metrics

        # 同步活跃会话数
        metrics.record_active_sessions(len(session_manager._active_sessions))

        # 同步内存层条目数
        if hasattr(biz, "l2_reflection_hits"):
            total_reflection = biz.l2_reflection_hits
            total_skill = biz.l3_skill_hits
            metrics.record_memory_entries("l2_reflection", total_reflection)
            metrics.record_memory_entries("l3_skill", total_skill)

    except Exception as e:
        logger.warning(f"[Prometheus] sync_session_metrics failed: {e}")


# ==================== 使用示例 ====================

if __name__ == "__main__":
    import os
    os.environ["PROMETHEUS_ENABLED"] = "true"
    os.environ["PROMETHEUS_PORT"] = "9090"

    # 初始化
    metrics = PrometheusMetrics.from_env()

    # 方式 1：启动独立 HTTP server（Prometheus 从 :9090 抓取）
    metrics.start_http_server()
    print(f"Prometheus metrics server running on :{metrics.config.port}")
    print(f"Metrics endpoint: http://localhost:{metrics.config.port}/metrics")

    # 记录示例指标
    metrics.record_agent_invocation("CodeFixer", phase="fix", success=True)
    metrics.record_agent_latency("CodeFixer", round=0, latency_seconds=1.23)
    metrics.record_llm_call("gpt-4o-mini", "openai", success=True, latency=0.45)
    metrics.record_llm_tokens("gpt-4o-mini", "openai", prompt=500, completion=200, cost_usd=0.002)
    metrics.record_tool_call("compile", success=True)
    metrics.record_memory_hit_rate("l2_reflection", 0.7)
    metrics.record_active_sessions(3)
    metrics.record_bug_fix("off_by_one", "python", success=True)
    metrics.record_iterations("CodeFixer", 3)

    # 打印 metrics 输出
    output = metrics.get_metrics()
    print("\n--- Prometheus /metrics output ---")
    print(output.decode("utf-8"))

    print("\n提示：配置 prometheus.yml 从 localhost:9090 抓取指标")
    print("访问 http://localhost:9090/metrics 查看原始指标输出")
