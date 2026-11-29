"""
Unit tests for insights_provider.py
"""

import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../lambda"))

import insights_provider

ARGS = (["c"], [{"label": "positive", "score": 0.9}], {"total_comments": 1})


def test_default_provider_is_sagemaker(monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    assert insights_provider.get_provider() == "sagemaker"


def test_invalid_provider_raises(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    with pytest.raises(EnvironmentError):
        insights_provider.get_provider()


@patch("insights_provider.sagemaker_llm_client.generate_analysis")
def test_routes_to_sagemaker(mock_sm, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "sagemaker")
    mock_sm.return_value = {"summary": "ok"}
    assert insights_provider.generate_analysis(*ARGS, timeout_seconds=10) == {"summary": "ok"}
    mock_sm.assert_called_once_with(*ARGS, timeout_seconds=10)


@patch("insights_provider.bedrock_client.generate_analysis")
def test_routes_to_bedrock(mock_bedrock, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "Bedrock")
    mock_bedrock.return_value = {"summary": "nova"}
    assert insights_provider.generate_analysis(*ARGS, timeout_seconds=10) == {"summary": "nova"}
    mock_bedrock.assert_called_once_with(*ARGS)
