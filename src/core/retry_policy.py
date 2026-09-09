#!/usr/bin/env python3
"""
RetryPolicy: 重试策略

核心设计：
  - Exponential backoff + jitter，防止 thundering herd
  - 可选接入 CircuitBreaker，连续失败熔断
  - 支持按异常类型决定是否重试（如 429 重试，400/401 不重试）

面试话术：
  "我做了指数退避 + jitter：delay = min(base * 2^attempt, max_delay)，
   再乘以 uniform(0, 1) 的抖动，避免多个请求同时撞上去。
   同时接 CircuitBreaker：连续失败 5 次熔断 30 秒，半开时放 1 个试探。"
"""

from __future__ import annotations

import time
import random
import logging
from enum import Enum
from dataclasses import dataclass, field
from typing import Callable, Optional, Tuple, Type

logger = logging.getLogger(__name__)


class BackoffType(str, Enum):
    EXPONENTIAL = "exponential"
    LINEAR = "linear"
    FIXED = "fixed"


@dataclass
class RetryPolicy:
    """
    重试策略
    """
    max_retries: int = 3
    base_delay: float = 1.0
    max_delay: float = 30.0
    jitter: bool = True
    backoff: BackoffType = BackoffType.EXPONENTIAL

    # 哪些异常类型应该重试（默认仅网络类异常，其他需显式注册）
    retryable_exceptions: Tuple[Type[Exception], ...] = (
        ConnectionError,
        TimeoutError,
        OSError,
    )
    # 哪些异常类型**不**应该重试
    non_retryable_exceptions: Tuple[Type[Exception], ...] = ()

    def get_delay(self, attempt: int) -> float:
        """
        计算下一次重试的延迟（秒），带 jitter。
        """
        if self.backoff == BackoffType.EXPONENTIAL:
            delay = self.base_delay * (2 ** attempt)
        elif self.backoff == BackoffType.LINEAR:
            delay = self.base_delay * (attempt + 1)
        else:
            delay = self.base_delay

        delay = min(delay, self.max_delay)

        if self.jitter:
            # Decorrelated jitter: uniform [0, delay]
            # 参考 AWS Architecture Blog: "Exponential Backoff And Jitter"
            delay = random.uniform(0, delay)

        return delay

    def sleep(self, attempt: int):
        delay = self.get_delay(attempt)
        logger.debug(f"[RetryPolicy] attempt={attempt}, sleeping {delay:.3f}s")
        time.sleep(delay)

    def should_retry(self, attempt: int, exc: Exception) -> bool:
        """
        判断是否应该重试
        """
        if attempt >= self.max_retries:
            return False
        if isinstance(exc, self.non_retryable_exceptions):
            return False
        if isinstance(exc, self.retryable_exceptions):
            return True
        return False

    def execute(self, fn: Callable, *args, **kwargs):
        """
        执行函数，失败时按策略重试
        """
        last_exception = None
        for attempt in range(self.max_retries + 1):
            try:
                return fn(*args, **kwargs)
            except Exception as e:
                last_exception = e
                if not self.should_retry(attempt, e):
                    raise
                if attempt < self.max_retries:
                    self.sleep(attempt)
                    logger.debug(f"[RetryPolicy] retrying after {e}")
                else:
                    logger.debug(f"[RetryPolicy] max retries reached: {e}")
        raise last_exception  # type: ignore[misc]


# ==================== Retry + CircuitBreaker 集成 ====================

@dataclass
class RetryWithCircuitBreaker:
    """
    重试 + 熔断器组合
    """
    retry_policy: RetryPolicy = field(default_factory=RetryPolicy)
    circuit_breaker: Optional["CircuitBreaker"] = None

    def execute(self, fn: Callable, *args, **kwargs):
        if self.circuit_breaker is not None:
            return self.circuit_breaker.call(
                lambda: self.retry_policy.execute(fn, *args, **kwargs)
            )
        return self.retry_policy.execute(fn, *args, **kwargs)


# ==================== 延迟计算工具函数 ====================

def exponential_backoff_with_jitter(
    attempt: int,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
) -> float:
    """
    计算指数退避 + jitter 的延迟。

    公式：
        delay = uniform(0, min(base_delay * 2^attempt, max_delay))

    参数：
        attempt: 当前重试次数（从 0 开始）
        base_delay: 基础延迟（秒）
        max_delay: 最大延迟（秒）

    返回：
        延迟秒数
    """
    delay = base_delay * (2 ** attempt)
    delay = min(delay, max_delay)
    return random.uniform(0, delay)


def decorrelated_jitter(
    attempt: int,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
) -> float:
    """
    Decorrelated jitter（AWS 推荐）
    相比 exponential_backoff_with_jitter，更能打散请求。
    """
    if attempt == 0:
        sleep = random.uniform(0, base_delay)
    else:
        sleep = min(max_delay, base_delay * (2 ** attempt))
        sleep = random.uniform(base_delay, sleep)
    return sleep


# 避免循环 import
try:
    from circuit_breaker import CircuitBreaker
except Exception:
    CircuitBreaker = None  # type: ignore


__all__ = [
    "RetryPolicy",
    "RetryWithCircuitBreaker",
    "BackoffType",
    "exponential_backoff_with_jitter",
    "decorrelated_jitter",
]