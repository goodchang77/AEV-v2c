"""
Agent 規劃階段測試：模型要看得到工具清單，規劃結果要過濾掉不存在的工具與參數。
使用真實的 MCPServer 工具註冊表（不連資料庫）與假的 LLM，不呼叫外部 API。
"""

import asyncio
import json

from src.ai_agent.agent import FinancialAnalystAgent, TaskType
from src.mcp_server.server import MCPServer


class ScriptedLLM:
    provider = "fake"
    model = "fake-model"

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    async def complete(self, prompt, *, max_tokens, system=None):
        self.calls.append({"prompt": prompt, "max_tokens": max_tokens, "system": system})
        return self.replies.pop(0)


def _agent(replies):
    llm = ScriptedLLM(replies)
    return FinancialAnalystAgent(mcp_server=MCPServer(db_session=None), llm_client=llm), llm


def _plan(state_agent, plan_obj, company_id="2330"):
    agent, llm = state_agent
    from src.ai_agent.agent import AgentState

    state = AgentState(task_id="t", task_type=TaskType.COMPANY_ANALYSIS)
    return asyncio.run(agent._plan_task("q", company_id, None, state)), llm


def test_system_prompt_lists_tool_parameters():
    agent, _ = _agent([])
    assert "calculate_financial_ratios" in agent.system_prompt
    assert "company_id(string, 必填)" in agent.system_prompt


def test_planning_call_receives_system_prompt():
    plan = {"reasoning": "r", "tools": ["calculate_financial_ratios"], "tool_inputs": {}}
    result, llm = _plan(_agent([json.dumps(plan)]), plan)
    assert llm.calls[0]["system"] and "calculate_financial_ratios" in llm.calls[0]["system"]
    assert result["tools"] == ["calculate_financial_ratios"]


def test_unknown_tools_and_params_are_dropped_and_company_id_injected():
    plan = {
        "reasoning": "r",
        "tools": ["get_company_profile", "calculate_financial_ratios", "assess_company_risk"],
        "tool_inputs": {
            "get_company_profile": {"company_code": "2330"},
            "calculate_financial_ratios": {"company_code": "2330", "metrics": ["roe"]},
            "assess_company_risk": {"company_code": "2330"},
        },
    }
    result, _ = _plan(_agent([json.dumps(plan)]), plan)
    assert result["tools"] == ["calculate_financial_ratios", "assess_company_risk"]
    assert result["dropped_tools"] == ["get_company_profile"]
    for name in result["tools"]:
        assert result["tool_inputs"][name]["company_id"] == "2330"
        assert "company_code" not in result["tool_inputs"][name]


def test_all_unknown_tools_fall_back_to_default_plan():
    plan = {"reasoning": "r", "tools": ["made_up_tool"], "tool_inputs": {}}
    result, _ = _plan(_agent([json.dumps(plan)]), plan)
    assert result["tools"]
    assert all(name in MCPServer(db_session=None).tools for name in result["tools"])


def test_plan_without_tools_is_respected():
    plan = {"reasoning": "general question", "tools": [], "tool_inputs": {}}
    result, _ = _plan(_agent([json.dumps(plan)]), plan)
    assert result["tools"] == []


def test_explicit_company_id_from_model_is_kept():
    plan = {
        "reasoning": "r",
        "tools": ["calculate_financial_ratios"],
        "tool_inputs": {"calculate_financial_ratios": {"company_id": "2454"}},
    }
    result, _ = _plan(_agent([json.dumps(plan)]), plan)
    assert result["tool_inputs"]["calculate_financial_ratios"]["company_id"] == "2454"


def test_tool_results_with_decimal_and_dates_reach_the_model():
    from datetime import date
    from decimal import Decimal

    from src.ai_agent.agent import AgentState

    agent, llm = _agent(["report"])
    state = AgentState(task_id="t", task_type=TaskType.COMPANY_ANALYSIS)
    tool_results = {
        "fetch_company_data": {"revenue": Decimal("3898726974.00"), "as_of": date(2026, 9, 30)}
    }
    answer = asyncio.run(agent._synthesize_answer("q", tool_results, {"reasoning": "r"}, state))
    assert answer == "report"
    assert "3898726974.0" in llm.calls[0]["prompt"]
    assert "2026-09-30" in llm.calls[0]["prompt"]
