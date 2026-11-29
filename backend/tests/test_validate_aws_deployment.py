"""
Unit tests for scripts/validate_aws_deployment.py (no AWS calls).
"""

import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.join(ROOT, "backend", "lambda"))

import validate_aws_deployment as v  # noqa: E402

GOOD_ANALYSIS = {
    "summary": "Residents praise parks but complain about potholes and buses.",
    "main_topics": ["Parks", "Roads"],
    "insights": ["Parks drive satisfaction."],
    "suggested_actions": ["Repair potholes on Main Street."],
}


def api_body(n=4, **overrides):
    labels = ["positive", "positive", "neutral", "negative"] * n
    comments = [{"text": f"c{i}", "label": labels[i], "score": 0.9} for i in range(n)]
    body = {"total_comments": n, "comments": comments, **GOOD_ANALYSIS}
    for label in ("positive", "neutral", "negative"):
        count = sum(c["label"] == label for c in comments)
        body[f"{label}_count"] = count
        body[f"{label}_pct"] = round(count / n * 100, 2)
    body.update(analysis_status="complete", insights_provider="sagemaker")
    body.update(overrides)
    return body


class TestRedact:
    @pytest.mark.parametrize(
        "secret",
        [
            "arn:aws:sagemaker:us-east-2:111122223333:endpoint-config/some-config",
            "https://abcde12345.execute-api.us-east-2.amazonaws.com/prod",
            "abcde12345.execute-api.us-east-2.amazonaws.com",
            "account 111122223333 denied",
        ],
    )
    def test_removes_sensitive_identifiers(self, secret):
        out = v.redact(f"error: {secret}")
        assert "111122223333" not in out
        assert "abcde12345" not in out
        assert "arn:aws" not in out

    def test_keeps_regular_text(self):
        assert v.redact("status InService on ml.g5.xlarge") == "status InService on ml.g5.xlarge"


class TestCheckLlmAnalysis:
    def test_accepts_complete_analysis(self):
        assert v.check_llm_analysis(GOOD_ANALYSIS) == []

    @pytest.mark.parametrize(
        "patch_, expected",
        [
            ({"summary": "No summary available."}, "summary"),
            ({"summary": "short"}, "summary"),
            ({"main_topics": []}, "main_topics is empty"),
            ({"insights": "text"}, "insights must be a list"),
            ({"suggested_actions": [""]}, "suggested_actions must be a list"),
            ({"insights": [f"i{n}" for n in range(11)]}, "at most 10"),
        ],
    )
    def test_rejects_incomplete_analysis(self, patch_, expected):
        problems = v.check_llm_analysis({**GOOD_ANALYSIS, **patch_})
        assert any(expected in p for p in problems)


class TestCheckApiResponse:
    def test_accepts_consistent_body(self):
        assert v.check_api_response(api_body(), 4) == []

    def test_detects_count_mismatch(self):
        assert any("expected 5" in p for p in v.check_api_response(api_body(), 5))

    def test_detects_bad_label_and_score(self):
        body = api_body()
        body["comments"][0].update(label="happy", score=2)
        problems = v.check_api_response(body, 4)
        assert any("invalid label" in p for p in problems)
        assert any("0-1" in p for p in problems)

    def test_detects_bad_percentages(self):
        assert any("percentages" in p for p in v.check_api_response(api_body(positive_pct=90), 4))

    def test_rejects_demo_status(self):
        assert v.check_api_response(api_body(analysis_status="demo"), 4)


def test_make_batch_is_bilingual_and_sized():
    batch = v.make_batch(50)
    assert len(batch) == 50 and len(set(batch)) == 50
    assert any("parque" in c for c in batch) and any("park" in c for c in batch)


class TestLiveChecksMocked:
    def test_identity_rejects_other_region(self):
        with patch.object(v, "_boto", return_value=MagicMock()):
            with pytest.raises(RuntimeError, match="us-east-2"):
                v.check_identity("us-east-1")
            assert "us-east-2" in v.check_identity("us-east-2")

    def test_endpoint_requires_gpu_for_llm(self):
        sm = MagicMock()
        sm.describe_endpoint.return_value = {"EndpointStatus": "InService", "EndpointConfigName": "cfg"}
        sm.describe_endpoint_config.return_value = {"ProductionVariants": [{"InstanceType": "ml.g5.xlarge"}]}
        with patch.object(v, "_boto", return_value=sm):
            assert v.check_endpoint("us-east-2", v.LLM_ENDPOINT, True) == "InService on ml.g5.xlarge"
            sm.describe_endpoint_config.return_value = {"ProductionVariants": [{}]}
            with pytest.raises(RuntimeError, match="GPU"):
                v.check_endpoint("us-east-2", v.LLM_ENDPOINT, True)

    def test_endpoint_not_in_service(self):
        sm = MagicMock()
        sm.describe_endpoint.return_value = {"EndpointStatus": "Failed", "FailureReason": "quota"}
        with patch.object(v, "_boto", return_value=sm):
            with pytest.raises(RuntimeError, match="Failed quota"):
                v.check_endpoint("us-east-2", v.SENTIMENT_ENDPOINT, False)

    def test_llm_inference_uses_real_client_contract(self):
        with patch("sagemaker_llm_client.generate_analysis", return_value=GOOD_ANALYSIS) as gen:
            detail = v.check_llm_inference("us-east-2", 10)
        comments, sentiment, aggregation = gen.call_args.args
        assert len(comments) == 10 and aggregation["total_comments"] == 10
        assert gen.call_args.kwargs["timeout_seconds"] == v.LLM_BUDGET_SECONDS
        assert "10 comments" in detail

    def test_api_end_to_end(self):
        with patch.object(v, "_post", return_value=(200, api_body(10), 4.2)):
            assert "10 comments" in v.check_api_end_to_end("https://example.test/prod", 10)
        with patch.object(v, "_post", return_value=(200, api_body(10, insights_provider="bedrock"), 4.2)):
            with pytest.raises(RuntimeError, match="complete/sagemaker"):
                v.check_api_end_to_end("https://example.test/prod", 10)

    def test_api_rejects_invalid(self):
        with patch.object(v, "_post", return_value=(400, {}, 0.1)):
            assert "4 invalid payloads" in v.check_api_rejects_invalid("https://example.test")
        with patch.object(v, "_post", return_value=(200, {}, 0.1)):
            with pytest.raises(RuntimeError, match="expected HTTP 400"):
                v.check_api_rejects_invalid("https://example.test")


def test_main_stops_without_credentials_and_writes_redacted_report(tmp_path, capsys):
    report = tmp_path / "report.json"
    err = RuntimeError("denied for arn:aws:iam::111122223333:user/x")
    with patch.object(v, "check_identity", side_effect=err):
        assert v.main(["--report", str(report)]) == 1
    text = report.read_text() + capsys.readouterr().out
    assert "111122223333" not in text and "arn:aws" not in text
    assert json.loads(report.read_text())[0]["passed"] is False


def test_main_all_checks_pass(capsys):
    with patch.object(v, "check_identity", return_value="ok"), patch.object(
        v, "check_stack", return_value="ok"
    ), patch.object(v, "check_endpoint", return_value="InService"), patch.object(
        v, "check_sentiment_inference", return_value="ok"
    ), patch.object(v, "check_llm_inference", return_value="ok"), patch.object(
        v, "check_api_end_to_end", return_value="ok"
    ), patch.object(v, "check_api_rejects_invalid", return_value="ok"):
        assert v.main(["--api-url", "https://example.test/prod"]) == 0
    assert "10 passed, 0 failed, 0 skipped" in capsys.readouterr().out


def test_sentiment_inference_accepts_raw_label_ids():
    raw = [{"label": "LABEL_2", "score": 0.98}, {"label": "LABEL_0", "score": 0.95}]
    with patch("sagemaker_client.classify_batch", return_value=raw):
        assert "2 comments classified correctly" in v.check_sentiment_inference("us-east-2")
