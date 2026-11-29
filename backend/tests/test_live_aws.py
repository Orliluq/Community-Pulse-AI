"""
Live AWS tests. Skipped unless CP_LIVE_AWS=1 and AWS credentials are set.

    CP_LIVE_AWS=1 AWS_REGION=us-east-2 [CP_API_URL=...] pytest backend/tests/test_live_aws.py -v

These call the real SageMaker endpoints (the LLM runs on a billed GPU instance).
"""

import os
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import validate_aws_deployment as v  # noqa: E402

pytestmark = pytest.mark.skipif(os.environ.get("CP_LIVE_AWS") != "1", reason="set CP_LIVE_AWS=1 to run live AWS tests")
REGION = os.environ.get("AWS_REGION", v.EXPECTED_REGION)
API_URL = os.environ.get("CP_API_URL")


def test_identity_and_region():
    v.check_identity(REGION)


def test_sentiment_endpoint_in_service():
    assert v.check_endpoint(REGION, v.SENTIMENT_ENDPOINT, False).startswith("InService")


def test_llm_endpoint_in_service_on_gpu():
    detail = v.check_endpoint(REGION, v.LLM_ENDPOINT, True)
    assert "ml.g" in detail or "ml.p" in detail


def test_real_sentiment_inference():
    v.check_sentiment_inference(REGION)


@pytest.mark.parametrize("size", [10, 50])
def test_real_llm_inference(size):
    v.check_llm_inference(REGION, size)


@pytest.mark.skipif(not API_URL, reason="set CP_API_URL to run the API smoke test")
@pytest.mark.parametrize("size", [10, 50])
def test_api_end_to_end(size):
    v.check_api_end_to_end(API_URL, size)


@pytest.mark.skipif(not API_URL, reason="set CP_API_URL to run the API smoke test")
def test_api_rejects_invalid_payloads():
    v.check_api_rejects_invalid(API_URL)
