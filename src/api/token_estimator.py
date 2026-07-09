"""
Pre-call Token Estimator — 模型 Token 预算预估算与决策
================================================================================

为 LLM 调用前的 Token 预估提供能力：
  - 优先使用 `tiktoken`（`tiktoken.encoding_for_model`）按模型精确计数；
    若 `tiktoken` 不可用或模型无已知 encoding，则降级为 `len(text)//4` 粗估。
  - 注册模型表：默认包含本项目可能用到的 gpt-4o / gpt-4o-mini / claude-3-* /
    gemini-1.5-* / qwen2.5-coder / deepseek-coder 等。claude/gemini 等使用
    `cl100k_base` 作为 tiktoken 兜底 encoding。
  - 提供 `estimate(model, messages, tools, system_prompt)` 估算 Token，
    返回 `TokenEstimate(prompt_tokens, tool_tokens, total_tokens, max_context,
    usage_percent, will_overflow)`。
  - 提供 `check_budget(estimate, threshold=0.8)` 三档决策：
        usage < 80%           → proceed
        80% ≤ usage < 100%    → compress（WARNING，不阻断）
        usage ≥ 100%          → reject
  - 提供 `count_text(text, model)` 单文本便捷方法。

线程安全：所有修改内部表的操作都通过 `threading.Lock` 保护。
降级行为：`tiktoken` ImportError 时整体降级到 `len(text)//4`，不影响模块加载。
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("token_estimator")

# ==================== 可选依赖：tiktoken ====================

try:
    import tiktoken  # type: ignore

    _TIKTOKEN_AVAILABLE = True
    _TIKTOKEN_IMPORT_ERROR: Optional[Exception] = None
except Exception as _exc:  # ImportError 或其他平台错误都不阻断模块加载
    tiktoken = None  # type: ignore
    _TIKTOKEN_AVAILABLE = False
    _TIKTOKEN_IMPORT_ERROR = _exc
    logger.warning(
        "[TokenEstimator] tiktoken 不可用（%s），降级到 len(text)//4 粗估",
        _exc,
    )


# ==================== 默认模型注册表 ====================

# 默认注册的模型（name, encoding_name, max_context）。
# encoding_name 为 None 表示模型未注册或使用 tiktoken 默认 fallback。
_DEFAULT_ENCODING_FALLBACK = "cl100k_base"

# 估算每条 OpenAI 风格消息的固定 overhead。
# 参考 OpenAI 官方 cookbook：`tokens_per_message = 4`，name 字段若存在则再额外计 1 token 减 1。
_MSG_OVERHEAD_PER_MESSAGE = 4
_MSG_NAME_OVERHEAD = 1

# tool 定义的固定 overhead（OpenAI cookbook）。
_TOOLS_OVERHEAD = 8  # 工具列表整体封装约 8 token
_TOOL_OVERHEAD_PER_TOOL = 4  # 每个工具 ~4 token 调度


# ==================== Data classes ====================


@dataclass
class TokenEstimate:
    """单次调用的 Token 预算估算结果。"""

    prompt_tokens: int = 0
    tool_tokens: int = 0
    total_tokens: int = 0
    max_context: int = 0
    usage_percent: float = 0.0
    will_overflow: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "tool_tokens": self.tool_tokens,
            "total_tokens": self.total_tokens,
            "max_context": self.max_context,
            "usage_percent": round(self.usage_percent, 4),
            "will_overflow": self.will_overflow,
        }


@dataclass
class Decision:
    """check_budget 返回的预算决策。"""

    allow: bool
    action: str  # "proceed" | "compress" | "reject"
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {"allow": self.allow, "action": self.action, "reason": self.reason}


@dataclass
class _ModelSpec:
    """模型注册表内部条目。"""

    name: str
    encoding_name: Optional[str]
    max_context: int
    _encoding: Any = None  # 懒加载 tiktoken 编码


# ==================== Token Estimator ====================


class TokenEstimator:
    """线程安全的 Token 预估器。

    用法：
        est = TokenEstimator()
        est.estimate("gpt-4o", messages=[{"role": "user", "content": "hi"}])
        est.check_budget(estimate)
    """

    def __init__(self, default_max_context: int = 8192) -> None:
        self._lock = threading.Lock()
        self._models: Dict[str, _ModelSpec] = {}
        self._default_max_context = default_max_context
        # 编码缓存（encoding_name -> Encoding 对象），避免重复构造
        self._encoding_cache: Dict[str, Any] = {}
        self._tried_encoding_names: set = set()
        self._register_default_models()

    # ---------- 模型注册 ----------

    def _register_default_models(self) -> None:
        """默认注册一组项目可能用到的模型。

        包含 GPT-4o / GPT-4o-mini / Claude 3.x / Gemini 1.5.x /
        Qwen2.5-Coder / DeepSeek-Coder 等。
        Claude / Gemini 没有官方 tiktoken encoding，统一使用 cl100k_base 兜底。
        """
        defaults: List[Tuple[str, Optional[str], int]] = [
            # OpenAI
            ("gpt-4o", "o200k_base", 128_000),
            ("gpt-4o-mini", "o200k_base", 128_000),
            ("gpt-4-turbo", "cl100k_base", 128_000),
            ("gpt-4", "cl100k_base", 8_192),
            ("gpt-3.5-turbo", "cl100k_base", 16_385),
            ("o1", "o200k_base", 200_000),
            ("o1-mini", "o200k_base", 128_000),
            # Anthropic Claude 3 系列（tiktoken 兜底用 cl100k_base）
            ("claude-3-opus", _DEFAULT_ENCODING_FALLBACK, 200_000),
            ("claude-3-sonnet", _DEFAULT_ENCODING_FALLBACK, 200_000),
            ("claude-3-haiku", _DEFAULT_ENCODING_FALLBACK, 200_000),
            ("claude-3-5-sonnet", _DEFAULT_ENCODING_FALLBACK, 200_000),
            ("claude-3-5-haiku", _DEFAULT_ENCODING_FALLBACK, 200_000),
            # Google Gemini 1.5（tiktoken 兜底）
            ("gemini-1.5-pro", _DEFAULT_ENCODING_FALLBACK, 1_000_000),
            ("gemini-1.5-flash", _DEFAULT_ENCODING_FALLBACK, 1_000_000),
            ("gemini-1.5-flash-8b", _DEFAULT_ENCODING_FALLBACK, 1_000_000),
            # Qwen / DeepSeek
            ("qwen2.5-coder", _DEFAULT_ENCODING_FALLBACK, 32_768),
            ("qwen2.5-coder-7b", _DEFAULT_ENCODING_FALLBACK, 32_768),
            ("qwen2.5-coder-14b", _DEFAULT_ENCODING_FALLBACK, 32_768),
            ("qwen2.5-coder-32b", _DEFAULT_ENCODING_FALLBACK, 32_768),
            ("Qwen/Qwen2.5-Coder-1.5B-Instruct", _DEFAULT_ENCODING_FALLBACK, 32_768),
            ("Qwen/Qwen2.5-Coder-7B-Instruct", _DEFAULT_ENCODING_FALLBACK, 32_768),
            ("deepseek-coder", _DEFAULT_ENCODING_FALLBACK, 32_768),
            ("deepseek-coder-6.7b", _DEFAULT_ENCODING_FALLBACK, 32_768),
            ("deepseek-coder-33b", _DEFAULT_ENCODING_FALLBACK, 32_768),
            ("deepseek-chat", _DEFAULT_ENCODING_FALLBACK, 32_768),
            ("deepseek-reasoner", _DEFAULT_ENCODING_FALLBACK, 32_768),
            # Ollama 常见别名（兜底）
            ("llama3", _DEFAULT_ENCODING_FALLBACK, 8_192),
            ("mistral", _DEFAULT_ENCODING_FALLBACK, 8_192),
            ("codellama", _DEFAULT_ENCODING_FALLBACK, 16_384),
        ]
        for name, encoding_name, max_context in defaults:
            self.register_model(name, encoding_name, max_context)

    def register_model(
        self,
        name: str,
        encoding_name: Optional[str],
        max_context: int,
    ) -> None:
        """注册（或覆盖）一个模型的 encoding 与上下文窗口。

        参数：
            name: 模型名。
            encoding_name: tiktoken encoding 名（如 "cl100k_base"、"o200k_base"），
                或 `None` 表示该模型未启用精确计数（只能用粗估）。
            max_context: 模型最大上下文 token 数。
        """
        with self._lock:
            self._models[name] = _ModelSpec(
                name=name,
                encoding_name=encoding_name,
                max_context=max_context,
            )
            logger.info(
                "[TokenEstimator] 注册模型 %s (encoding=%s, max_context=%d)",
                name,
                encoding_name,
                max_context,
            )

    def unregister_model(self, name: str) -> None:
        with self._lock:
            self._models.pop(name, None)

    def known_models(self) -> List[str]:
        with self._lock:
            return list(self._models.keys())

    # ---------- 编码懒加载 ----------

    def _get_encoding(self, spec: _ModelSpec) -> Any:
        """懒加载 tiktoken Encoding；不可用则返回 None。

        线程安全：所有缓存读写都在 self._lock 内。
        """
        if not _TIKTOKEN_AVAILABLE:
            return None
        if spec.encoding_name is None:
            return None
        if spec._encoding is not None:
            return spec._encoding
        with self._lock:
            # 双检
            if spec._encoding is not None:
                return spec._encoding
            cached = self._encoding_cache.get(spec.encoding_name or "")
            if cached is not None:
                spec._encoding = cached
                return cached
            try:
                # 先尝试 encoding_for_model，再尝试 get_encoding
                enc = None
                try:
                    enc = tiktoken.encoding_for_model(spec.name)
                except Exception:
                    enc = None
                if enc is None and spec.encoding_name:
                    enc = tiktoken.get_encoding(spec.encoding_name)
                self._encoding_cache[spec.encoding_name or ""] = enc
                spec._encoding = enc
                return enc
            except Exception as exc:
                logger.debug(
                    "[TokenEstimator] 无法加载 encoding %s for %s: %s",
                    spec.encoding_name,
                    spec.name,
                    exc,
                )
                spec._encoding = None
                return None

    # ---------- 核心计数 ----------

    def count_text(self, text: str, model: str) -> int:
        """对单段文本做 Token 计数。

        优先用 tiktoken，模型未注册 / encoding 不可用时降级 `len(text)//4`。
        """
        if not text:
            return 0
        with self._lock:
            spec = self._models.get(model)
        if spec is None:
            return self._coarse_count(text)
        enc = self._get_encoding(spec)
        if enc is None:
            return self._coarse_count(text)
        try:
            return len(enc.encode(text))
        except Exception as exc:
            logger.debug(
                "[TokenEstimator] tiktoken encode 失败 for %s: %s，"
                "降级粗估",
                model,
                exc,
            )
            return self._coarse_count(text)

    @staticmethod
    def _coarse_count(text: str) -> int:
        """兜底粗估：`len(text)//4`，但保证至少 1。"""
        if not text:
            return 0
        return max(1, len(text) // 4)

    def _coerce_content(self, content: Any) -> str:
        """把 message.content（可能是 str 或 list[dict]）拍平为文本。"""
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: List[str] = []
            for part in content:
                if isinstance(part, dict):
                    text = part.get("text")
                    if isinstance(text, str):
                        parts.append(text)
                    elif text is not None:
                        parts.append(str(text))
                elif isinstance(part, str):
                    parts.append(part)
                else:
                    parts.append(str(part))
            return "".join(parts)
        return str(content)

    def _count_message(self, msg: Dict[str, Any], spec: _ModelSpec) -> int:
        """按 OpenAI 官方规则计算单条 message 的 token 数。"""
        if not isinstance(msg, dict):
            return 0
        tokens = _MSG_OVERHEAD_PER_MESSAGE

        # role + content
        role = msg.get("role")
        if isinstance(role, str):
            tokens += self.count_text(role, spec.name)

        content_text = self._coerce_content(msg.get("content"))
        if content_text:
            tokens += self.count_text(content_text, spec.name)

        # name 字段：若存在则 -1 token（name 替代 role 的位置）
        name = msg.get("name")
        if isinstance(name, str) and name:
            tokens += self.count_text(name, spec.name)
            tokens += _MSG_NAME_OVERHEAD  # 1 token overhead

        # tool_calls 的 function name / arguments 也按 OpenAI 习惯纳入
        tool_calls = msg.get("tool_calls")
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                if isinstance(fn, dict):
                    fn_name = fn.get("name")
                    fn_args = fn.get("arguments")
                    if isinstance(fn_name, str):
                        tokens += self.count_text(fn_name, spec.name)
                    if fn_args is not None:
                        if isinstance(fn_args, str):
                            tokens += self.count_text(fn_args, spec.name)
                        else:
                            try:
                                tokens += self.count_text(
                                    json.dumps(fn_args, ensure_ascii=False),
                                    spec.name,
                                )
                            except Exception:
                                tokens += self.count_text(str(fn_args), spec.name)

        return tokens

    def _count_tools(self, tools: Optional[List[Dict[str, Any]]], spec: _ModelSpec) -> int:
        """估算 tools schema 的 token 数。

        按 OpenAI cookbook 规则：tools 列表整体 ~8 token，每个工具 ~4 token 调度，
        加上 type/function/name/description/parameters 文本的精确计数。
        """
        if not tools:
            return 0
        tokens = _TOOLS_OVERHEAD
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            tokens += _TOOL_OVERHEAD_PER_TOOL
            # 顶层 type 字段
            t_type = tool.get("type")
            if isinstance(t_type, str):
                tokens += self.count_text(t_type, spec.name)
            # function 子对象
            fn = tool.get("function")
            if isinstance(fn, dict):
                fn_type = fn.get("type")
                if isinstance(fn_type, str):
                    tokens += self.count_text(fn_type, spec.name)
                fn_name = fn.get("name")
                if isinstance(fn_name, str):
                    tokens += self.count_text(fn_name, spec.name)
                desc = fn.get("description")
                if isinstance(desc, str):
                    tokens += self.count_text(desc, spec.name)
                params = fn.get("parameters")
                if params is not None:
                    try:
                        params_str = (
                            json.dumps(params, ensure_ascii=False)
                            if not isinstance(params, str)
                            else params
                        )
                    except Exception:
                        params_str = str(params)
                    tokens += self.count_text(params_str, spec.name)
            else:
                # 兜底：把整个 tool JSON 化估算
                try:
                    tokens += self.count_text(
                        json.dumps(tool, ensure_ascii=False),
                        spec.name,
                    )
                except Exception:
                    pass
        return tokens

    # ---------- 对外 API ----------

    def estimate(
        self,
        model: str,
        messages: Optional[Iterable[Dict[str, Any]]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        system_prompt: str = "",
    ) -> TokenEstimate:
        """对一次 LLM 调用做 Token 预算估算。"""
        with self._lock:
            spec = self._models.get(model)

        if spec is None:
            # 未注册模型：使用默认 max_context，且所有计数走粗估
            max_context = self._default_max_context
            prompt_tokens = 0
            if system_prompt:
                prompt_tokens += self._coarse_count(system_prompt)
            for msg in messages or []:
                content_text = self._coerce_content(msg.get("content") if isinstance(msg, dict) else None)
                prompt_tokens += _MSG_OVERHEAD_PER_MESSAGE
                if isinstance(msg, dict):
                    role = msg.get("role")
                    if isinstance(role, str):
                        prompt_tokens += self._coarse_count(role)
                    if content_text:
                        prompt_tokens += self._coarse_count(content_text)
                    name = msg.get("name")
                    if isinstance(name, str) and name:
                        prompt_tokens += self._coarse_count(name)
                        prompt_tokens += _MSG_NAME_OVERHEAD
            tool_tokens = 0
            if tools:
                # 粗估工具 token
                try:
                    tool_tokens = self._coarse_count(
                        json.dumps(list(tools), ensure_ascii=False)
                    )
                except Exception:
                    tool_tokens = self._coarse_count(str(tools))
        else:
            max_context = spec.max_context
            prompt_tokens = 0
            if system_prompt:
                prompt_tokens += self.count_text(system_prompt, model)
            for msg in messages or []:
                if isinstance(msg, dict):
                    prompt_tokens += self._count_message(msg, spec)
                else:
                    # 非 dict 消息：当作字符串处理
                    prompt_tokens += _MSG_OVERHEAD_PER_MESSAGE
                    prompt_tokens += self.count_text(str(msg), model)
            tool_tokens = self._count_tools(tools, spec)

        total = prompt_tokens + tool_tokens
        usage = (total / max_context) if max_context > 0 else 1.0
        return TokenEstimate(
            prompt_tokens=prompt_tokens,
            tool_tokens=tool_tokens,
            total_tokens=total,
            max_context=max_context,
            usage_percent=usage,
            will_overflow=total > max_context,
        )

    def check_budget(
        self,
        estimate: TokenEstimate,
        threshold: float = 0.8,
    ) -> Decision:
        """根据 usage_percent 给出三档预算决策。

        规则：
            usage < threshold            → proceed
            threshold ≤ usage < 100%     → compress（不阻断，提示上层做摘要压缩）
            usage ≥ 100%                 → reject
        """
        usage = estimate.usage_percent
        if usage >= 1.0:
            return Decision(
                allow=False,
                action="reject",
                reason=(
                    f"Token 预算超限：usage={usage:.2%} ≥ 100%，"
                    f"total={estimate.total_tokens} > max_context={estimate.max_context}"
                ),
            )
        if usage >= threshold:
            return Decision(
                allow=True,
                action="compress",
                reason=(
                    f"Token 预算紧张：usage={usage:.2%} ≥ {threshold:.0%}，"
                    f"建议上层做摘要压缩（total={estimate.total_tokens}, "
                    f"max={estimate.max_context}）"
                ),
            )
        return Decision(
            allow=True,
            action="proceed",
            reason=(
                f"Token 预算充足：usage={usage:.2%} < {threshold:.0%}"
            ),
        )


# ==================== 模块级便捷函数 ====================

_default_estimator: Optional[TokenEstimator] = None
_default_lock = threading.Lock()


def get_default_estimator() -> TokenEstimator:
    """获取（或懒创建）全局默认 estimator。线程安全。"""
    global _default_estimator
    if _default_estimator is not None:
        return _default_estimator
    with _default_lock:
        if _default_estimator is None:
            _default_estimator = TokenEstimator()
        return _default_estimator


def reset_default_estimator() -> None:
    """重置全局默认 estimator（仅用于测试）。"""
    global _default_estimator
    with _default_lock:
        _default_estimator = None