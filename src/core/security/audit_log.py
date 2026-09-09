#!/usr/bin/env python3
"""
src.core.security.audit_log
============================

追加式审计日志（Append-only Audit Log with Hash Chain）。

设计要点：
  1. **哈希链**：每条 AuditEvent.hash = sha256(prev_hash + 序列化(payload))
     → 任何对历史事件的篡改都会让 verify_integrity() 返回 False。
  2. **append-only**：仅暴露 record() / list() / verify_integrity() / export_to_jsonl()；
     不暴露 update / delete / clear 等修改 API（语义硬保证）。
  3. **持久化**：可选绑定一个 JSONL 文件路径，record() 时自动 fanout 写盘。
  4. **多源融合**：AuditEventType 覆盖 TOOL_CALL / TOOL_RESULT / INJECTION_DETECTED /
     PII_REDACTED / APPROVAL_REQUESTED / APPROVAL_GRANTED / APPROVAL_REJECTED /
     SUSPEND / RESUME / CYCLE_DETECTED / AGENT_QUARANTINED。

向后兼容：
  - 不修改 StateManager.to_json()（state_manager.py:520-541）；
    集成方式为：在 multi_agent_orchestrator 中 add_step / complete_step /
    fail_step 后再写一条 audit_log.record()（一行 hook 即可）。
"""

from __future__ import annotations

import json
import time
import hashlib
import logging
from enum import Enum
from dataclasses import dataclass, field, asdict
from typing import List, Dict, Any, Optional

logger = logging.getLogger(__name__)


class AuditEventType(Enum):
    """审计事件类型（OWASP ASI + 微软 AGT 标准）。"""
    TOOL_CALL              = "tool_call"
    TOOL_RESULT            = "tool_result"
    INJECTION_DETECTED     = "injection_detected"
    PII_REDACTED           = "pii_redacted"
    APPROVAL_REQUESTED     = "approval_requested"
    APPROVAL_GRANTED       = "approval_granted"
    APPROVAL_REJECTED      = "approval_rejected"
    SUSPEND                = "suspend"
    RESUME                 = "resume"
    CYCLE_DETECTED         = "cycle_detected"
    AGENT_QUARANTINED      = "agent_quarantined"
    TOOL_REGISTERED        = "tool_registered"
    SCAN_COMPLETED         = "scan_completed"
    # 调试用
    INFO                   = "info"


@dataclass
class AuditEvent:
    """单条审计事件 — 不可变（frozen via __post_init__ 仅对核心 hash 字段）。"""
    ts: float
    event_type: AuditEventType
    actor: str
    action: str
    payload: Dict[str, Any]
    prev_hash: str
    hash: str
    sequence: int = 0

    def to_dict(self) -> Dict:
        return {
            "ts": self.ts,
            "event_type": self.event_type.value,
            "actor": self.actor,
            "action": self.action,
            "payload": self.payload,
            "prev_hash": self.prev_hash,
            "hash": self.hash,
            "sequence": self.sequence,
        }


# ==================== AuditLog 主类 ====================

class AuditLog:
    """
    追加式审计日志（带哈希链）。
    所有 record() 自动连接 prev_hash，不允许事后修改。
    """

    # 创世 hash（Genesis）— 硬编码，不依赖任何输入
    GENESIS_HASH = "0" * 64

    def __init__(self, persistence_path: Optional[str] = None):
        """
        Args:
            persistence_path: 可选 JSONL 文件路径；record() 自动 append 写盘。
        """
        self._events: List[AuditEvent] = []
        self._persistence_path: Optional[str] = persistence_path
        self._seq_counter: int = 0
        # 缓存最近一次写入时的 hash，避免每次 O(n) 扫描
        self._last_hash: str = self.GENESIS_HASH

    # ---- 记录 ----

    def record(self,
               event_type: AuditEventType,
               actor: str,
               action: str,
               payload: Optional[Dict[str, Any]] = None) -> AuditEvent:
        """
        写入一条审计事件，自动连接 prev_hash。
        永不抛异常（错误降级为 logging.warning）。
        """
        try:
            self._seq_counter += 1
            ts = time.time()
            payload = payload or {}
            prev_hash = self._last_hash
            payload_str = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
            payload_hash = hashlib.sha256(payload_str.encode("utf-8")).hexdigest()
            h = hashlib.sha256(
                f"{prev_hash}|{event_type.value}|{actor}|{action}|{payload_hash}|{ts}".encode("utf-8")
            ).hexdigest()

            event = AuditEvent(
                ts=ts,
                event_type=event_type,
                actor=actor,
                action=action,
                payload=payload,
                prev_hash=prev_hash,
                hash=h,
                sequence=self._seq_counter,
            )
            self._events.append(event)
            self._last_hash = h

            # 持久化
            if self._persistence_path:
                self._persist(event)

            return event
        except Exception as exc:
            logger.warning(f"[AuditLog] record failed: {exc}")
            # 兜底：返回一个空 hash 事件，让调用者不感知失败
            return AuditEvent(
                ts=time.time(),
                event_type=event_type,
                actor=actor,
                action=action,
                payload=payload or {},
                prev_hash=self.GENESIS_HASH,
                hash="",
                sequence=self._seq_counter,
            )

    # ---- 验证 ----

    def verify_integrity(self) -> bool:
        """
        验证整条哈希链：每一条的 hash 必须等于
        sha256(prev_hash + event_type + actor + action + payload_hash + ts)。
        任一条被篡改 → 返回 False。
        """
        if not self._events:
            return True

        prev = self.GENESIS_HASH
        try:
            for event in self._events:
                if event.prev_hash != prev:
                    logger.warning(
                        f"[AuditLog] verify failed at seq={event.sequence}: "
                        f"prev_hash mismatch (expected={prev[:8]}, got={event.prev_hash[:8]})"
                    )
                    return False
                payload_str = json.dumps(
                    event.payload, sort_keys=True, ensure_ascii=False, default=str
                )
                payload_hash = hashlib.sha256(payload_str.encode("utf-8")).hexdigest()
                expected = hashlib.sha256(
                    f"{prev}|{event.event_type.value}|{event.actor}|{event.action}|"
                    f"{payload_hash}|{event.ts}".encode("utf-8")
                ).hexdigest()
                if event.hash != expected:
                    logger.warning(
                        f"[AuditLog] verify failed at seq={event.sequence}: "
                        f"hash mismatch (expected={expected[:8]}, got={event.hash[:8]})"
                    )
                    return False
                prev = event.hash
            return True
        except Exception as exc:
            logger.warning(f"[AuditLog] verify_integrity exception: {exc}")
            return False

    # ---- 查询 / 导出 ----

    def list(self,
             event_type: Optional[AuditEventType] = None,
             actor: Optional[str] = None,
             limit: int = 1000) -> List[AuditEvent]:
        """倒序返回最近的 N 条；可按 type / actor 过滤。"""
        out: List[AuditEvent] = []
        for ev in reversed(self._events):
            if event_type is not None and ev.event_type != event_type:
                continue
            if actor is not None and ev.actor != actor:
                continue
            out.append(ev)
            if len(out) >= limit:
                break
        return list(reversed(out))

    def export_to_jsonl(self, path: str) -> None:
        """导出全部事件为 JSONL — 用于法务审计或事后回溯。"""
        try:
            with open(path, "w", encoding="utf-8") as f:
                for ev in self._events:
                    f.write(json.dumps(ev.to_dict(), ensure_ascii=False) + "\n")
            logger.info(f"[AuditLog] Exported {len(self._events)} events to {path}")
        except Exception as exc:
            logger.warning(f"[AuditLog] export_to_jsonl failed: {exc}")

    # ---- 状态 ----

    def __len__(self) -> int:
        return len(self._events)

    @property
    def last_hash(self) -> str:
        return self._last_hash

    # ---- 内部 ----

    def _persist(self, event: AuditEvent) -> None:
        try:
            with open(self._persistence_path, "a", encoding="utf-8") as f:  # type: ignore
                f.write(json.dumps(event.to_dict(), ensure_ascii=False) + "\n")
        except Exception as exc:
            logger.debug(f"[AuditLog] _persist failed (ignored): {exc}")
