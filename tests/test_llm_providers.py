"""
LLM 供應商切換測試（Claude / xAI Grok）：全部使用假傳輸層，不連網、不需要真實金鑰。
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from src.ai_agent import llm_client as llm
from src.ai_agent.agent import FinancialAnalystAgent, TaskType
from src.api.endpoints import agent as agent_api

FAKE_KEY = "xai-test-key-DO-NOT-LEAK"


def _xai_transport(captured, status=200, body=None):
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if body is not None:
            return httpx.Response(status, json=body)
        return httpx.Response(
            status,
            json={"choices": [{"message": {"role": "assistant", "content": "valuation"}}]},
        )

    return httpx.MockTransport(handler)


def test_xai_client_sends_openai_compatible_chat_request():
    captured = []
    client = llm.XAIClient(
        api_key=FAKE_KEY,
        model="grok-4.7",
        reasoning_effort="low",
        transport=_xai_transport(captured),
    )

    text = asyncio.run(client.complete("台積電值多少？", max_tokens=50, system="你是財務分析師"))

    assert text == "valuation"
    req = captured[0]
    assert str(req.url) == "https://api.x.ai/v1/chat/completions"
    assert req.headers["Authorization"] == f"Bearer {FAKE_KEY}"
    payload = json.loads(req.content)
    assert payload["model"] == "grok-4.7"
    assert payload["max_tokens"] == 50
    assert payload["reasoning_effort"] == "low"
    assert payload["messages"] == [
        {"role": "system", "content": "你是財務分析師"},
        {"role": "user", "content": "台積電值多少？"},
    ]


def test_xai_client_omits_optional_fields_when_unset():
    captured = []
    client = llm.XAIClient(api_key=FAKE_KEY, transport=_xai_transport(captured))
    asyncio.run(client.complete("q", max_tokens=10))
    payload = json.loads(captured[0].content)
    assert "reasoning_effort" not in payload
    assert payload["messages"] == [{"role": "user", "content": "q"}]
    assert payload["model"] == llm.DEFAULT_XAI_MODEL


@pytest.mark.parametrize(
    "status,body",
    [
        (401, {"error": f"bad key {FAKE_KEY}"}),
        (500, {"error": "internal"}),
        (200, {"unexpected": True}),
    ],
)
def test_xai_errors_do_not_leak_key_or_body(status, body):
    client = llm.XAIClient(api_key=FAKE_KEY, transport=_xai_transport([], status=status, body=body))
    with pytest.raises(llm.LLMError) as exc:
        asyncio.run(client.complete("secret prompt", max_tokens=10))
    message = str(exc.value)
    assert FAKE_KEY not in message
    assert "secret prompt" not in message
    assert FAKE_KEY not in repr(client)


def test_xai_network_error_is_wrapped():
    def boom(request):
        raise httpx.ConnectError("dns failure for " + FAKE_KEY)

    client = llm.XAIClient(api_key=FAKE_KEY, transport=httpx.MockTransport(boom))
    with pytest.raises(llm.LLMError) as exc:
        asyncio.run(client.complete("q", max_tokens=10))
    assert FAKE_KEY not in str(exc.value)


def test_xai_requires_api_key():
    with pytest.raises(llm.LLMConfigError):
        llm.XAIClient(api_key=None)


def test_build_llm_client_defaults_to_claude():
    client = llm.build_llm_client({"ANTHROPIC_API_KEY": "sk-test"})
    assert isinstance(client, llm.AnthropicClient)
    assert client.model == llm.DEFAULT_ANTHROPIC_MODEL


@pytest.mark.parametrize("name", ["xai", "grok", " XAI "])
def test_build_llm_client_selects_grok(name):
    client = llm.build_llm_client(
        {"LLM_PROVIDER": name, "XAI_API_KEY": FAKE_KEY, "XAI_MODEL": "grok-4.7-latest"}
    )
    assert isinstance(client, llm.XAIClient)
    assert client.provider == "xai"
    assert client.model == "grok-4.7-latest"


def test_build_llm_client_rejects_unknown_provider():
    with pytest.raises(llm.LLMConfigError):
        llm.build_llm_client({"LLM_PROVIDER": "something-else"})


def test_anthropic_client_passes_system_prompt():
    fake = MagicMock()

    async def create(**kwargs):
        fake.kwargs = kwargs
        return SimpleNamespace(content=[SimpleNamespace(text="ok")])

    fake.messages.create = create
    client = llm.AnthropicClient(api_key=None, model="claude-test", client=fake)
    assert asyncio.run(client.complete("p", max_tokens=5, system="s")) == "ok"
    assert fake.kwargs["system"] == "s"
    assert fake.kwargs["model"] == "claude-test"


class RecordingLLM:
    provider = "xai"
    model = "grok-4.7"

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    async def complete(self, prompt, *, max_tokens, system=None):
        self.calls.append({"prompt": prompt, "max_tokens": max_tokens, "system": system})
        return self.replies.pop(0)


def _mcp():
    server = MagicMock()
    server.tools = {}
    server.list_tools.return_value = []
    return server


def test_agent_runs_full_pipeline_on_grok():
    plan = json.dumps({"reasoning": "r", "tools": [], "tool_inputs": {}})
    fake_llm = RecordingLLM(["valuation", f"```json\n{plan}\n```", "## 報告"])
    agent = FinancialAnalystAgent(mcp_server=_mcp(), llm_client=fake_llm)

    assert agent.provider == "xai"
    assert agent.model == "grok-4.7"

    result = asyncio.run(agent.analyze(user_query="2330 合理價？", company_id="2330"))

    assert result["task_type"] == TaskType.VALUATION.value
    assert result["final_answer"] == "## 報告"
    assert [c["max_tokens"] for c in fake_llm.calls] == [50, 2000, 4000]
    assert fake_llm.calls[2]["system"] == agent.system_prompt


def test_agent_keeps_legacy_claude_constructor():
    agent = FinancialAnalystAgent(anthropic_api_key="sk-test", mcp_server=_mcp(), model="claude-x")
    assert agent.provider == "anthropic"
    assert agent.model == "claude-x"


def test_endpoint_builds_grok_agent_from_env(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "xai")
    monkeypatch.setenv("XAI_API_KEY", FAKE_KEY)
    monkeypatch.setattr(agent_api, "_agent", None)
    monkeypatch.setattr(agent_api, "_mcp_server", _mcp())
    built = agent_api.get_agent(db=MagicMock())
    assert built.provider == "xai"
    assert isinstance(built.llm, llm.XAIClient)
