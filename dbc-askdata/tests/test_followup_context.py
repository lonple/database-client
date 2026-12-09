import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dbc_askdata.checkpoint.store import snapshot_state_for_checkpoint
from dbc_askdata.config import Settings
from dbc_askdata.graph import generate
from dbc_askdata.verify.service import VerifyResult


def test_resolved_question_survives_checkpoint():
    state = {"question": "只看上个月", "resolved_question": "按部门统计上个月入职人数",
             "authorization": "private"}
    snapshot = snapshot_state_for_checkpoint(state)
    assert snapshot["resolved_question"] == state["resolved_question"]
    assert "authorization" not in snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["followup", "new", "missing_history", "useful"])
async def test_joint_extraction_uses_user_questions_without_inheriting_sql(monkeypatch, case):
    followup = case != "new"
    resolved = "按部门统计上个月新入职员工人数" if followup else "查询销售额"
    current = "只看上个月" if followup else resolved
    entities = [{"entity": "员工", "english": "employee", "role": "table"},
                {"entity": "部门", "english": "department", "role": "attr"}]
    decision = {"gate": "DATA", "relation": "FOLLOWUP" if followup else "NEW",
                "resolved_question": resolved if followup else "不应使用的旧问题",
                "entities": entities}
    llm = SimpleNamespace(chat_text=AsyncMock(return_value={
        "message": {"content": json.dumps(decision, ensure_ascii=False)},
    }))
    search = AsyncMock(return_value={"items": [{"name": "hr_employee", "score": 5}],
                                    "tableRelations": []})
    monkeypatch.setattr(generate, "search_ask_catalog", search)
    monkeypatch.setattr(generate, "search_db_general_knowledge", AsyncMock(return_value=None))
    monkeypatch.setattr(generate, "load_sql_ex_knowledge", AsyncMock(return_value=[]))
    monkeypatch.setattr(generate, "append_work_log", AsyncMock())
    agent = AsyncMock(return_value={"name": "query", "nodes": [
        {"id": "n1", "type": "QUERY", "sql": "SELECT COUNT(*) FROM company.hr_employee"},
    ]})
    monkeypatch.setattr(generate, "run_tool_agent", agent)
    monkeypatch.setattr(generate, "verify_sql", AsyncMock(return_value=VerifyResult(
        True, "ok", "SELECT COUNT(*) FROM company.hr_employee",
    )))
    prior = [] if case == "missing_history" else [
        {"role": "user", "content": "统计今年新入职员工人数"},
        {"role": "assistant", "content": "SELECT * FROM unconfirmed_secret_table"},
        {"role": "user", "content": "再按部门统计"},
    ]
    state = await generate.run_generate_graph(
        settings=Settings(), session=AsyncMock(), spans=SimpleNamespace(record=AsyncMock()),
        tool_gateway=SimpleNamespace(), sqlwork=SimpleNamespace(), llm=llm,
        state={"question": current, "recent_turns": prior,
               "verified_samples": [{"question": "已确认的问题", "tables": ["confirmed_table"]}]
               if case == "useful" else [],
               "workspace_id": 1, "connection_id": 1, "database": "postgres",
               "schema": "company", "session_id": 1, "project_id": 1, "user_id": 1,
               "trace_id": "test", "turn_id": 1},
    )
    gate_input = json.loads(llm.chat_text.call_args.kwargs["user"])
    assert "query_history" not in gate_input
    assert "unconfirmed_secret_table" not in json.dumps(gate_input)
    if case == "missing_history":
        assert state["needs_hitl"]
        search.assert_not_awaited()
        agent.assert_not_awaited()
        return
    assert gate_input["recent_user_questions"] == ["统计今年新入职员工人数", "再按部门统计"]
    assert state["resolved_question"] == resolved
    assert search.call_args.kwargs["question"] == resolved
    assert search.call_args.kwargs["entity_pairs"] == entities
    prompts = agent.call_args.kwargs["messages"]
    payload = json.loads(prompts[-1]["content"])
    assert payload["question"] == resolved
    assert {item["name"] for item in payload["catalog_tables"]} == {"hr_employee"}
    serialized = json.dumps(prompts, ensure_ascii=False)
    assert "unconfirmed_secret_table" not in serialized
    assert ("confirmed_table" in json.dumps(prompts[1:-1])) == (case == "useful")
