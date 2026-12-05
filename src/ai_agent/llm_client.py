"""
LLM 供應商抽象層
================

FinancialAnalystAgent 只需要「給提示詞、拿回文字」這一個能力，因此把模型呼叫
集中在這裡，讓同一套 MCP 工具編排可以切換推理引擎：

- ``anthropic``：Claude（預設，維持既有行為）
- ``xai``（別名 ``grok``）：xAI Grok，走 OpenAI 相容的 Chat Completions API

切換方式（環境變數）::

    LLM_PROVIDER=xai
    XAI_API_KEY=...
    XAI_MODEL=grok-4.7                 # 選填
    XAI_BASE_URL=https://api.x.ai/v1   # 選填
    XAI_REASONING_EFFORT=low           # 選填：low / medium / high

安全性：錯誤訊息只含 HTTP 狀態碼與供應商名稱，不含 API 金鑰、提示詞或回應原文。
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Mapping, Optional, Protocol

import httpx

DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-4-20250514"
DEFAULT_XAI_MODEL = "grok-4.7"
DEFAULT_XAI_BASE_URL = "https://api.x.ai/v1"
DEFAULT_TIMEOUT_SECONDS = 120.0

PROVIDER_ALIASES = {
    "anthropic": "anthropic",
    "claude": "anthropic",
    "xai": "xai",
    "grok": "xai",
}


class LLMError(RuntimeError):
    """LLM 呼叫失敗（訊息不含金鑰或提示詞內容）"""


class LLMConfigError(ValueError):
    """LLM 設定錯誤（例如缺少 API 金鑰或未知的供應商）"""


class LLMClient(Protocol):
    provider: str
    model: str

    async def complete(self, prompt: str, *, max_tokens: int, system: Optional[str] = None) -> str:
        ...


class AnthropicClient:
    """Claude（Anthropic Messages API）"""

    provider = "anthropic"

    def __init__(self, api_key: Optional[str], model: str = DEFAULT_ANTHROPIC_MODEL, client: Any = None):
        if client is None:
            import anthropic  # 延遲匯入：只用 Grok 時不需要初始化 Anthropic SDK

            client = anthropic.AsyncAnthropic(api_key=api_key)
        self._client = client
        self.model = model

    async def complete(self, prompt: str, *, max_tokens: int, system: Optional[str] = None) -> str:
        kwargs: Dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            kwargs["system"] = system
        response = await self._client.messages.create(**kwargs)
        return response.content[0].text


class XAIClient:
    """xAI Grok（OpenAI 相容 Chat Completions：POST {base_url}/chat/completions）"""

    provider = "xai"

    def __init__(
        self,
        api_key: Optional[str],
        model: str = DEFAULT_XAI_MODEL,
        base_url: str = DEFAULT_XAI_BASE_URL,
        reasoning_effort: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        if not api_key:
            raise LLMConfigError("XAI_API_KEY is required when LLM_PROVIDER=xai")
        self._api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.reasoning_effort = reasoning_effort or None
        self.timeout = timeout
        self._transport = transport

    def __repr__(self) -> str:  # 避免金鑰出現在除錯輸出
        return f"XAIClient(model={self.model!r}, base_url={self.base_url!r})"

    async def complete(self, prompt: str, *, max_tokens: int, system: Optional[str] = None) -> str:
        messages: List[Dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        payload: Dict[str, Any] = {"model": self.model, "messages": messages, "max_tokens": max_tokens}
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort

        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self._transport) as http:
                response = await http.post(f"{self.base_url}/chat/completions", json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise LLMError(f"xAI request failed: {type(exc).__name__}") from None

        if response.status_code >= 400:
            raise LLMError(f"xAI API returned HTTP {response.status_code}")

        try:
            data = response.json()
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise LLMError("xAI API returned an unexpected response shape") from None
        if not isinstance(content, str):
            raise LLMError("xAI API returned non-text content")
        return content


def normalize_provider(name: Optional[str]) -> str:
    key = (name or "anthropic").strip().lower()
    if key not in PROVIDER_ALIASES:
        raise LLMConfigError(f"Unknown LLM_PROVIDER: {name!r} (use 'anthropic' or 'xai')")
    return PROVIDER_ALIASES[key]


def build_llm_client(env: Optional[Mapping[str, str]] = None) -> LLMClient:
    """依環境變數建立 LLM client；未設定 LLM_PROVIDER 時維持 Claude。"""
    if env is None:
        env = os.environ
    provider = normalize_provider(env.get("LLM_PROVIDER"))
    if provider == "xai":
        return XAIClient(
            api_key=env.get("XAI_API_KEY"),
            model=env.get("XAI_MODEL") or DEFAULT_XAI_MODEL,
            base_url=env.get("XAI_BASE_URL") or DEFAULT_XAI_BASE_URL,
            reasoning_effort=env.get("XAI_REASONING_EFFORT") or None,
        )
    return AnthropicClient(
        api_key=env.get("ANTHROPIC_API_KEY"),
        model=env.get("ANTHROPIC_MODEL") or DEFAULT_ANTHROPIC_MODEL,
    )
