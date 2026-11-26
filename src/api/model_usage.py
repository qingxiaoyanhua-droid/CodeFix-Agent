"""Privacy-safe per-call model usage records for local inference adapters."""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path
from threading import Lock
from typing import Any, Optional

logger = logging.getLogger(__name__)
_WRITE_LOCK = Lock()


def _usage_path() -> Path:
    return Path(os.environ.get("MODEL_USAGE_LOG_PATH", "runs/model_usage.jsonl"))


def transformers_usage(*, model: str, prompt_tokens: int, output_sequence_tokens: int,
                       generation_ms: float, max_new_tokens: int) -> dict[str, Any]:
    """Exact decoder-only generation counts from input/output token IDs."""
    completion_tokens = max(0, output_sequence_tokens - prompt_tokens)
    return {
        "model": model, "provider": "transformers",
        "prompt_tokens": int(prompt_tokens), "completion_tokens": int(completion_tokens),
        "total_tokens": int(prompt_tokens + completion_tokens),
        "usage_source": "token_ids", "estimated": False,
        "generation_ms": round(generation_ms, 3), "ttft_ms": None,
        "max_new_tokens": int(max_new_tokens),
    }


def ollama_usage(payload: dict[str, Any], *, model: str, generation_ms: float,
                 max_new_tokens: int) -> dict[str, Any]:
    """Exact counts from Ollama's final non-streaming /api/chat response."""
    prompt_tokens = payload.get("prompt_eval_count")
    completion_tokens = payload.get("eval_count")
    exact = isinstance(prompt_tokens, int) and isinstance(completion_tokens, int)
    return {
        "model": model, "provider": "ollama",
        "prompt_tokens": prompt_tokens if exact else None,
        "completion_tokens": completion_tokens if exact else None,
        "total_tokens": prompt_tokens + completion_tokens if exact else None,
        "usage_source": "ollama_server" if exact else "unavailable",
        "estimated": False, "generation_ms": round(generation_ms, 3), "ttft_ms": None,
        "max_new_tokens": int(max_new_tokens),
        "load_duration_ns": payload.get("load_duration"),
        "prompt_eval_duration_ns": payload.get("prompt_eval_duration"),
        "eval_duration_ns": payload.get("eval_duration"),
    }


def record_usage(usage: dict[str, Any], *, status: str = "completed",
                 error_type: Optional[str] = None, task_id: str = "",
                 attempt_id: str = "", role: str = "") -> dict[str, Any]:
    """Append one metadata-only JSONL record; prompts and outputs are excluded."""
    record = {
        "timestamp_ms": int(time.time() * 1000), "call_id": uuid.uuid4().hex,
        "task_id": task_id, "attempt_id": attempt_id, "role": role,
        "status": status, "error_type": error_type, **usage,
    }
    path = _usage_path()
    try:
        with _WRITE_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    except OSError as exc:
        logger.warning("Unable to append model usage record to %s: %s", path, exc)
    return record
