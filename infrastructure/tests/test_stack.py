"""
CDK stack unit tests.
"""
import os
import pytest
import aws_cdk as cdk
from aws_cdk.assertions import Template, Match
import sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from stacks.community_pulse_stack import (
    CommunityPulseStack,
    LLM_ENDPOINT_NAME,
    LLM_HF_MODEL_ID,
    SAGEMAKER_ENDPOINT_NAME,
)


@pytest.fixture(scope="module")
def template():
    os.environ["CDK_DEFAULT_ACCOUNT"] = "123456789012"
    os.environ["CDK_DEFAULT_REGION"] = "us-east-2"
    os.environ["BEDROCK_MODEL_ID"] = "amazon.nova-lite-v1:0"
    os.environ.pop("LLM_PROVIDER", None)
    os.environ.pop("LLM_INSTANCE_TYPE", None)

    app = cdk.App()
    stack = CommunityPulseStack(
        app, "TestCommunityPulseStack",
        env=cdk.Environment(account="123456789012", region="us-east-2"),
    )
    return Template.from_stack(stack)


def test_sagemaker_endpoint_exists(template):
    template.has_resource_properties("AWS::SageMaker::Endpoint", {
        "EndpointName": SAGEMAKER_ENDPOINT_NAME,
    })


def test_lambda_function_exists(template):
    template.has_resource_properties("AWS::Lambda::Function", {
        "FunctionName": "community-pulse-analyzer",
        "Runtime": "python3.12",
        "Handler": "handler.lambda_handler",
    })


def test_rest_api_exists(template):
    template.has_resource_properties("AWS::ApiGateway::RestApi", {
        "Name": "community-pulse-api",
    })


def test_llm_endpoint_uses_gpu_instance(template):
    template.has_resource_properties("AWS::SageMaker::Endpoint", {
        "EndpointName": LLM_ENDPOINT_NAME,
    })
    template.has_resource_properties("AWS::SageMaker::EndpointConfig", {
        "ProductionVariants": [Match.object_like({
            "InstanceType": "ml.g5.xlarge",
            "InitialInstanceCount": 1,
        })],
    })
    template.has_resource_properties("AWS::SageMaker::Model", {
        "PrimaryContainer": Match.object_like({
            "Image": Match.string_like_regexp("huggingface-pytorch-tgi-inference"),
            "Environment": Match.object_like({"HF_MODEL_ID": LLM_HF_MODEL_ID}),
        }),
    })


def test_llm_model_and_config_names_are_generated(template):
    for resource_type, name_key in (
        ("AWS::SageMaker::Model", "ModelName"),
        ("AWS::SageMaker::EndpointConfig", "EndpointConfigName"),
    ):
        llm_resources = [
            r for r in template.find_resources(resource_type).values()
            if "TGI" in str(r) or "tgi" in str(r) or "ml.g5" in str(r)
        ]
        assert llm_resources
        assert all(name_key not in r["Properties"] for r in llm_resources)


def test_lambda_points_to_llm_endpoint(template):
    template.has_resource_properties("AWS::Lambda::Function", {
        "Environment": {
            "Variables": Match.object_like({
                "LLM_PROVIDER": "sagemaker",
                "LLM_ENDPOINT_NAME": LLM_ENDPOINT_NAME,
            }),
        },
    })


def test_bedrock_provider_skips_llm_endpoint(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "bedrock")
    app = cdk.App()
    stack = CommunityPulseStack(
        app, "BedrockCommunityPulseStack",
        env=cdk.Environment(account="123456789012", region="us-east-2"),
    )
    bedrock_template = Template.from_stack(stack)
    bedrock_template.resource_count_is("AWS::SageMaker::Endpoint", 1)
    bedrock_template.has_resource_properties("AWS::Lambda::Function", {
        "Environment": {
            "Variables": Match.object_like({"LLM_PROVIDER": "bedrock"}),
        },
    })


def test_invalid_provider_rejected(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    with pytest.raises(ValueError):
        CommunityPulseStack(
            cdk.App(), "InvalidStack",
            env=cdk.Environment(account="123456789012", region="us-east-2"),
        )
