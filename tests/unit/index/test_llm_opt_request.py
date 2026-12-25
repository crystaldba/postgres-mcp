# pyright: reportPrivateUsage=false
import json
from typing import cast
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import httpx
import pytest
from openai import OpenAI
from pglast import parse_sql
from pglast.ast import SelectStmt

from postgres_mcp.artifacts import ExplainPlanArtifact
from postgres_mcp.index.llm_opt import LLMOptimizerTool


@pytest.mark.asyncio
async def test_llm_request_model_and_reasoning_effort():
    """Captures the request the LLM optimizer sends; no call leaves the machine."""
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        call = {"id": "call_1", "type": "function", "function": {"name": "IndexingAlternative", "arguments": '{"alternatives": []}'}}
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 0,
                "model": "gpt-6-luna",
                "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": [call]}}],
            },
        )

    client = OpenAI(api_key="test", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    tool = LLMOptimizerTool(MagicMock())
    tool._get_table_size = AsyncMock(return_value=1000)
    tool._extract_indexes_from_explain_plan_with_columns = AsyncMock(return_value=set())
    tool._evaluate_configuration_cost = AsyncMock(return_value=100.0)
    query = "SELECT * FROM users WHERE id = 1"

    with (
        patch("postgres_mcp.index.llm_opt.OpenAI", return_value=client),
        patch("postgres_mcp.index.llm_opt.ExplainPlanTool") as explain,
    ):
        explain.return_value.explain = AsyncMock(return_value=MagicMock(spec=ExplainPlanArtifact, value="{}"))
        await tool._generate_recommendations([(query, cast(SelectStmt, parse_sql(query)[0].stmt), 1.0)])

    assert sent[0]["model"] == "gpt-6-luna"
    assert sent[0]["reasoning_effort"] == "none"
    assert sent[0]["temperature"] == 1.2
    assert sent[0]["tools"]
