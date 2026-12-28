"""
Unit tests for scripts/reconcile_cdk.py (offline, no AWS credentials required).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import reconcile_cdk as rc  # noqa: E402


@pytest.fixture(scope="module")
def bedrock_template():
    return rc.synthesize_template(llm_provider="bedrock", region="us-east-2")


@pytest.fixture(scope="module")
def sagemaker_template():
    return rc.synthesize_template(llm_provider="sagemaker", region="us-east-2")


def test_offline_synthesis_counts(bedrock_template, sagemaker_template):
    assert len(bedrock_template["Resources"]) == 21
    assert len(sagemaker_template["Resources"]) == 24


def test_audit_flags_hardcoded_sentiment_replacement_names(bedrock_template):
    findings = rc.audit_template(bedrock_template, target_region="us-east-2")
    codes = {(f.logical_id, f.code, f.severity) for f in findings}
    assert ("SentimentModel", "HARDCODED_REPLACEMENT_NAME", "high") in codes
    assert ("SentimentEndpointConfig", "HARDCODED_REPLACEMENT_NAME", "high") in codes


def test_audit_does_not_flag_llm_generated_names_and_notes_gpu_cost(sagemaker_template):
    findings = rc.audit_template(sagemaker_template, target_region="us-east-2")
    hardcoded_ids = {f.logical_id for f in findings if f.code == "HARDCODED_REPLACEMENT_NAME"}
    assert "InsightsLlmModel" not in hardcoded_ids
    assert "InsightsLlmEndpointConfig" not in hardcoded_ids

    gpu_findings = [f for f in findings if f.code == "GPU_ENDPOINT_COST"]
    assert len(gpu_findings) == 1
    assert gpu_findings[0].logical_id == "InsightsLlmEndpointConfig"


def test_audit_flags_ecr_region_mismatch(bedrock_template):
    findings = rc.audit_template(bedrock_template, target_region="us-west-2")
    mismatch = [f for f in findings if f.code == "ECR_REGION_MISMATCH"]
    assert len(mismatch) == 1
    assert mismatch[0].logical_id == "SentimentModel"


def test_diff_templates_bedrock_to_sagemaker(bedrock_template, sagemaker_template):
    diff = rc.diff_templates(bedrock_template, sagemaker_template)
    added_ids = {r["logical_id"] for r in diff.added_resources}
    assert added_ids == {"InsightsLlmModel", "InsightsLlmEndpointConfig", "InsightsLlmEndpoint"}
    assert diff.removed_resources == []
    assert len(diff.modified_resources) == 1
    assert diff.modified_resources[0]["type"] == "AWS::Lambda::Function"
    assert "Environment" in diff.modified_resources[0]["changed_properties"]
    assert diff.added_outputs == ["LlmEndpointName"]


def test_compare_runtime_state_detects_manual_cli_drift(bedrock_template):
    expected = rc.extract_cdk_expectations(bedrock_template)
    live_with_drift = {
        "sentiment_endpoint": {
            "exists": True,
            "endpoint_config_name": "community-pulse-sentiment-config-v2",
            "memory_size_in_mb": 4096,
            "max_concurrency": 5,
            "model_image": expected["sentiment_model"]["image"],
            "hf_model_id": expected["sentiment_model"]["hf_model_id"],
        },
        "llm_endpoint": {"exists": False},
        "lambda": {
            "exists": True,
            "runtime": "python3.12",
            "handler": "handler.lambda_handler",
            "memory_size": 512,
            "timeout": 60,
            "env_vars": {
                "SAGEMAKER_ENDPOINT_NAME": "community-pulse-sentiment",
                "BEDROCK_MODEL_ID": "amazon.nova-lite-v1:0",
            },
        },
        "api_stage": {
            "exists": True,
            "throttling_rate_limit": 10,
            "throttling_burst_limit": 20,
        },
    }

    items = rc.compare_runtime_state(expected, live_with_drift)
    drifted = {(i.resource, i.field) for i in items if not i.matches}
    assert (rc.SENTIMENT_ENDPOINT, "EndpointConfigName") in drifted
    assert (rc.SENTIMENT_ENDPOINT, "ServerlessConfig.MemorySizeInMB") in drifted
    assert (rc.LAMBDA_FUNCTION_NAME, "Environment.Variables") in drifted
    assert (rc.LLM_ENDPOINT, "exists") not in drifted
    assert (f"{rc.API_NAME}/{rc.API_STAGE}", "ThrottlingRateLimit") not in drifted


def test_compare_runtime_state_all_matching(bedrock_template):
    expected = rc.extract_cdk_expectations(bedrock_template)
    live_matching = {
        "sentiment_endpoint": {
            "exists": True,
            "endpoint_config_name": expected["sentiment_endpoint_config"]["endpoint_config_name"],
            "memory_size_in_mb": expected["sentiment_endpoint_config"]["memory_size_in_mb"],
            "max_concurrency": expected["sentiment_endpoint_config"]["max_concurrency"],
            "model_image": expected["sentiment_model"]["image"],
            "hf_model_id": expected["sentiment_model"]["hf_model_id"],
        },
        "llm_endpoint": {"exists": False},
        "lambda": {
            "exists": True,
            "runtime": expected["lambda"]["runtime"],
            "handler": expected["lambda"]["handler"],
            "memory_size": expected["lambda"]["memory_size"],
            "timeout": expected["lambda"]["timeout"],
            "env_vars": dict(expected["lambda"]["env_vars"]),
        },
        "api_stage": {
            "exists": True,
            "throttling_rate_limit": expected["api_stage"]["throttling_rate_limit"],
            "throttling_burst_limit": expected["api_stage"]["throttling_burst_limit"],
        },
    }
    items = rc.compare_runtime_state(expected, live_matching)
    assert all(i.matches for i in items)


def test_redact_masks_sensitive_aws_identifiers():
    raw = (
        "arn:aws:iam::123456789012:role/CommunityPulseLambdaRole "
        "https://abc1234567.execute-api.us-east-2.amazonaws.com/prod "
        "abc1234567.execute-api.us-east-2.amazonaws.com account 987654321098"
    )
    cleaned = rc.redact(raw)
    assert "123456789012" not in cleaned
    assert "987654321098" not in cleaned
    assert "abc1234567" not in cleaned
    assert "<redacted-arn>" in cleaned
    assert "<redacted-url>" in cleaned
    assert "<redacted-host>" in cleaned
    assert "<redacted-account>" in cleaned


def test_cli_offline_writes_redacted_reports(tmp_path):
    json_out = tmp_path / "reconcile.json"
    md_out = tmp_path / "reconcile.md"
    code = rc.main(["--offline", "--json-out", str(json_out), "--md-out", str(md_out)])
    assert code == 0
    data = json.loads(json_out.read_text(encoding="utf-8"))
    assert data["mode"] == "offline"
    assert data["synthesized_resource_counts"] == {"bedrock": 21, "sagemaker": 24}
    assert "CDK Reconciliation Report" in md_out.read_text(encoding="utf-8")
