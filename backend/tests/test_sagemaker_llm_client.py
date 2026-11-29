"""
Unit tests for sagemaker_llm_client.py
All AWS calls are mocked.
"""

import io
import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../lambda"))

import sagemaker_llm_client
from sagemaker_llm_client import (
    ANALYSIS_JSON_SCHEMA,
    _parse_response,
    build_payload,
    generate_analysis,
)

COMMENTS = ["El parque está precioso.", "The traffic is terrible."]
SENTIMENT = [
    {"label": "positive", "score": 0.91},
    {"label": "negative", "score": 0.87},
]
AGGREGATION = {
    "total_comments": 2,
    "positive_count": 1,
    "neutral_count": 0,
    "negative_count": 1,
    "positive_pct": 50.0,
    "neutral_pct": 0.0,
    "negative_pct": 50.0,
    "comments": [],
}
ANALYSIS = {
    "summary": "Opiniones divididas.",
    "main_topics": ["Parques", "Tráfico", "Movilidad"],
    "insights": ["A", "B", "C"],
    "suggested_actions": ["X", "Y", "Z"],
}


def _chat_body(content: str) -> dict:
    return {
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def _invoke_response(body) -> dict:
    return {"Body": io.BytesIO(json.dumps(body).encode("utf-8"))}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("LLM_ENDPOINT_NAME", "community-pulse-insights-llm")
    for var in ("LLM_MAX_NEW_TOKENS", "LLM_MAX_COMMENT_CHARS", "LLM_JSON_GRAMMAR"):
        monkeypatch.delenv(var, raising=False)
    sagemaker_llm_client._clients.clear()


class TestBuildPayload:
    def test_uses_chat_messages(self):
        payload = build_payload(COMMENTS, SENTIMENT, AGGREGATION)
        roles = [m["role"] for m in payload["messages"]]
        assert roles == ["system", "user"]
        for comment in COMMENTS:
            assert comment in payload["messages"][1]["content"]

    def test_includes_json_grammar_by_default(self):
        payload = build_payload(COMMENTS, SENTIMENT, AGGREGATION)
        assert payload["response_format"] == {
            "type": "json_object",
            "value": ANALYSIS_JSON_SCHEMA,
        }

    def test_grammar_can_be_disabled(self, monkeypatch):
        monkeypatch.setenv("LLM_JSON_GRAMMAR", "false")
        payload = build_payload(COMMENTS, SENTIMENT, AGGREGATION)
        assert "response_format" not in payload

    def test_truncates_long_comments(self, monkeypatch):
        monkeypatch.setenv("LLM_MAX_COMMENT_CHARS", "20")
        long_comment = "a" * 500
        payload = build_payload([long_comment], SENTIMENT[:1], AGGREGATION)
        content = payload["messages"][1]["content"]
        assert long_comment not in content
        assert "a" * 19 + "…" in content

    def test_max_tokens_from_env(self, monkeypatch):
        monkeypatch.setenv("LLM_MAX_NEW_TOKENS", "256")
        payload = build_payload(COMMENTS, SENTIMENT, AGGREGATION)
        assert payload["max_tokens"] == 256


class TestParseResponse:
    def test_chat_completion_shape(self):
        result = _parse_response(_chat_body(json.dumps(ANALYSIS)))
        assert result == ANALYSIS

    def test_generated_text_shape(self):
        result = _parse_response([{"generated_text": json.dumps(ANALYSIS)}])
        assert result["summary"] == ANALYSIS["summary"]

    def test_code_fences_are_stripped(self):
        fenced = f"```json\n{json.dumps(ANALYSIS)}\n```"
        assert _parse_response(_chat_body(fenced))["main_topics"] == ANALYSIS["main_topics"]

    def test_invalid_json_raises(self):
        with pytest.raises(ValueError, match="non-JSON"):
            _parse_response(_chat_body("not json"))

    def test_unexpected_shape_raises(self):
        with pytest.raises(ValueError, match="Unexpected SageMaker LLM response"):
            _parse_response({"foo": "bar"})


class TestGenerateAnalysis:
    @patch("sagemaker_llm_client._get_client")
    def test_successful_invocation(self, mock_get_client):
        client = MagicMock()
        client.invoke_endpoint.return_value = _invoke_response(
            _chat_body(json.dumps(ANALYSIS))
        )
        mock_get_client.return_value = client

        result = generate_analysis(COMMENTS, SENTIMENT, AGGREGATION, timeout_seconds=12.7)

        assert result == ANALYSIS
        mock_get_client.assert_called_once_with(12)
        kwargs = client.invoke_endpoint.call_args.kwargs
        assert kwargs["EndpointName"] == "community-pulse-insights-llm"
        assert kwargs["ContentType"] == "application/json"
        assert "messages" in json.loads(kwargs["Body"])

    def test_missing_endpoint_env_raises(self, monkeypatch):
        monkeypatch.delenv("LLM_ENDPOINT_NAME")
        with pytest.raises(EnvironmentError):
            generate_analysis(COMMENTS, SENTIMENT, AGGREGATION)

    @patch("sagemaker_llm_client._get_client")
    def test_client_error_propagated(self, mock_get_client):
        client = MagicMock()
        client.invoke_endpoint.side_effect = ClientError(
            {"Error": {"Code": "ModelError", "Message": "boom"}}, "InvokeEndpoint"
        )
        mock_get_client.return_value = client
        with pytest.raises(ClientError):
            generate_analysis(COMMENTS, SENTIMENT, AGGREGATION)

    def test_client_uses_read_timeout(self):
        client = sagemaker_llm_client._get_client(9)
        assert client.meta.config.read_timeout == 9
        assert sagemaker_llm_client._get_client(9) is client

    def test_client_does_not_retry(self):
        client = sagemaker_llm_client._get_client(9)
        assert client.meta.config.retries["total_max_attempts"] == 1
