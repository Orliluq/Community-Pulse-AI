"""
insights_provider.py
--------------------
Selects the generative-insights backend from the LLM_PROVIDER variable:

  sagemaker (default) – open-weight LLM on a SageMaker real-time endpoint
  bedrock             – Amazon Bedrock Converse API
"""

import os
from typing import Any

import bedrock_client
import sagemaker_llm_client

SUPPORTED_PROVIDERS = ("sagemaker", "bedrock")
DEFAULT_PROVIDER = "sagemaker"


def get_provider() -> str:
    provider = os.environ.get("LLM_PROVIDER", DEFAULT_PROVIDER).strip().lower()
    if provider not in SUPPORTED_PROVIDERS:
        raise EnvironmentError(
            f"Unsupported LLM_PROVIDER '{provider}'. "
            f"Expected one of: {', '.join(SUPPORTED_PROVIDERS)}."
        )
    return provider


def generate_analysis(
    comments: list[str],
    sentiment_results: list[dict[str, Any]],
    aggregation: dict[str, Any],
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    if get_provider() == "bedrock":
        return bedrock_client.generate_analysis(
            comments, sentiment_results, aggregation
        )
    return sagemaker_llm_client.generate_analysis(
        comments, sentiment_results, aggregation, timeout_seconds=timeout_seconds
    )
