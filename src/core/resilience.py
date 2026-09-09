#!/usr/bin/env python3
"""
resilience.py — 统一容错降级层
===============================
职责：
  1. 封装 RetryPolicy + CircuitBreaker，提供统一入口
  2. safe_call() 支持 fallback 链（主模型 → 降级模型）
  3. 结构化错误返回，调用方无需理解异常类型

接入点（审计报告 P0-01）：
  - multi_agent_orchestrator._phase_solve   → 小模型调用
  - multi_agent_orchestrator._phase_review  → Reviewer 调用
  - api_server.OllamaModel.__call__         → Ollama API 调用

使用示例：
  result = safe_call(
      fn=solver_agent.run,
      args=(context,),
      fallback_fn=fallback_large_model.run,
      fallback_args=(context,),
      retry_policy=RetryPolicy(max_retries=2, base_delay=1.0),
      circuit_breaker=solver_cb,          # 可选
      model_name="solver",
  )
"""

from __future__ import annotations

import logging
import time
import threading
from dataclasses import dataclass, field
from typing import Callable, Optional, Any, Dict, Tuple, Type

from .retry_policy import RetryPolicy, BackoffType, RetryWithCircuitBreaker
from .circuit_breaker import CircuitBreaker, CircuitOpenError

logger = logging.getLogger(__name__)


# ==================== 可重试 / 不可重试异常白名单 ====================

# LLM / 网络层常见异常，按是否可重试分类
RETRYABLE_EXCEPTIONS: Tuple[Type[Exception], ...] = (
    ConnectionError,
    TimeoutError,
    OSError,          # network-level
)

NON_RETRYABLE_EXCEPTIONS: Tuple[Type[Exception], ...] = (
    ValueError,       # 业务参数错误，重试无意义
    PermissionError,
    FileNotFoundError,
)


# ==================== 结构化错误类型 ====================

class ResilienceError(Exception):
    """容错层所有异常的基类"""
    def __init__(self, msg: str, retryable: bool, fallback_triggered: bool = False):
        super().__init__(msg)
        self.retryable = retryable
        self.fallback_triggered = fallback_triggered


class MaxRetriesExceeded(ResilienceError):
    """重试次数耗尽"""
    def __init__(self, msg: str, attempts: int, last_error: Exception):
        super().__init__(msg, retryable=True)
        self.attempts = attempts
        self.last_error = last_error


class CircuitBreakerOpen(ResilienceError):
    """熔断器打开，所有请求被拒绝"""
    def __init__(self, msg: str, cooldown_remaining: float):
        super().__init__(msg, retryable=True)
        self.cooldown_remaining = cooldown_remaining


class FallbackFailed(ResilienceError):
    """主调用和 fallback 都失败了"""
    def __init__(self, msg: str, primary_error: Exception, fallback_error: Exception):
        super().__init__(msg, retryable=False, fallback_triggered=True)
        self.primary_error = primary_error
        self.fallback_error = fallback_error


class OllamaUnavailableError(Exception):
    """Ollama 服务不可用（网络 / 进程挂掉 / 500）"""
    def __init__(self, msg: str, cause: Optional[Exception] = None):
        super().__init__(msg)
        self.cause = cause


class EmptyGenerationError(Exception):
    """Ollama 可用但生成了空内容（连续重试后仍空）"""
    pass


# ==================== safe_call 核心 ====================

@dataclass
class SafeCallResult:
    """
    safe_call() 的返回结构，调用方通过 .ok / .fallback_triggered / .data / .error 字段判断。
    """
    ok: bool                         # 是否成功
    data: Any = None                 # 成功时返回的数据
    error: Optional[Exception] = None # 失败时的异常
    retryable: bool = False          # 是否可重试（上层可择机重试）
    fallback_triggered: bool = False # 是否触发了 fallback
    retry_count: int = 0             # 本次调用重试了几次
    circuit_breaker_state: str = "closed"

    def to_agent_dict(self) -> Dict[str, Any]:
        """
        转换为 agent 通用的 dict 格式，兼容 SharedContext 的消费方。
        """
        if self.ok:
            return {
                "status": "ok",
                "data": self.data,
                "fallback_triggered": self.fallback_triggered,
                "retry_count": self.retry_count,
            }
        return {
            "status": "error",
            "error": str(self.error),
            "error_type": type(self.error).__name__,
            "retryable": self.retryable,
            "fallback_triggered": self.fallback_triggered,
            "retry_count": self.retry_count,
            "circuit_breaker_state": self.circuit_breaker_state,
        }


def safe_call(
    fn: Callable,
    args: Tuple = (),
    kwargs: Dict = None,
    fallback_fn: Optional[Callable] = None,
    fallback_args: Tuple = (),
    fallback_kwargs: Dict = None,
    retry_policy: Optional[RetryPolicy] = None,
    circuit_breaker: Optional[CircuitBreaker] = None,
    model_name: str = "unknown",
    log_prefix: str = "[safe_call]",
    # P0-03 fix: 允许调用方注册自定义异常类型，避免循环 import
    extra_retryable: Tuple[Type[Exception], ...] = (),
    extra_non_retryable: Tuple[Type[Exception], ...] = (),
    # P0-03 fix: 明确指定不可重试的异常（优先于 base retryable_exceptions）
    non_retryable: Tuple[Type[Exception], ...] = (),
) -> SafeCallResult:
    """
    执行带重试 + 熔断 + fallback 的安全调用。

    参数：
      fn              : 主调用函数
      args / kwargs   : 主调用的位置/关键字参数
      fallback_fn     : 主调用完全失败后的降级函数（可选）
      fallback_args/kwargs : fallback 的参数
      retry_policy    : 重试策略（None = 不重试）
      circuit_breaker : 熔断器（None = 不熔断）
      model_name      : 用于日志的模型标识
      log_prefix      : 日志前缀

    返回：
      SafeCallResult(ok=True, data=...)   成功
      SafeCallResult(ok=False, ...)       失败（检查 fallback_triggered 字段）
    """
    if kwargs is None:
        kwargs = {}
    if fallback_kwargs is None:
        fallback_kwargs = {}

    cb_state = "closed"

    # ---- 包装层：合并 retry + circuit breaker ----
    def _wrapped() -> Any:
        return fn(*args, **kwargs)

    def _execute() -> Any:
        if circuit_breaker is not None:
            return circuit_breaker.call(_wrapped)
        return _wrapped()

    # ---- 主调用，带重试 ----
    primary_error: Optional[Exception] = None
    retry_count = 0

    # 合并全局 + 调用方传入的可重试/不可重试异常类型
    # non_retryable 参数具有最高优先级（None 表示"使用默认值"，空 tuple 表示"什么都不加"）
    _non_retryable: Tuple[Type[Exception], ...] = (
        non_retryable if non_retryable is not None else (
            NON_RETRYABLE_EXCEPTIONS + extra_non_retryable
        )
    )
    # 可重试 = 全局 RETRYABLE_EXCEPTIONS + extra_retryable（不包含在 base default=(Exception,) 里的）
    _retryable: Tuple[Type[Exception], ...] = RETRYABLE_EXCEPTIONS + extra_retryable

    if retry_policy is not None:
        # 构建本次调用专用的策略（含自定义异常类型）
        _policy = RetryPolicy(
            max_retries=retry_policy.max_retries,
            base_delay=retry_policy.base_delay,
            max_delay=retry_policy.max_delay,
            jitter=retry_policy.jitter,
            backoff=retry_policy.backoff,
            retryable_exceptions=_retryable,
            non_retryable_exceptions=_non_retryable,
        )
        _last_exc: Optional[Exception] = None

        for attempt in range(_policy.max_retries + 1):
            try:
                result = _execute()
                return SafeCallResult(
                    ok=True,
                    data=result,
                    retry_count=retry_count,
                    circuit_breaker_state=circuit_breaker.stats["state"] if circuit_breaker else "closed",
                )
            except CircuitOpenError as e:
                # 熔断打开 → 立即 fallback，不继续重试
                logger.warning(
                    f"{log_prefix} {model_name} circuit OPEN "
                    f"(cooldown={e.cooldown_remaining:.1f}s), falling back"
                )
                cb_state = "open"
                primary_error = e
                break
            except Exception as e:
                _last_exc = e
                retry_count = attempt + 1
                if not _policy.should_retry(attempt, e):
                    logger.error(
                        f"{log_prefix} {model_name} non-retryable error ({type(e).__name__}): {e}"
                    )
                    primary_error = e
                    break
                if attempt < _policy.max_retries:
                    delay = _policy.get_delay(attempt)
                    logger.warning(
                        f"{log_prefix} {model_name} attempt {attempt+1} failed ({type(e).__name__}), "
                        f"retrying in {delay:.2f}s"
                    )
                    _policy.sleep(attempt)
                else:
                    logger.error(
                        f"{log_prefix} {model_name} max retries ({attempt+1}) exceeded"
                    )
                    primary_error = e
        else:
            primary_error = _last_exc
    else:
        # 无重试策略，直接调用
        try:
            result = _execute()
            return SafeCallResult(
                ok=True,
                data=result,
                retry_count=0,
                circuit_breaker_state=circuit_breaker.stats["state"] if circuit_breaker else "closed",
            )
        except CircuitOpenError as e:
            cb_state = "open"
            primary_error = e
        except Exception as e:
            primary_error = e

    # ---- 主调用失败 → 尝试 fallback ----
    if fallback_fn is not None:
        logger.warning(f"{log_prefix} {model_name} primary failed ({primary_error}), trying fallback")
        try:
            fb_result = fallback_fn(*fallback_args, **fallback_kwargs)
            return SafeCallResult(
                ok=True,
                data=fb_result,
                fallback_triggered=True,
                retry_count=retry_count,
                circuit_breaker_state=cb_state,
            )
        except Exception as fb_err:
            logger.error(
                f"{log_prefix} {model_name} fallback also failed: {fb_err}"
            )
            return SafeCallResult(
                ok=False,
                error=FallbackFailed(
                    f"{model_name} primary + fallback both failed",
                    primary_error=primary_error,
                    fallback_error=fb_err,
                ),
                retryable=False,
                fallback_triggered=True,
                retry_count=retry_count,
                circuit_breaker_state=cb_state,
            )

    # ---- 无 fallback，返回主调用错误 ----
    retryable = isinstance(primary_error, CircuitOpenError) or (
        isinstance(primary_error, Exception)
        and isinstance(primary_error, RETRYABLE_EXCEPTIONS)
    )
    return SafeCallResult(
        ok=False,
        error=primary_error,
        retryable=retryable,
        fallback_triggered=False,
        retry_count=retry_count,
        circuit_breaker_state=cb_state,
    )


# ==================== 全局熔断器实例（按模型隔离） ====================

_solvers_cb: Dict[str, CircuitBreaker] = {}
_cb_lock = threading.Lock()


def get_solver_circuit_breaker(
    model_name: str = "default",
    failure_threshold: int = 5,
    recovery_timeout: float = 30.0,
) -> CircuitBreaker:
    """获取（或创建）指定 solver 模型的熔断器实例。"""
    with _cb_lock:
        if model_name not in _solvers_cb:
            _solvers_cb[model_name] = CircuitBreaker(
                failure_threshold=failure_threshold,
                recovery_timeout=recovery_timeout,
            )
        return _solvers_cb[model_name]


def reset_solver_circuit_breakers():
    """重置所有 solver 熔断器（测试 / 配置变更时调用）。"""
    with _cb_lock:
        for cb in _solvers_cb.values():
            cb.reset()


# ==================== Orchestrator 快速入口 ====================

def make_solver_retry_policy() -> RetryPolicy:
    """给 solver 小模型用的重试策略：3次重试，指数退避。"""
    return RetryPolicy(
        max_retries=3,
        base_delay=1.0,
        max_delay=15.0,
        jitter=True,
        backoff=BackoffType.EXPONENTIAL,
        retryable_exceptions=RETRYABLE_EXCEPTIONS,
        non_retryable_exceptions=NON_RETRYABLE_EXCEPTIONS,
    )


def make_reviewer_retry_policy() -> RetryPolicy:
    """给 reviewer 用的重试策略：2次重试（reviewer 更重，稍保守）。"""
    return RetryPolicy(
        max_retries=2,
        base_delay=0.5,
        max_delay=10.0,
        jitter=True,
        backoff=BackoffType.EXPONENTIAL,
        retryable_exceptions=RETRYABLE_EXCEPTIONS,
        non_retryable_exceptions=NON_RETRYABLE_EXCEPTIONS,
    )


__all__ = [
    "safe_call",
    "SafeCallResult",
    "ResilienceError",
    "MaxRetriesExceeded",
    "CircuitBreakerOpen",
    "FallbackFailed",
    "OllamaUnavailableError",
    "EmptyGenerationError",
    "get_solver_circuit_breaker",
    "reset_solver_circuit_breakers",
    "make_solver_retry_policy",
    "make_reviewer_retry_policy",
    "RETRYABLE_EXCEPTIONS",
    "NON_RETRYABLE_EXCEPTIONS",
]
