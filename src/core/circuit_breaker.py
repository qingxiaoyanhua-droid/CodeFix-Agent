#!/usr/bin/env python3
"""
CircuitBreaker: 熔断器

用途：
  连续失败 N 次 → 熔断（停止请求）
  冷却时间后 → 半开（允许 1 次试探）
  试探成功 → 恢复；失败 → 继续熔断

状态机：
  CLOSED（正常）→ 连续失败 N 次 → OPEN（熔断）
  OPEN → 冷却时间后 → HALF_OPEN（半开）
  HALF_OPEN → 成功 → CLOSED
  HALF_OPEN → 失败 → OPEN
"""

from __future__ import annotations

import time
import threading
from enum import Enum
from dataclasses import dataclass, field
from typing import Optional, Callable, Any, Dict, List


class CircuitState(Enum):
    CLOSED = "closed"       # 正常
    OPEN = "open"           # 熔断
    HALF_OPEN = "half_open" # 半开


@dataclass
class CircuitBreaker:
    """
    熔断器
    """
    failure_threshold: int = 5
    recovery_timeout: float = 30.0  # 冷却时间（秒）
    half_open_max_calls: int = 1

    state: CircuitState = CircuitState.CLOSED
    failure_count: int = 0
    last_failure_time: float = 0.0
    half_open_calls: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    # 统计
    total_calls: int = 0
    success_calls: int = 0
    rejected_calls: int = 0

    def call(self, fn: Callable, *args, **kwargs) -> Any:
        """
        尝试执行函数，带熔断保护。
        """
        with self.lock:
            self.total_calls += 1
            now = time.time()

            if self.state == CircuitState.OPEN:
                # 检查是否冷却
                if now - self.last_failure_time >= self.recovery_timeout:
                    self.state = CircuitState.HALF_OPEN
                    self.half_open_calls = 0
                else:
                    self.rejected_calls += 1
                    raise CircuitOpenError(
                        f"Circuit breaker is OPEN, "
                        f"retry in {self.recovery_timeout - (now - self.last_failure_time):.1f}s"
                    )

            if self.state == CircuitState.HALF_OPEN:
                if self.half_open_calls >= self.half_open_max_calls:
                    self.rejected_calls += 1
                    raise CircuitOpenError("Circuit breaker is HALF_OPEN, max calls exceeded")
                self.half_open_calls += 1

        # 执行
        try:
            result = fn(*args, **kwargs)
        except Exception as e:
            self._record_failure()
            raise
        else:
            self._record_success()
            return result

    def _record_success(self):
        with self.lock:
            self.success_calls += 1
            self.failure_count = 0
            if self.state == CircuitState.HALF_OPEN:
                self.state = CircuitState.CLOSED
                self.half_open_calls = 0

    def _record_failure(self):
        with self.lock:
            self.failure_count += 1
            self.last_failure_time = time.time()
            if self.state == CircuitState.HALF_OPEN:
                self.state = CircuitState.OPEN
                self.half_open_calls = 0
            elif self.failure_count >= self.failure_threshold:
                self.state = CircuitState.OPEN
                self.half_open_calls = 0

    def reset(self):
        with self.lock:
            self.state = CircuitState.CLOSED
            self.failure_count = 0
            self.last_failure_time = 0.0
            self.half_open_calls = 0

    @property
    def stats(self) -> Dict[str, Any]:
        return {
            "state": self.state.value,
            "failure_count": self.failure_count,
            "total_calls": self.total_calls,
            "success_calls": self.success_calls,
            "rejected_calls": self.rejected_calls,
            "success_rate": (
                f"{self.success_calls / self.total_calls:.2%}"
                if self.total_calls > 0 else "N/A"
            ),
        }


class CircuitOpenError(Exception):
    """熔断器打开时抛出的异常"""
    pass


__all__ = ["CircuitBreaker", "CircuitOpenError"]