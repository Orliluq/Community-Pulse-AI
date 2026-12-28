"""
Unit tests for asynchronous job creation, worker execution, status polling,
and DynamoDBJobStore serialization.
"""

from __future__ import annotations

import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lambda"))

import handler  # noqa: E402
import job_store  # noqa: E402


class _FakeContext:
    aws_request_id = "req-async-test"
    function_name = "community-pulse-analyzer"


def _post_event(path: str, body: dict, query: dict | None = None) -> dict:
    return {
        "httpMethod": "POST",
        "path": path,
        "queryStringParameters": query,
        "body": json.dumps(body),
    }


def _get_job_event(job_id: str) -> dict:
    return {
        "httpMethod": "GET",
        "path": f"/analyze/jobs/{job_id}",
        "pathParameters": {"job_id": job_id},
    }


def test_async_routes_return_501_when_jobs_table_unset(monkeypatch):
    monkeypatch.delenv("JOBS_TABLE_NAME", raising=False)

    res_create = handler.lambda_handler(
        _post_event("/analyze/jobs", {"comments": ["Great park!"]}),
        _FakeContext(),
    )
    assert res_create["statusCode"] == 501

    res_get = handler.lambda_handler(_get_job_event(job_store.new_job_id()), _FakeContext())
    assert res_get["statusCode"] == 501


def test_create_job_worker_and_poll_happy_path():
    store = job_store.InMemoryJobStore()
    dispatched: list[tuple[str, list[str]]] = []

    def fake_dispatch(job_id, comments, context):
        dispatched.append((job_id, comments))

    with (
        patch.object(handler, "get_job_store", return_value=store),
        patch.object(handler, "_dispatch_async_worker", side_effect=fake_dispatch),
        patch.object(
            handler,
            "classify_batch",
            return_value=[{"label": "positive", "score": 0.95}],
        ),
        patch.object(handler, "get_provider", return_value="sagemaker"),
        patch.object(
            handler,
            "generate_analysis",
            return_value={
                "summary": "Positive community feedback.",
                "main_topics": ["Parks"],
                "insights": ["Residents enjoy the park."],
                "suggested_actions": ["Maintain park facilities."],
            },
        ),
    ):
        # 1. Create job -> 202 Accepted
        res = handler.lambda_handler(
            _post_event("/analyze/jobs", {"comments": ["  Great park!  "]}),
            _FakeContext(),
        )
        assert res["statusCode"] == 202
        accepted = json.loads(res["body"])
        jid = accepted["job_id"]
        assert job_store.is_valid_job_id(jid)
        assert accepted["status"] == "queued"
        assert accepted["status_url"] == f"/analyze/jobs/{jid}"
        assert dispatched == [(jid, ["Great park!"])]

        # 2. Poll while queued
        poll1 = handler.lambda_handler(_get_job_event(jid), _FakeContext())
        assert poll1["statusCode"] == 200
        body1 = json.loads(poll1["body"])
        assert body1["status"] == "queued"
        assert "poll_after_ms" in body1

        # 3. Execute async worker event
        worker_res = handler.lambda_handler(
            {"_async_job_id": jid, "comments": ["Great park!"]},
            _FakeContext(),
        )
        assert worker_res["status"] == "completed"

        # 4. Poll after completion -> full AnalysisResponse in result
        poll2 = handler.lambda_handler(_get_job_event(jid), _FakeContext())
        assert poll2["statusCode"] == 200
        body2 = json.loads(poll2["body"])
        assert body2["status"] == "completed"
        assert body2["result"]["analysis_status"] == "complete"
        assert body2["result"]["insights_provider"] == "sagemaker"
        assert body2["result"]["total_comments"] == 1
        assert body2["result"]["positive_count"] == 1


def test_post_analyze_with_async_query_param_returns_202():
    store = job_store.InMemoryJobStore()
    with (
        patch.object(handler, "get_job_store", return_value=store),
        patch.object(handler, "_dispatch_async_worker"),
    ):
        res = handler.lambda_handler(
            _post_event("/analyze", {"comments": ["Hello"]}, query={"async": "true"}),
            _FakeContext(),
        )
        assert res["statusCode"] == 202
        assert json.loads(res["body"])["status"] == "queued"


def test_dispatch_failure_marks_job_failed_and_returns_502():
    store = job_store.InMemoryJobStore()
    with (
        patch.object(handler, "get_job_store", return_value=store),
        patch.object(handler, "_dispatch_async_worker", side_effect=RuntimeError("invoke failed")),
    ):
        res = handler.lambda_handler(
            _post_event("/analyze/jobs", {"comments": ["Hello"]}),
            _FakeContext(),
        )
        assert res["statusCode"] == 502
        assert len(store._items) == 1
        only_job = next(iter(store._items.values()))
        assert only_job["status"] == "failed"


def test_worker_marks_job_failed_when_sentiment_endpoint_fails():
    store = job_store.InMemoryJobStore()
    jid = job_store.new_job_id()
    store.create_job(jid, 1)

    with (
        patch.object(handler, "get_job_store", return_value=store),
        patch.object(handler, "classify_batch", side_effect=RuntimeError("SageMaker down")),
    ):
        worker_res = handler.lambda_handler(
            {"_async_job_id": jid, "comments": ["Hello"]},
            _FakeContext(),
        )
        assert worker_res["status"] == "failed"

        poll = handler.lambda_handler(_get_job_event(jid), _FakeContext())
        assert poll["statusCode"] == 200
        body = json.loads(poll["body"])
        assert body["status"] == "failed"
        assert "unavailable" in body["error"].lower()


def test_get_job_validates_uuid_and_handles_missing():
    store = job_store.InMemoryJobStore()
    with patch.object(handler, "get_job_store", return_value=store):
        bad = handler.lambda_handler(_get_job_event("not-a-uuid"), _FakeContext())
        assert bad["statusCode"] == 400

        missing = handler.lambda_handler(_get_job_event(job_store.new_job_id()), _FakeContext())
        assert missing["statusCode"] == 404


def test_dynamodb_job_store_roundtrip_with_mock_client():
    stored: dict[str, dict] = {}
    mock_client = MagicMock()

    def fake_put_item(TableName, Item):
        stored[Item["job_id"]["S"]] = dict(Item)

    def fake_update_item(TableName, Key, UpdateExpression, ExpressionAttributeNames, ExpressionAttributeValues):
        item = stored[Key["job_id"]["S"]]
        item["status"] = ExpressionAttributeValues[":status"]
        item["updated_at"] = ExpressionAttributeValues[":now"]
        if ":res" in ExpressionAttributeValues:
            item["result_json"] = ExpressionAttributeValues[":res"]
            item.pop("error_message", None)
        if ":err" in ExpressionAttributeValues:
            item["error_message"] = ExpressionAttributeValues[":err"]

    def fake_get_item(TableName, Key):
        item = stored.get(Key["job_id"]["S"])
        return {"Item": dict(item)} if item else {}

    mock_client.put_item.side_effect = fake_put_item
    mock_client.update_item.side_effect = fake_update_item
    mock_client.get_item.side_effect = fake_get_item

    ddb = job_store.DynamoDBJobStore("test-jobs-table", client=mock_client)
    jid = job_store.new_job_id()
    ddb.create_job(jid, 2)
    ddb.mark_processing(jid)
    ddb.mark_completed(jid, {"total_comments": 2, "positive_pct": 50.5})

    fetched = ddb.get_job(jid)
    assert fetched is not None
    assert fetched["status"] == "completed"
    assert fetched["result"] == {"total_comments": 2, "positive_pct": 50.5}


def test_dynamodb_compresses_large_multilingual_results_under_400kib():
    stored: dict[str, dict] = {}
    mock_client = MagicMock()

    def fake_put_item(TableName, Item):
        stored[Item["job_id"]["S"]] = dict(Item)

    def fake_update_item(TableName, Key, UpdateExpression, ExpressionAttributeNames, ExpressionAttributeValues):
        item = stored[Key["job_id"]["S"]]
        item["status"] = ExpressionAttributeValues[":status"]
        item["updated_at"] = ExpressionAttributeValues[":now"]
        if ":res_gz" in ExpressionAttributeValues:
            item["result_json_gz"] = ExpressionAttributeValues[":res_gz"]
            item.pop("result_json", None)
        elif ":res" in ExpressionAttributeValues:
            item["result_json"] = ExpressionAttributeValues[":res"]
            item.pop("result_json_gz", None)

    mock_client.put_item.side_effect = fake_put_item
    mock_client.update_item.side_effect = fake_update_item
    mock_client.get_item.side_effect = lambda TableName, Key: {"Item": dict(stored[Key["job_id"]["S"]])}

    ddb = job_store.DynamoDBJobStore("test-jobs-table", client=mock_client)
    jid = job_store.new_job_id()
    ddb.create_job(jid, 50)

    # 50 comments x ~2000 3-4 byte UTF-8 characters (>300 KiB raw, >500 KiB if ASCII-escaped)
    big_comments = [
        {"text": f"Opinión {i}: " + ("ñáéíóú😊コミュニティ" * 160), "label": "positive", "score": 0.9}
        for i in range(50)
    ]
    ddb.mark_completed(jid, {"comments": big_comments, "total_comments": 50})

    assert "result_json_gz" in stored[jid]
    assert len(stored[jid]["result_json_gz"]["B"]) < 400_000
    fetched = ddb.get_job(jid)
    assert fetched is not None
    assert fetched["result"]["total_comments"] == 50
    assert fetched["result"]["comments"][0]["text"] == big_comments[0]["text"]


def test_duplicate_worker_delivery_does_not_overwrite_completed_job():
    store = job_store.InMemoryJobStore()
    jid = job_store.new_job_id()
    store.create_job(jid, 1)
    store.mark_completed(jid, {"total_comments": 1, "analysis_status": "complete"})

    with (
        patch.object(handler, "get_job_store", return_value=store),
        patch.object(handler, "classify_batch", side_effect=RuntimeError("should not run")),
    ):
        res = handler.lambda_handler({"_async_job_id": jid, "comments": ["Hello"]}, _FakeContext())
        assert res["status"] == "skipped"
        job = store.get_job(jid)
        assert job is not None
        assert job["status"] == "completed"
        assert job["result"]["analysis_status"] == "complete"


def test_stale_processing_job_transitions_to_failed_on_poll():
    store = job_store.InMemoryJobStore(stale_timeout_seconds=60)
    jid = job_store.new_job_id()
    store.create_job(jid, 1)
    store.mark_processing(jid)
    store._items[jid]["updated_at"] = "2020-01-01T00:00:00Z"

    with patch.object(handler, "get_job_store", return_value=store):
        poll = handler.lambda_handler(_get_job_event(jid), _FakeContext())
        assert poll["statusCode"] == 200
        body = json.loads(poll["body"])
        assert body["status"] == "failed"
        assert "timed out" in body["error"].lower()


def test_delayed_queued_job_is_not_marked_failed_prematurely():
    store = job_store.InMemoryJobStore(stale_timeout_seconds=60)
    jid = job_store.new_job_id()
    store.create_job(jid, 1)
    store._items[jid]["updated_at"] = "2020-01-01T00:00:00Z"

    with patch.object(handler, "get_job_store", return_value=store):
        poll = handler.lambda_handler(_get_job_event(jid), _FakeContext())
        assert poll["statusCode"] == 200
        assert json.loads(poll["body"])["status"] == "queued"
        assert store.try_start_processing(jid) is True
