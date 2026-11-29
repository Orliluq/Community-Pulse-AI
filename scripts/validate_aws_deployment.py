#!/usr/bin/env python3
"""
Live AWS validation for Community Pulse AI.

Checks, against the real AWS project (selected Region only):
  1. Credentials and Region.
  2. CloudFormation stack status.
  3. Both SageMaker endpoints are InService (LLM on a GPU instance).
  4. Real sentiment inference on the RoBERTa endpoint.
  5. Real LLM inference (bilingual batch and a 50-comment batch) with
     strict JSON-contract checks and latency against the API budget.
  6. Optional end-to-end API smoke test, including input validation.

Output never contains ARNs, account IDs, API URLs or endpoint hostnames:
every message is passed through ``redact`` before printing.

Usage:
  export AWS_REGION=us-east-2
  export CP_API_URL=...            # optional, enables the API smoke test
  python scripts/validate_aws_deployment.py [--skip-api] [--report out.json]

Exit code 0 means every executed check passed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend", "lambda"))

EXPECTED_REGION = "us-east-2"
STACK_NAME = "CommunityPulseStack"
SENTIMENT_ENDPOINT = "community-pulse-sentiment"
LLM_ENDPOINT = "community-pulse-insights-llm"
API_GATEWAY_LIMIT_SECONDS = 29.0
LLM_BUDGET_SECONDS = 20.0
VALID_LABELS = {"positive", "neutral", "negative"}

BILINGUAL_COMMENTS = [
    "The new community park is absolutely wonderful! My kids love it.",
    "El nuevo parque comunitario es precioso y está muy limpio.",
    "The trash collection schedule is confusing and inconsistent.",
    "La recolección de basura llega tarde casi todas las semanas.",
    "Library hours are okay, but earlier weekday openings would help.",
    "El horario de la biblioteca está bien, aunque podría abrir antes.",
    "Potholes on Main Street damaged my car last week.",
    "Los baches de la avenida principal son peligrosos para los ciclistas.",
    "Street lighting made evening walks feel much safer. Thank you!",
    "El transporte público pasa cada 45 minutos, es inaceptable.",
]

_REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"arn:aws[a-z-]*:[^\s\"',]+"), "<redacted-arn>"),
    (re.compile(r"https?://[^\s\"',]+"), "<redacted-url>"),
    (re.compile(r"[a-z0-9]{10}\.execute-api\.[a-z0-9-]+\.amazonaws\.com"), "<redacted-host>"),
    (re.compile(r"(?<!\d)\d{12}(?!\d)"), "<redacted-account>"),
]


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str = ""
    seconds: float | None = None
    skipped: bool = False


@dataclass
class Report:
    results: list[CheckResult] = field(default_factory=list)

    def run(self, name: str, fn: Callable[[], str]) -> bool:
        started = time.monotonic()
        try:
            detail = fn()
            passed = True
        except Exception as exc:  # noqa: BLE001 - every failure is reported
            detail = f"{type(exc).__name__}: {exc}"
            passed = False
        result = CheckResult(name, passed, redact(detail), round(time.monotonic() - started, 2))
        self.results.append(result)
        status = "PASS" if passed else "FAIL"
        print(f"[{status}] {name} ({result.seconds}s) {result.detail}", flush=True)
        return passed

    def skip(self, name: str, reason: str) -> None:
        self.results.append(CheckResult(name, True, redact(reason), skipped=True))
        print(f"[SKIP] {name} {redact(reason)}", flush=True)

    @property
    def ok(self) -> bool:
        return all(r.passed for r in self.results)


# ---------------------------------------------------------------------------
# Contract checks (pure; unit-tested without AWS)
# ---------------------------------------------------------------------------

def check_llm_analysis(analysis: dict[str, Any]) -> list[str]:
    """Strict checks on a parsed LLM analysis (stricter than the Lambda's lenient defaults)."""
    problems = []
    summary = analysis.get("summary")
    if not isinstance(summary, str) or len(summary.strip()) < 20 or summary == "No summary available.":
        problems.append("summary is missing or too short")
    for key, minimum in (("main_topics", 1), ("insights", 1), ("suggested_actions", 1)):
        value = analysis.get(key)
        if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
            problems.append(f"{key} must be a list of non-empty strings")
        elif len(value) < minimum:
            problems.append(f"{key} is empty")
        elif len(value) > 10:
            problems.append(f"{key} has {len(value)} items (expected at most 10)")
    return problems


def check_api_response(body: dict[str, Any], sent: int) -> list[str]:
    """Consistency checks for a POST /analyze response."""
    problems = []
    comments = body.get("comments")
    if not isinstance(comments, list):
        return ["comments is not a list"]
    if body.get("total_comments") != sent or len(comments) != sent:
        problems.append(f"expected {sent} comments, got {body.get('total_comments')}/{len(comments)}")
    labels = [c.get("label") for c in comments]
    if any(label not in VALID_LABELS for label in labels):
        problems.append("a comment has an invalid label")
    if any(not isinstance(c.get("score"), (int, float)) or not 0 <= c["score"] <= 1 for c in comments):
        problems.append("a comment has a confidence outside 0-1")
    for label in VALID_LABELS:
        if body.get(f"{label}_count") != labels.count(label):
            problems.append(f"{label}_count does not match comment labels")
    pct_sum = sum(float(body.get(f"{label}_pct", 0)) for label in VALID_LABELS)
    if sent and abs(pct_sum - 100) > 1.5:
        problems.append(f"percentages add up to {pct_sum:.2f}")
    if body.get("analysis_status") not in {"complete", "partial"}:
        problems.append(f"unexpected analysis_status {body.get('analysis_status')!r}")
    return problems


def make_batch(size: int) -> list[str]:
    return [f"{BILINGUAL_COMMENTS[i % len(BILINGUAL_COMMENTS)]} (#{i + 1})" for i in range(size)]


# ---------------------------------------------------------------------------
# Live checks
# ---------------------------------------------------------------------------

def _boto(service: str, region: str):
    import boto3

    return boto3.client(service, region_name=region)


def check_identity(region: str) -> str:
    _boto("sts", region).get_caller_identity()
    if region != EXPECTED_REGION:
        raise RuntimeError(f"Region is {region}; this project is deployed in {EXPECTED_REGION}")
    return f"credentials valid, region {region}"


def check_stack(region: str) -> str:
    stacks = _boto("cloudformation", region).describe_stacks(StackName=STACK_NAME)["Stacks"]
    status = stacks[0]["StackStatus"]
    if status not in {"CREATE_COMPLETE", "UPDATE_COMPLETE"}:
        raise RuntimeError(f"stack status is {status}")
    return f"stack status {status}"


def check_endpoint(region: str, name: str, require_gpu: bool) -> str:
    sm = _boto("sagemaker", region)
    endpoint = sm.describe_endpoint(EndpointName=name)
    status = endpoint["EndpointStatus"]
    if status != "InService":
        reason = endpoint.get("FailureReason", "")
        raise RuntimeError(f"status {status} {reason}".strip())
    detail = "InService"
    if require_gpu:
        config = sm.describe_endpoint_config(EndpointConfigName=endpoint["EndpointConfigName"])
        instance = config["ProductionVariants"][0].get("InstanceType", "")
        if not instance.startswith(("ml.g", "ml.p")):
            raise RuntimeError(f"expected a GPU instance, found {instance or 'serverless'}")
        detail += f" on {instance}"
    return detail


def check_sentiment_inference(region: str) -> str:
    os.environ.setdefault("SAGEMAKER_ENDPOINT_NAME", SENTIMENT_ENDPOINT)
    os.environ["AWS_REGION"] = region
    import sagemaker_client
    from sentiment_aggregator import normalise_label

    samples = {
        "The new community park is absolutely wonderful!": "positive",
        "Potholes on Main Street damaged my car last week.": "negative",
    }
    results = [
        {**r, "label": normalise_label(str(r.get("label", "")))}
        for r in sagemaker_client.classify_batch(list(samples))
    ]
    for (text, expected), result in zip(samples.items(), results):
        if result.get("label") not in VALID_LABELS or not 0 <= result.get("score", -1) <= 1:
            raise RuntimeError(f"invalid result {result}")
        if result["label"] != expected:
            raise RuntimeError(f"expected {expected} for a clear sample, got {result['label']}")
    return f"{len(results)} comments classified correctly"


def check_llm_inference(region: str, size: int) -> str:
    os.environ.setdefault("LLM_ENDPOINT_NAME", LLM_ENDPOINT)
    os.environ["AWS_REGION"] = region
    import sagemaker_llm_client
    from sentiment_aggregator import aggregate_results, build_comment_result

    comments = make_batch(size)
    labels = ["positive", "positive", "negative", "negative", "neutral"] * (size // 5 + 1)
    sentiment = [build_comment_result(c, labels[i], 0.9) for i, c in enumerate(comments)]
    aggregation = aggregate_results(sentiment)

    started = time.monotonic()
    analysis = sagemaker_llm_client.generate_analysis(
        comments, sentiment, aggregation, timeout_seconds=LLM_BUDGET_SECONDS
    )
    elapsed = time.monotonic() - started
    problems = check_llm_analysis(analysis)
    if problems:
        raise RuntimeError("; ".join(problems))
    if elapsed > LLM_BUDGET_SECONDS:
        raise RuntimeError(f"took {elapsed:.1f}s, budget is {LLM_BUDGET_SECONDS}s")
    return (
        f"{size} comments -> {len(analysis['main_topics'])} topics, "
        f"{len(analysis['insights'])} insights, {len(analysis['suggested_actions'])} actions "
        f"in {elapsed:.1f}s"
    )


def _post(url: str, payload: Any) -> tuple[int, dict[str, Any], float]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=API_GATEWAY_LIMIT_SECONDS + 5) as res:
            return res.status, json.loads(res.read() or b"{}"), time.monotonic() - started
    except urllib.error.HTTPError as err:
        body = err.read()
        try:
            parsed = json.loads(body or b"{}")
        except json.JSONDecodeError:
            parsed = {}
        return err.code, parsed, time.monotonic() - started


def check_api_end_to_end(api_url: str, size: int) -> str:
    status, body, elapsed = _post(f"{api_url.rstrip('/')}/analyze", {"comments": make_batch(size)})
    if status != 200:
        raise RuntimeError(f"HTTP {status}: {body.get('error') or body.get('message')}")
    problems = check_api_response(body, size)
    if body.get("analysis_status") != "complete" or body.get("insights_provider") != "sagemaker":
        problems.append(
            f"expected complete/sagemaker, got {body.get('analysis_status')}/{body.get('insights_provider')}"
        )
    problems += check_llm_analysis(body)
    if elapsed > API_GATEWAY_LIMIT_SECONDS:
        problems.append(f"took {elapsed:.1f}s, over the API Gateway limit")
    if problems:
        raise RuntimeError("; ".join(problems))
    return f"{size} comments, complete via SageMaker LLM in {elapsed:.1f}s"


def check_api_rejects_invalid(api_url: str) -> str:
    url = f"{api_url.rstrip('/')}/analyze"
    cases = {
        "empty list": {"comments": []},
        "51 comments": {"comments": make_batch(51)},
        "non-string": {"comments": [123]},
        "missing field": {"text": "hello"},
    }
    for name, payload in cases.items():
        status, _, _ = _post(url, payload)
        if status != 400:
            raise RuntimeError(f"{name}: expected HTTP 400, got {status}")
    return f"{len(cases)} invalid payloads rejected with HTTP 400"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", EXPECTED_REGION))
    parser.add_argument("--api-url", default=os.environ.get("CP_API_URL"), help="defaults to $CP_API_URL")
    parser.add_argument("--skip-api", action="store_true")
    parser.add_argument("--skip-stack", action="store_true", help="for endpoints deployed without CDK")
    parser.add_argument("--report", help="write a redacted JSON report to this path")
    args = parser.parse_args(argv)

    report = Report()
    if not report.run("AWS credentials and Region", lambda: check_identity(args.region)):
        return _finish(report, args.report)

    if args.skip_stack:
        report.skip("CloudFormation stack", "--skip-stack")
    else:
        report.run("CloudFormation stack", lambda: check_stack(args.region))
    sentiment_up = report.run(
        "Sentiment endpoint deployed", lambda: check_endpoint(args.region, SENTIMENT_ENDPOINT, False)
    )
    llm_up = report.run("LLM endpoint deployed", lambda: check_endpoint(args.region, LLM_ENDPOINT, True))

    if sentiment_up:
        report.run("Sentiment inference (real)", lambda: check_sentiment_inference(args.region))
    if llm_up:
        report.run("LLM inference, 10 bilingual comments", lambda: check_llm_inference(args.region, 10))
        report.run("LLM inference, 50 comments", lambda: check_llm_inference(args.region, 50))

    if args.skip_api or not args.api_url:
        report.skip("API end-to-end", "no CP_API_URL provided" if not args.skip_api else "--skip-api")
    else:
        report.run("API end-to-end, 10 comments", lambda: check_api_end_to_end(args.api_url, 10))
        report.run("API end-to-end, 50 comments", lambda: check_api_end_to_end(args.api_url, 50))
        report.run("API input validation", lambda: check_api_rejects_invalid(args.api_url))

    return _finish(report, args.report)


def _finish(report: Report, path: str | None) -> int:
    passed = sum(r.passed and not r.skipped for r in report.results)
    failed = sum(not r.passed for r in report.results)
    skipped = sum(r.skipped for r in report.results)
    print(f"\n{passed} passed, {failed} failed, {skipped} skipped")
    if path:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump([asdict(r) for r in report.results], fh, indent=2, ensure_ascii=False)
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
