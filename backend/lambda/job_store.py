"""
job_store.py
------------
Job state persistence for asynchronous Community Pulse AI analysis jobs.

Supports:
  - DynamoDBJobStore (production, enabled when JOBS_TABLE_NAME is set)
  - InMemoryJobStore (unit tests and local development)

Results are stored as serialized JSON strings (``result_json``) to avoid
DynamoDB float/Decimal serialization issues, and every record carries a
24-hour Unix epoch ``ttl`` so user feedback is not retained indefinitely.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Protocol

DEFAULT_JOB_TTL_SECONDS = 24 * 60 * 60  # 24 hours
DEFAULT_POLL_AFTER_MS = 1500
STALE_JOB_TIMEOUT_SECONDS = 180  # 3x Lambda 60s timeout
_COMPRESS_THRESHOLD_BYTES = 200_000

_UUID_V4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def is_valid_job_id(job_id: str) -> bool:
    return isinstance(job_id, str) and bool(_UUID_V4_RE.match(job_id))


def new_job_id() -> str:
    return str(uuid.uuid4())


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_epoch(iso_str: str | None) -> float | None:
    if not iso_str:
        return None
    try:
        dt = datetime.strptime(iso_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _is_stale_in_progress(record: dict[str, Any], stale_after_seconds: int) -> bool:
    if record.get("status") not in ("queued", "processing"):
        return False
    updated = _parse_iso_epoch(record.get("updated_at") or record.get("created_at"))
    if updated is None:
        return False
    return (time.time() - updated) >= stale_after_seconds


class JobStore(Protocol):
    def create_job(self, job_id: str, total_comments: int) -> dict[str, Any]: ...
    def try_start_processing(self, job_id: str) -> bool: ...
    def mark_processing(self, job_id: str) -> None: ...
    def mark_completed(self, job_id: str, result: dict[str, Any]) -> None: ...
    def mark_failed(self, job_id: str, error_message: str) -> None: ...
    def get_job(self, job_id: str) -> dict[str, Any] | None: ...


class InMemoryJobStore:
    """In-memory job store for unit tests and local runs."""

    def __init__(
        self,
        ttl_seconds: int = DEFAULT_JOB_TTL_SECONDS,
        stale_timeout_seconds: int = STALE_JOB_TIMEOUT_SECONDS,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._stale_timeout_seconds = stale_timeout_seconds
        self._items: dict[str, dict[str, Any]] = {}

    def create_job(self, job_id: str, total_comments: int) -> dict[str, Any]:
        now_iso = _utc_now_iso()
        now_epoch = int(time.time())
        record: dict[str, Any] = {
            "job_id": job_id,
            "status": "queued",
            "total_comments": total_comments,
            "created_at": now_iso,
            "updated_at": now_iso,
            "ttl": now_epoch + self._ttl_seconds,
        }
        self._items[job_id] = record
        return dict(record)

    def try_start_processing(self, job_id: str) -> bool:
        item = self._items.get(job_id)
        if item is None or item.get("status") != "queued":
            return False
        item["status"] = "processing"
        item["updated_at"] = _utc_now_iso()
        return True

    def mark_processing(self, job_id: str) -> None:
        if job_id in self._items:
            self._items[job_id]["status"] = "processing"
            self._items[job_id]["updated_at"] = _utc_now_iso()

    def mark_completed(self, job_id: str, result: dict[str, Any]) -> None:
        if job_id in self._items:
            self._items[job_id]["status"] = "completed"
            self._items[job_id]["updated_at"] = _utc_now_iso()
            self._items[job_id]["result"] = result
            self._items[job_id].pop("error", None)

    def mark_failed(self, job_id: str, error_message: str) -> None:
        if job_id in self._items:
            self._items[job_id]["status"] = "failed"
            self._items[job_id]["updated_at"] = _utc_now_iso()
            self._items[job_id]["error"] = error_message

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        item = self._items.get(job_id)
        if item is None:
            return None
        if int(time.time()) >= int(item.get("ttl", 0)):
            self._items.pop(job_id, None)
            return None
        record = dict(item)
        if _is_stale_in_progress(record, self._stale_timeout_seconds):
            record["status"] = "failed"
            record["error"] = "Analysis job timed out before completing."
        return record


class DynamoDBJobStore:
    """DynamoDB-backed job store using low-level client (no Decimal conversion issues)."""

    def __init__(
        self,
        table_name: str,
        *,
        client: Any | None = None,
        ttl_seconds: int = DEFAULT_JOB_TTL_SECONDS,
        stale_timeout_seconds: int = STALE_JOB_TIMEOUT_SECONDS,
    ) -> None:
        if client is None:
            import boto3

            client = boto3.client("dynamodb", region_name=os.environ.get("AWS_REGION", "us-east-2"))
        self._client = client
        self._table_name = table_name
        self._ttl_seconds = ttl_seconds
        self._stale_timeout_seconds = stale_timeout_seconds

    def create_job(self, job_id: str, total_comments: int) -> dict[str, Any]:
        now_iso = _utc_now_iso()
        ttl = int(time.time()) + self._ttl_seconds
        self._client.put_item(
            TableName=self._table_name,
            Item={
                "job_id": {"S": job_id},
                "status": {"S": "queued"},
                "total_comments": {"N": str(total_comments)},
                "created_at": {"S": now_iso},
                "updated_at": {"S": now_iso},
                "ttl": {"N": str(ttl)},
            },
        )
        return {
            "job_id": job_id,
            "status": "queued",
            "total_comments": total_comments,
            "created_at": now_iso,
            "updated_at": now_iso,
            "ttl": ttl,
        }

    def try_start_processing(self, job_id: str) -> bool:
        try:
            self._client.update_item(
                TableName=self._table_name,
                Key={"job_id": {"S": job_id}},
                UpdateExpression="SET #s = :processing, updated_at = :now",
                ConditionExpression="#s = :queued",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":processing": {"S": "processing"},
                    ":queued": {"S": "queued"},
                    ":now": {"S": _utc_now_iso()},
                },
            )
            return True
        except Exception as exc:  # noqa: BLE001
            resp = getattr(exc, "response", None)
            if isinstance(resp, dict) and resp.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def mark_processing(self, job_id: str) -> None:
        self._client.update_item(
            TableName=self._table_name,
            Key={"job_id": {"S": job_id}},
            UpdateExpression="SET #s = :status, updated_at = :now",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":status": {"S": "processing"},
                ":now": {"S": _utc_now_iso()},
            },
        )

    def mark_completed(self, job_id: str, result: dict[str, Any]) -> None:
        encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        raw_bytes = encoded.encode("utf-8")
        if len(raw_bytes) > _COMPRESS_THRESHOLD_BYTES:
            compressed = gzip.compress(raw_bytes, compresslevel=6)
            self._client.update_item(
                TableName=self._table_name,
                Key={"job_id": {"S": job_id}},
                UpdateExpression=(
                    "SET #s = :status, updated_at = :now, result_json_gz = :res_gz "
                    "REMOVE error_message, result_json"
                ),
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":status": {"S": "completed"},
                    ":now": {"S": _utc_now_iso()},
                    ":res_gz": {"B": compressed},
                },
            )
        else:
            self._client.update_item(
                TableName=self._table_name,
                Key={"job_id": {"S": job_id}},
                UpdateExpression=(
                    "SET #s = :status, updated_at = :now, result_json = :res "
                    "REMOVE error_message, result_json_gz"
                ),
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":status": {"S": "completed"},
                    ":now": {"S": _utc_now_iso()},
                    ":res": {"S": encoded},
                },
            )

    def mark_failed(self, job_id: str, error_message: str) -> None:
        self._client.update_item(
            TableName=self._table_name,
            Key={"job_id": {"S": job_id}},
            UpdateExpression="SET #s = :status, updated_at = :now, error_message = :err",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":status": {"S": "failed"},
                ":now": {"S": _utc_now_iso()},
                ":err": {"S": error_message},
            },
        )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        resp = self._client.get_item(
            TableName=self._table_name,
            Key={"job_id": {"S": job_id}},
        )
        raw = resp.get("Item")
        if not raw:
            return None

        ttl = int(raw["ttl"]["N"]) if "ttl" in raw else 0
        if ttl and int(time.time()) >= ttl:
            return None

        record: dict[str, Any] = {
            "job_id": raw["job_id"]["S"],
            "status": raw["status"]["S"],
            "created_at": raw["created_at"]["S"],
            "updated_at": raw["updated_at"]["S"],
        }
        if "total_comments" in raw:
            record["total_comments"] = int(raw["total_comments"]["N"])
        if "result_json_gz" in raw:
            record["result"] = json.loads(gzip.decompress(raw["result_json_gz"]["B"]).decode("utf-8"))
        elif "result_json" in raw:
            record["result"] = json.loads(raw["result_json"]["S"])
        if "error_message" in raw:
            record["error"] = raw["error_message"]["S"]
        if _is_stale_in_progress(record, self._stale_timeout_seconds):
            record["status"] = "failed"
            record["error"] = "Analysis job timed out before completing."
        return record


def get_job_store() -> JobStore | None:
    """Return a DynamoDBJobStore when JOBS_TABLE_NAME is configured, else None."""
    table_name = os.environ.get("JOBS_TABLE_NAME", "").strip()
    if not table_name:
        return None
    return DynamoDBJobStore(table_name)
