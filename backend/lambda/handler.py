"""
handler.py
----------
AWS Lambda entry point for Community Pulse AI.

Request (API Gateway proxy integration):
  POST /analyze
  Body: {"comments": ["comment 1", "comment 2", ...]}

Response:
  {
    "total_comments":    int,
    "positive_count":    int,
    "neutral_count":     int,
    "negative_count":    int,
    "positive_pct":      float,
    "neutral_pct":       float,
    "negative_pct":      float,
    "comments": [
      {"text": str, "label": str, "score": float},
      ...
    ],
    "summary":           str,
    "main_topics":       list[str],
    "insights":          list[str],
    "suggested_actions": list[str],
    "analysis_status":   "complete" | "partial",
    "insights_provider": "sagemaker" | "bedrock"
  }

Environment variables (set by CDK):
  SAGEMAKER_ENDPOINT_NAME
  LLM_PROVIDER        (sagemaker | bedrock)
  LLM_ENDPOINT_NAME
  BEDROCK_MODEL_ID
  AWS_REGION  (set automatically by Lambda runtime)
"""

import json
import logging
import os
import time
from typing import Any

from insights_provider import generate_analysis, get_provider
from job_store import (
    DEFAULT_POLL_AFTER_MS,
    JobStore,
    get_job_store,
    is_valid_job_id,
    new_job_id,
)
from sagemaker_client import classify_batch
from sentiment_aggregator import aggregate_results, build_comment_result

logger = logging.getLogger()
logger.setLevel(logging.INFO)

MAX_COMMENTS = 50
MIN_COMMENTS = 1
MAX_COMMENT_LENGTH = 2000

# API Gateway closes the integration at ~29 s; keep a margin for the response.
RESPONSE_BUDGET_SECONDS = 27.0
# Async worker runs outside API Gateway's 29 s ceiling (Lambda timeout is 60 s).
WORKER_BUDGET_SECONDS = 55.0
MIN_INSIGHTS_SECONDS = 3.0

CORS_HEADERS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type,X-Amz-Date,Authorization,X-Api-Key",
    "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
}


def _json_response(status_code: int, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": CORS_HEADERS,
        "body": json.dumps(body),
    }


def _ok(body: dict[str, Any]) -> dict[str, Any]:
    return _json_response(200, body)


def _accepted(body: dict[str, Any]) -> dict[str, Any]:
    return _json_response(202, body)


def _error(status_code: int, message: str) -> dict[str, Any]:
    return _json_response(status_code, {"error": message})


def _validate_request(event: dict[str, Any]) -> tuple[list[str] | None, str | None]:
    if event.get("httpMethod") == "OPTIONS":
        return None, "OPTIONS"

    raw_body = event.get("body", "")
    if not raw_body:
        return None, "Request body is required."

    try:
        body = json.loads(raw_body)
    except json.JSONDecodeError:
        return None, "Request body must be valid JSON."

    if not isinstance(body, dict):
        return None, "Request body must be a JSON object."

    comments = body.get("comments")

    if comments is None:
        return None, "Field 'comments' is required."

    if not isinstance(comments, list):
        return None, "Field 'comments' must be a JSON array."

    if len(comments) < MIN_COMMENTS:
        return None, f"At least {MIN_COMMENTS} comment is required."

    if len(comments) > MAX_COMMENTS:
        return None, (
            f"Too many comments. Maximum allowed is {MAX_COMMENTS}, "
            f"received {len(comments)}."
        )

    sanitised = []
    for idx, comment in enumerate(comments):
        if not isinstance(comment, str):
            return None, f"Comment at index {idx} must be a string."
        stripped = comment.strip()
        if not stripped:
            return None, f"Comment at index {idx} must not be empty."
        if len(stripped) > MAX_COMMENT_LENGTH:
            return None, (
                f"Comment at index {idx} exceeds maximum length of "
                f"{MAX_COMMENT_LENGTH} characters."
            )
        sanitised.append(stripped)

    return sanitised, None


def _is_async_requested(event: dict[str, Any]) -> bool:
    path = (event.get("path") or "").rstrip("/")
    if path.endswith("/analyze/jobs"):
        return True
    query = event.get("queryStringParameters") or {}
    if isinstance(query, dict) and str(query.get("async", "")).strip().lower() in ("1", "true", "yes"):
        return True
    raw_body = event.get("body") or ""
    if raw_body:
        try:
            parsed = json.loads(raw_body)
            if isinstance(parsed, dict) and parsed.get("async") is True:
                return True
        except json.JSONDecodeError:
            pass
    return False


def _extract_job_id_from_event(event: dict[str, Any]) -> str | None:
    path_params = event.get("pathParameters") or {}
    if isinstance(path_params, dict) and path_params.get("job_id"):
        return str(path_params["job_id"])
    path = (event.get("path") or "").rstrip("/")
    marker = "/analyze/jobs/"
    if marker in path:
        return path.split(marker, 1)[1].split("/", 1)[0]
    return None


def _dispatch_async_worker(job_id: str, comments: list[str], context: Any) -> None:
    """Invoke this Lambda asynchronously (InvocationType='Event') to process the job."""
    function_name = (
        getattr(context, "function_name", None)
        or os.environ.get("AWS_LAMBDA_FUNCTION_NAME", "")
    )
    if not function_name:
        raise EnvironmentError("AWS_LAMBDA_FUNCTION_NAME is not configured for async dispatch.")

    import boto3

    client = boto3.client("lambda", region_name=os.environ.get("AWS_REGION", "us-east-2"))
    payload = json.dumps({"_async_job_id": job_id, "comments": comments}).encode("utf-8")
    resp = client.invoke(
        FunctionName=function_name,
        InvocationType="Event",
        Payload=payload,
    )
    status_code = resp.get("StatusCode", 0)
    if status_code not in (200, 202):
        raise RuntimeError(f"Unexpected async Lambda invoke status: {status_code}")


def _run_analysis_pipeline(
    comments: list[str],
    *,
    budget_seconds: float = RESPONSE_BUDGET_SECONDS,
) -> tuple[dict[str, Any] | None, tuple[int, str] | None]:
    """Execute sentiment classification, aggregation, and optional generative insights."""
    started = time.monotonic()
    logger.info("Processing %d comments", len(comments))

    try:
        raw_results = classify_batch(comments)
    except EnvironmentError as exc:
        logger.error("Configuration error: %s", exc)
        return None, (500, "Server configuration error. Please contact support.")
    except Exception as exc:
        logger.error("SageMaker classification failed: %s", exc, exc_info=True)
        return None, (502, "Sentiment classification service is unavailable.")

    try:
        comment_results = [
            build_comment_result(
                text=comment,
                raw_label=raw["label"],
                score=raw["score"],
            )
            for comment, raw in zip(comments, raw_results)
        ]
    except ValueError as exc:
        logger.error("Label normalisation error: %s", exc)
        return None, (500, f"Unexpected model output: {exc}")

    aggregation = aggregate_results(comment_results)

    analysis_status = "complete"
    provider = None

    try:
        provider = get_provider()
        remaining = budget_seconds - (time.monotonic() - started)
        if remaining < MIN_INSIGHTS_SECONDS:
            raise TimeoutError(
                f"Only {remaining:.1f}s left for generative insights."
            )
        analysis = generate_analysis(
            comments=comments,
            sentiment_results=raw_results,
            aggregation=aggregation,
            timeout_seconds=remaining,
        )

    except Exception:
        logger.exception(
            "Generative insights unavailable (provider=%s). "
            "Returning sentiment-only results.",
            provider,
        )

        analysis_status = "partial"

        analysis = {
            "summary": (
                "La clasificación de sentimientos se completó correctamente. "
                "El resumen y los insights generativos no están disponibles "
                "temporalmente porque el modelo generativo no pudo completar la solicitud."
            ),
            "main_topics": [],
            "insights": [],
            "suggested_actions": [],
        }

    response_body = {
        **aggregation,
        **analysis,
        "analysis_status": analysis_status,
        "insights_provider": provider,
    }
    return response_body, None


def _handle_create_job(comments: list[str], context: Any, store: JobStore | None) -> dict[str, Any]:
    if store is None:
        return _error(501, "Async job mode is not configured (JOBS_TABLE_NAME is unset).")

    job_id = new_job_id()
    record = store.create_job(job_id, len(comments))

    try:
        _dispatch_async_worker(job_id, comments, context)
    except Exception as exc:
        logger.error("Failed to dispatch async worker for job %s: %s", job_id, exc, exc_info=True)
        store.mark_failed(job_id, "Failed to start asynchronous analysis worker.")
        return _error(502, "Failed to start asynchronous analysis job.")

    return _accepted(
        {
            "job_id": job_id,
            "status": record["status"],
            "created_at": record["created_at"],
            "poll_after_ms": DEFAULT_POLL_AFTER_MS,
            "status_url": f"/analyze/jobs/{job_id}",
        }
    )


def _handle_get_job(job_id: str | None, store: JobStore | None) -> dict[str, Any]:
    if store is None:
        return _error(501, "Async job mode is not configured (JOBS_TABLE_NAME is unset).")

    if not job_id or not is_valid_job_id(job_id):
        return _error(400, "Invalid job_id format.")

    record = store.get_job(job_id)
    if record is None:
        return _error(404, "Job not found.")

    payload: dict[str, Any] = {
        "job_id": record["job_id"],
        "status": record["status"],
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
    }
    if record["status"] in ("queued", "processing"):
        payload["poll_after_ms"] = DEFAULT_POLL_AFTER_MS
    elif record["status"] == "completed":
        payload["result"] = record.get("result")
    elif record["status"] == "failed":
        payload["error"] = record.get("error", "Analysis job failed.")

    return _ok(payload)


def _handle_worker_event(event: dict[str, Any], store: JobStore | None) -> dict[str, Any]:
    job_id = str(event.get("_async_job_id", ""))
    comments = event.get("comments")
    if store is None:
        logger.error("Async worker invoked without configured job store (job_id=%s)", job_id)
        return {"job_id": job_id, "status": "failed", "error": "Job store unavailable."}

    if not is_valid_job_id(job_id) or not isinstance(comments, list):
        logger.error("Invalid async worker payload for job_id=%s", job_id)
        return {"job_id": job_id, "status": "failed", "error": "Invalid worker payload."}

    if not store.try_start_processing(job_id):
        logger.info("Skipping duplicate or non-queued worker delivery for job_id=%s", job_id)
        return {"job_id": job_id, "status": "skipped"}

    response_body, err = _run_analysis_pipeline(comments, budget_seconds=WORKER_BUDGET_SECONDS)
    if err is not None:
        _, message = err
        store.mark_failed(job_id, message)
        return {"job_id": job_id, "status": "failed", "error": message}

    assert response_body is not None
    store.mark_completed(job_id, response_body)
    return {"job_id": job_id, "status": "completed"}


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    if "_async_job_id" in event:
        return _handle_worker_event(event, get_job_store())

    method = (event.get("httpMethod") or "POST").upper()
    path = event.get("path", "/analyze")

    logger.info(
        "Received request. requestId=%s method=%s path=%s",
        getattr(context, "aws_request_id", "local"),
        method,
        path,
    )

    if method == "OPTIONS":
        return {
            "statusCode": 200,
            "headers": CORS_HEADERS,
            "body": "",
        }

    if method == "GET" and "/analyze/jobs/" in path:
        return _handle_get_job(_extract_job_id_from_event(event), get_job_store())

    comments, validation_error = _validate_request(event)
    if validation_error and validation_error != "OPTIONS":
        logger.warning("Validation error: %s", validation_error)
        return _error(400, validation_error)

    assert comments is not None

    if _is_async_requested(event):
        return _handle_create_job(comments, context, get_job_store())

    response_body, err = _run_analysis_pipeline(comments, budget_seconds=RESPONSE_BUDGET_SECONDS)
    if err is not None:
        status_code, message = err
        return _error(status_code, message)

    assert response_body is not None
    logger.info(
        "Request completed. analysis_status=%s",
        response_body["analysis_status"],
    )

    return _ok(response_body)