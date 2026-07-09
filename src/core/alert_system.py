#!/usr/bin/env python3
"""
分层告警系统：4 级告警 + 处理器
=================================
设计原则：简单够用，不过度设计

告警级别：
  L1 INFO   - 正常流程提示（自动记录）
  L2 WARN   - 需要关注（可能有问题）
  L3 ERROR  - 执行失败（需要干预）
  L4 CRIT   - 系统级问题（停止执行）
"""

from __future__ import annotations

import logging
import time
import traceback
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Any
from enum import Enum

logger = logging.getLogger(__name__)


# ==================== 告警级别 ====================

class AlertLevel(Enum):
    INFO = 1    # L1: 正常流程
    WARN = 2    # L2: 警告
    ERROR = 3   # L3: 错误
    CRIT = 4    # L4: 严重


ALERT_NAMES = {
    AlertLevel.INFO: "INFO",
    AlertLevel.WARN: "WARN",
    AlertLevel.ERROR: "ERROR",
    AlertLevel.CRIT: "CRIT",
}

ALERT_EMOJI = {
    AlertLevel.INFO: "ℹ️",
    AlertLevel.WARN: "⚠️",
    AlertLevel.ERROR: "❌",
    AlertLevel.CRIT: "🚨",
}


# ==================== 告警事件 ====================

@dataclass
class Alert:
    """一条告警"""
    level: AlertLevel
    source: str              # 谁触发的，如 "CodeFixer", "CycleDetector"
    code: str                # 告警码，如 "LOOP_001", "TOOL_FAIL_003"
    message: str             # 人类可读消息
    context: Dict[str, Any] = field(default_factory=dict)  # 额外上下文
    timestamp: float = field(default_factory=time.time)
    handled: bool = False

    def __str__(self):
        emoji = ALERT_EMOJI[self.level]
        name = ALERT_NAMES[self.level]
        return f"[{name}] {emoji} [{self.source}] {self.code}: {self.message}"


# ==================== 处理器 ====================

AlertHandler = Callable[[Alert], None]


class AlertManager:
    """
    分层告警管理器

    使用方式：
        alerts = AlertManager()

        # 注册处理器
        alerts.register(AlertLevel.WARN, my_warn_handler)
        alerts.register(AlertLevel.ERROR, my_error_handler)

        # 触发告警
        alerts.emit(AlertLevel.ERROR, "CodeFixer", "TOOL_FAIL",
                    "compile 失败 3 次", {"round": 3})
    """

    def __init__(self):
        self._handlers: Dict[AlertLevel, List[AlertHandler]] = {
            level: [] for level in AlertLevel
        }
        self.history: List[Alert] = []
        self._counts: Dict[AlertLevel, int] = {level: 0 for level in AlertLevel}

    # ==================== 注册 ====================

    def register(self, level: AlertLevel, handler: AlertHandler) -> None:
        """注册一个处理器到指定级别"""
        self._handlers[level].append(handler)

    def register_default_handlers(self) -> None:
        """注册默认处理器（打印到日志）"""
        # L1 INFO: 只记录到日志
        self.register(AlertLevel.INFO, lambda a: logger.info(str(a)))

        # L2 WARN: 记录 + 打印
        def warn_handler(a: Alert):
            logger.warning(str(a))
        self.register(AlertLevel.WARN, warn_handler)

        # L3 ERROR: 记录 + 打印 + 累加计数
        def error_handler(a: Alert):
            logger.error(str(a))
        self.register(AlertLevel.ERROR, error_handler)

        # L4 CRIT: 记录 + 打印 + 抛出
        def crit_handler(a: Alert):
            logger.critical(str(a) + "\n" + traceback.format_exc())
            raise RuntimeError(f"CRITICAL ALERT: {a.code} - {a.message}")
        self.register(AlertLevel.CRIT, crit_handler)

    # ==================== 触发 ====================

    def emit(
        self,
        level: AlertLevel,
        source: str,
        code: str,
        message: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> Alert:
        """触发一条告警"""
        alert = Alert(
            level=level,
            source=source,
            code=code,
            message=message,
            context=context or {},
        )
        self.history.append(alert)
        self._counts[level] += 1

        # 调用处理器
        for handler in self._handlers[level]:
            try:
                handler(alert)
            except Exception as e:
                logger.error(f"告警处理器异常: {e}")

        return alert

    # ==================== 便捷方法 ====================

    def info(self, source: str, code: str, message: str, **ctx):
        return self.emit(AlertLevel.INFO, source, code, message, ctx)

    def warn(self, source: str, code: str, message: str, **ctx):
        return self.emit(AlertLevel.WARN, source, code, message, ctx)

    def error(self, source: str, code: str, message: str, **ctx):
        return self.emit(AlertLevel.ERROR, source, code, message, ctx)

    def crit(self, source: str, code: str, message: str, **ctx):
        return self.emit(AlertLevel.CRIT, source, code, message, ctx)

    # ==================== 统计 ====================

    def get_counts(self) -> Dict[str, int]:
        return {ALERT_NAMES[k]: v for k, v in self._counts.items()}

    def get_recent(self, level: Optional[AlertLevel] = None, limit: int = 10) -> List[Alert]:
        """获取最近的告警"""
        history = self.history
        if level:
            history = [a for a in history if a.level == level]
        return history[-limit:]

    def has_errors(self) -> bool:
        return self._counts[AlertLevel.ERROR] > 0

    def has_criticals(self) -> bool:
        return self._counts[AlertLevel.CRIT] > 0

    def clear(self) -> None:
        self.history.clear()
        self._counts = {level: 0 for level in AlertLevel}


# ==================== 预定义告警码 ====================

class AlertCodes:
    """常用的告警码，统一管理防止散落"""

    # --- CodeFixer ---
    TOOL_FAIL = "TOOL_FAIL"           # 工具调用失败
    COMPILE_FAIL = "COMPILE_FAIL"       # 编译失败
    TEST_FAIL = "TEST_FAIL"             # 测试失败
    MODEL_TIMEOUT = "MODEL_TIMEOUT"     # 模型调用超时
    NO_CODE_GENERATED = "NO_CODE"        # 未生成代码

    # --- CycleDetector ---
    LOOP_DETECTED = "LOOP_001"           # 检测到循环
    STUCK_DETECTED = "LOOP_002"          # 陷入停滞
    QUALITY_STAGNATE = "LOOP_003"        # 质量分停滞

    # --- Orchestrator ---
    AGENT_CRASH = "AGENT_CRASH"          # Agent 崩溃
    CONTEXT_OVERFLOW = "CTX_OVERFLOW"    # 上下文溢出
    RESOURCE_EXHAUSTED = "RESOURCE_EXHAUST"  # 资源耗尽


# ==================== 集成到 CodeFixer 的示例 ====================

class AlertMixin:
    """
    混入类：给 CodeFixer 等组件添加告警能力

    使用方式：
        class MyCodeFixer(AlertMixin):
            def __init__(self):
                self.alerts = AlertManager()
                self.alerts.register_default_handlers()
    """

    alerts: AlertManager

    def _alert_tool_fail(self, tool: str, round_num: int, error: str):
        self.alerts.warn(
            source="CodeFixer",
            code=AlertCodes.TOOL_FAIL,
            message=f"工具 {tool} 在 round {round_num} 失败: {error}",
            tool=tool,
            round=round_num,
        )

    def _alert_loop_detected(self, dimension: str, count: int):
        self.alerts.error(
            source="CycleDetector",
            code=AlertCodes.LOOP_DETECTED,
            message=f"检测到 {dimension} 维循环，已连续 {count} 次",
            dimension=dimension,
            count=count,
        )

    def _alert_stuck(self, reason: str):
        self.alerts.error(
            source="CycleDetector",
            code=AlertCodes.STUCK_DETECTED,
            message=f"陷入停滞: {reason}",
        )

    def _alert_critical(self, code: str, message: str, **ctx):
        self.alerts.crit(
            source="System",
            code=code,
            message=message,
            **ctx,
        )
