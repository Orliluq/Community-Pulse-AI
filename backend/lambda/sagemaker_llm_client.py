"""
sagemaker_llm_client.py
-----------------------
Generates the structured community analysis with an open-weight LLM hosted
on a SageMaker real-time endpoint (Hugging Face TGI container).

The endpoint exposes the TGI Messages API through /invocations, so the
request uses the OpenAI-style chat format and the response contains
``choices[0].message.content``. A JSON grammar constrains the output to the
same schema used by the Bedrock client.

Environment variables:
  LLM_ENDPOINT_NAME       – SageMaker endpoint hosting the LLM
  LLM_MAX_NEW_TOKENS      – generation budget (default: 700)
  LLM_MAX_COMMENT_CHARS   – per-comment truncation inside the prompt (default: 300)
  LLM_TIMEOUT_SECONDS     – read timeout when none is passed by the caller (default: 20)
  LLM_JSON_GRAMMAR        – "false" disables grammar-constrained decoding
  AWS_REGION              – AWS region (set automatically by Lambda runtime)
"""

import json
import logging
import os
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from bedrock_client import (
    SYSTEM_PROMPT,
    _build_prompt,
    _strip_code_fences,
    _validate_analysis,
)

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

DEFAULT_MAX_NEW_TOKENS = 700
DEFAULT_MAX_COMMENT_CHARS = 300
DEFAULT_TIMEOUT_SECONDS = 20

ANALYSIS_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "main_topics": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 3,
            "maxItems": 5,
        },
        "insights": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 3,
            "maxItems": 5,
        },
        "suggested_actions": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 3,
            "maxItems": 5,
        },
    },
    "required": ["summary", "main_topics", "insights", "suggested_actions"],
}

_clients: dict[int, Any] = {}


def _get_client(timeout_seconds: int):
    if timeout_seconds not in _clients:
        region = os.environ.get("AWS_REGION", "us-east-2")
        _clients[timeout_seconds] = boto3.client(
            "sagemaker-runtime",
            region_name=region,
            config=Config(
                connect_timeout=5,
                read_timeout=timeout_seconds,
                retries={"total_max_attempts": 1, "mode": "standard"},
            ),
        )
    return _clients[timeout_seconds]


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def build_payload(
    comments: list[str],
    sentiment_results: list[dict[str, Any]],
    aggregation: dict[str, Any],
) -> dict[str, Any]:
    max_chars = int(
        os.environ.get("LLM_MAX_COMMENT_CHARS", DEFAULT_MAX_COMMENT_CHARS)
    )
    prompt_comments = [_truncate(c, max_chars) for c in comments]
    prompt = _build_prompt(prompt_comments, sentiment_results, aggregation)

    payload: dict[str, Any] = {
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": int(
            os.environ.get("LLM_MAX_NEW_TOKENS", DEFAULT_MAX_NEW_TOKENS)
        ),
        "temperature": 0.3,
    }

    if os.environ.get("LLM_JSON_GRAMMAR", "true").lower() != "false":
        payload["response_format"] = {
            "type": "json_object",
            "value": ANALYSIS_JSON_SCHEMA,
        }

    return payload


def generate_analysis(
    comments: list[str],
    sentiment_results: list[dict[str, Any]],
    aggregation: dict[str, Any],
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    endpoint_name = os.environ.get("LLM_ENDPOINT_NAME")
    if not endpoint_name:
        raise EnvironmentError(
            "LLM_ENDPOINT_NAME environment variable is not set."
        )

    if timeout_seconds is None:
        timeout_seconds = float(
            os.environ.get("LLM_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)
        )
    timeout = max(1, int(timeout_seconds))

    payload = build_payload(comments, sentiment_results, aggregation)

    logger.info(
        "Invoking SageMaker LLM endpoint '%s'. comments=%d timeout=%ds",
        endpoint_name,
        len(comments),
        timeout,
    )

    try:
        response = _get_client(timeout).invoke_endpoint(
            EndpointName=endpoint_name,
            ContentType="application/json",
            Accept="application/json",
            Body=json.dumps(payload).encode("utf-8"),
        )
    except ClientError as exc:
        logger.error(
            "SageMaker LLM InvokeEndpoint failed [%s]: %s",
            exc.response["Error"]["Code"],
            exc.response["Error"]["Message"],
        )
        raise

    raw_body = response["Body"].read()
    try:
        parsed = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"SageMaker LLM returned non-JSON response: {raw_body!r}"
        ) from exc

    return _parse_response(parsed)


def _parse_response(parsed: Any) -> dict[str, Any]:
    """
    Accept the TGI Messages API shape (``choices[0].message.content``) and
    the classic text-generation shape (``[{"generated_text": ...}]``).
    """
    try:
        if isinstance(parsed, dict) and "choices" in parsed:
            raw_text = parsed["choices"][0]["message"]["content"]
            usage = parsed.get("usage") or {}
            logger.info(
                "LLM token usage — input: %d, output: %d, total: %d",
                usage.get("prompt_tokens", 0),
                usage.get("completion_tokens", 0),
                usage.get("total_tokens", 0),
            )
        elif isinstance(parsed, list) and parsed and "generated_text" in parsed[0]:
            raw_text = parsed[0]["generated_text"]
        else:
            raise KeyError("no choices/generated_text")
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError(
            f"Unexpected SageMaker LLM response structure: {parsed!r}"
        ) from exc

    cleaned = _strip_code_fences(str(raw_text).strip())
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"SageMaker LLM returned non-JSON content: {cleaned!r}"
        ) from exc

    return _validate_analysis(data)
