#!/usr/bin/env python3
"""
Read-only CDK & CloudFormation reconciliation tool for Community Pulse AI.

Compares the local CDK stack against:
  1. Synthesized baselines (``LLM_PROVIDER=bedrock`` vs ``LLM_PROVIDER=sagemaker``)
     and static replacement/drift risks (offline mode, no AWS credentials needed).
  2. Live AWS CloudFormation stack template + drift detection (read-only).
  3. Live AWS runtime resource configurations (SageMaker endpoint/config/model,
     Lambda function configuration, API Gateway stage throttling) to catch
     out-of-band manual/CLI updates that ``cdk diff`` alone cannot detect.
  4. Optional reproducible ``cdk diff`` invocation using the active Python
     interpreter (never runs ``cdk deploy``).

Output is redacted so ARNs, 12-digit account IDs, URLs and execute-api
hostnames are never printed or written to report files.

Usage:
  # Offline static audit & reproducible cdk diff commands (no AWS credentials):
  python scripts/reconcile_cdk.py --offline

  # Live read-only reconciliation against deployed AWS resources:
  export AWS_REGION=us-east-2
  python scripts/reconcile_cdk.py --llm-provider bedrock [--run-cdk-diff] \
      [--json-out out.json] [--md-out out.md]
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
INFRA_DIR = REPO_ROOT / "infrastructure"

EXPECTED_REGION = "us-east-2"
STACK_NAME = "CommunityPulseStack"
DEFAULT_OFFLINE_ACCOUNT = "123456789012"
DEFAULT_BEDROCK_MODEL_ID = "amazon.nova-lite-v1:0"
DEFAULT_LLM_INSTANCE_TYPE = "ml.g5.xlarge"
LAMBDA_SOURCE_DIR = REPO_ROOT / "backend" / "lambda"

SENTIMENT_ENDPOINT = "community-pulse-sentiment"
LLM_ENDPOINT = "community-pulse-insights-llm"
LAMBDA_FUNCTION_NAME = "community-pulse-analyzer"
API_NAME = "community-pulse-api"
API_STAGE = "prod"

# CloudFormation resource types whose hardcoded physical names block
# replacement updates (CloudFormation cannot create the replacement resource
# before deleting the old one when the physical name is fixed).
REPLACEMENT_SENSITIVE_NAME_PROPS: dict[str, tuple[str, str]] = {
    "AWS::SageMaker::Model": (
        "ModelName",
        "Changing image, HF_MODEL_ID, or container env requires replacement; "
        "a hardcoded ModelName causes CloudFormation replacement to fail.",
    ),
    "AWS::SageMaker::EndpointConfig": (
        "EndpointConfigName",
        "Changing serverless memory, concurrency, instance type, or model requires "
        "replacement; a hardcoded EndpointConfigName causes CloudFormation replacement to fail.",
    ),
}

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


def redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, list):
        return [redact_obj(item) for item in obj]
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    return obj


@dataclass
class AuditFinding:
    severity: str  # "high" | "medium" | "info"
    logical_id: str
    resource_type: str
    code: str
    message: str


@dataclass
class RuntimeDriftItem:
    resource: str
    field: str
    cdk_expected: Any
    aws_actual: Any
    matches: bool
    note: str = ""


@dataclass
class TemplateDiffSummary:
    added_resources: list[dict[str, str]] = field(default_factory=list)
    removed_resources: list[dict[str, str]] = field(default_factory=list)
    modified_resources: list[dict[str, Any]] = field(default_factory=list)
    added_outputs: list[str] = field(default_factory=list)
    removed_outputs: list[str] = field(default_factory=list)
    modified_outputs: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# CDK Synthesis (pure local, no AWS network calls)
# ---------------------------------------------------------------------------

def synthesize_template(
    *,
    llm_provider: str = "bedrock",
    region: str = EXPECTED_REGION,
    account: str = DEFAULT_OFFLINE_ACCOUNT,
    bedrock_model_id: str = "amazon.nova-lite-v1:0",
    llm_instance_type: str = "ml.g5.xlarge",
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Synthesize CommunityPulseStack into a temporary directory and return its template JSON."""
    py = python_executable or sys.executable
    with tempfile.TemporaryDirectory(prefix="cp-cdk-synth-") as tmpdir:
        env = os.environ.copy()
        env.update(
            {
                "CDK_OUTDIR": tmpdir,
                "CDK_DEFAULT_ACCOUNT": account,
                "CDK_DEFAULT_REGION": region,
                "LLM_PROVIDER": llm_provider,
                "BEDROCK_MODEL_ID": bedrock_model_id,
                "LLM_INSTANCE_TYPE": llm_instance_type,
            }
        )
        proc = subprocess.run(
            [py, str(INFRA_DIR / "app.py")],
            cwd=str(INFRA_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"CDK synthesis failed (exit {proc.returncode}): "
                f"{redact(proc.stderr.strip() or proc.stdout.strip())}"
            )
        template_path = Path(tmpdir) / f"{STACK_NAME}.template.json"
        if not template_path.exists():
            raise FileNotFoundError(f"Expected synthesized template at {template_path}")
        return json.loads(template_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Static CDK Audit & Template Diff (pure; unit-tested without AWS)
# ---------------------------------------------------------------------------

def audit_template(template: dict[str, Any], *, target_region: str = EXPECTED_REGION) -> list[AuditFinding]:
    """Identify hardcoded physical names and regional assumptions that complicate reconciliation."""
    findings: list[AuditFinding] = []
    resources = template.get("Resources", {})

    for logical_id, res in sorted(resources.items()):
        res_type = res.get("Type", "")
        props = res.get("Properties", {})

        if res_type in REPLACEMENT_SENSITIVE_NAME_PROPS:
            prop_name, reason = REPLACEMENT_SENSITIVE_NAME_PROPS[res_type]
            if prop_name in props and isinstance(props[prop_name], str):
                findings.append(
                    AuditFinding(
                        severity="high",
                        logical_id=logical_id,
                        resource_type=res_type,
                        code="HARDCODED_REPLACEMENT_NAME",
                        message=f"{prop_name}={props[prop_name]!r} is hardcoded. {reason}",
                    )
                )

        if res_type == "AWS::SageMaker::Model":
            image = str(props.get("PrimaryContainer", {}).get("Image", ""))
            region_match = re.search(r"\.dkr\.ecr\.([a-z0-9-]+)\.amazonaws\.com/", image)
            if region_match and region_match.group(1) != target_region:
                findings.append(
                    AuditFinding(
                        severity="medium",
                        logical_id=logical_id,
                        resource_type=res_type,
                        code="ECR_REGION_MISMATCH",
                        message=(
                            f"Container image targets region {region_match.group(1)!r}, "
                            f"which differs from target region {target_region!r}."
                        ),
                    )
                )

        if res_type == "AWS::SageMaker::EndpointConfig":
            for variant in props.get("ProductionVariants", []):
                inst = variant.get("InstanceType", "")
                if isinstance(inst, str) and inst.startswith(("ml.g", "ml.p")):
                    findings.append(
                        AuditFinding(
                            severity="info",
                            logical_id=logical_id,
                            resource_type=res_type,
                            code="GPU_ENDPOINT_COST",
                            message=(
                                f"Configures hourly GPU instance {inst!r} "
                                "(requires SageMaker GPU quota and accrues cost while InService)."
                            ),
                        )
                    )

    return findings


_CDK_ASSET_ZIP_RE = re.compile(r"^[0-9a-f]{64}\.zip$")


def _normalise_for_diff(value: Any, *, key: str | None = None) -> Any:
    """Normalise noisy CDK asset zip hashes when comparing CloudFormation properties."""
    if isinstance(value, dict):
        return {k: _normalise_for_diff(v, key=k) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [_normalise_for_diff(v) for v in value]
    if key == "S3Key" and isinstance(value, str) and _CDK_ASSET_ZIP_RE.match(value):
        return "<cdk-asset-zip>"
    return value


def diff_templates(
    deployed: dict[str, Any],
    synthesized: dict[str, Any],
) -> TemplateDiffSummary:
    """Compare two CloudFormation templates (deployed vs synthesized) at resource/property level."""
    dep_res = deployed.get("Resources", {})
    syn_res = synthesized.get("Resources", {})

    summary = TemplateDiffSummary()

    for lid in sorted(set(syn_res) - set(dep_res)):
        summary.added_resources.append(
            {"logical_id": lid, "type": syn_res[lid].get("Type", "Unknown")}
        )

    for lid in sorted(set(dep_res) - set(syn_res)):
        summary.removed_resources.append(
            {"logical_id": lid, "type": dep_res[lid].get("Type", "Unknown")}
        )

    for lid in sorted(set(dep_res) & set(syn_res)):
        dep_props = dep_res[lid].get("Properties", {})
        syn_props = syn_res[lid].get("Properties", {})
        changed_keys: list[str] = []
        for key in sorted(set(dep_props) | set(syn_props)):
            if _normalise_for_diff(dep_props.get(key)) != _normalise_for_diff(syn_props.get(key)):
                changed_keys.append(key)
        if dep_res[lid].get("Type") != syn_res[lid].get("Type") or changed_keys:
            summary.modified_resources.append(
                {
                    "logical_id": lid,
                    "type": syn_res[lid].get("Type", "Unknown"),
                    "changed_properties": changed_keys,
                }
            )

    dep_out = deployed.get("Outputs", {})
    syn_out = synthesized.get("Outputs", {})
    summary.added_outputs = sorted(set(syn_out) - set(dep_out))
    summary.removed_outputs = sorted(set(dep_out) - set(syn_out))
    summary.modified_outputs = sorted(
        k for k in (set(dep_out) & set(syn_out))
        if _normalise_for_diff(dep_out[k]) != _normalise_for_diff(syn_out[k])
    )
    return summary


def _hash_file_map(file_map: dict[str, bytes]) -> str:
    """Deterministic SHA-256 over normalized POSIX relative paths and file contents."""
    hasher = hashlib.sha256()
    for rel_path in sorted(file_map):
        hasher.update(rel_path.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(hashlib.sha256(file_map[rel_path]).digest())
        hasher.update(b"\n")
    return hasher.hexdigest()


def _is_lambda_source_member(rel_posix_path: str) -> bool:
    parts = [p for p in rel_posix_path.split("/") if p]
    if not parts or any(p == "__pycache__" for p in parts):
        return False
    name = parts[-1]
    return name.endswith(".py") or name == "requirements.txt"


def compute_local_lambda_files_sha256(lambda_dir: Path = LAMBDA_SOURCE_DIR) -> str:
    """Hash local Lambda source files (ignoring __pycache__ / .pyc and zip metadata)."""
    file_map: dict[str, bytes] = {}
    for path in sorted(lambda_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(lambda_dir).as_posix()
        if _is_lambda_source_member(rel):
            file_map[rel] = path.read_bytes()
    return _hash_file_map(file_map)


def compute_zip_files_sha256(zip_bytes: bytes) -> str:
    """Hash Lambda source files inside a deployed Lambda zip package."""
    file_map: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = info.filename.lstrip("./")
            if _is_lambda_source_member(rel):
                file_map[rel] = zf.read(info)
    return _hash_file_map(file_map)


def extract_cdk_expectations(
    template: dict[str, Any],
    *,
    lambda_dir: Path = LAMBDA_SOURCE_DIR,
) -> dict[str, Any]:
    """Extract key expected runtime fields from a synthesized CommunityPulseStack template."""
    resources = template.get("Resources", {})
    expected: dict[str, Any] = {
        "sentiment_model": {},
        "sentiment_endpoint_config": {},
        "sentiment_endpoint": {},
        "llm_endpoint": None,
        "lambda": {},
        "api_stage": {},
    }

    for res in resources.values():
        res_type = res.get("Type")
        props = res.get("Properties", {})

        if res_type == "AWS::SageMaker::Model":
            container = props.get("PrimaryContainer", {})
            env = container.get("Environment", {})
            if props.get("ModelName") == "community-pulse-sentiment-model" or env.get("HF_TASK") == "text-classification":
                expected["sentiment_model"] = {
                    "model_name": props.get("ModelName"),
                    "image": container.get("Image"),
                    "hf_model_id": env.get("HF_MODEL_ID"),
                    "hf_task": env.get("HF_TASK"),
                }

        elif res_type == "AWS::SageMaker::EndpointConfig":
            variants = props.get("ProductionVariants", [])
            if variants and "ServerlessConfig" in variants[0]:
                sc = variants[0]["ServerlessConfig"]
                expected["sentiment_endpoint_config"] = {
                    "endpoint_config_name": props.get("EndpointConfigName"),
                    "model_name": variants[0].get("ModelName"),
                    "memory_size_in_mb": sc.get("MemorySizeInMB"),
                    "max_concurrency": sc.get("MaxConcurrency"),
                }

        elif res_type == "AWS::SageMaker::Endpoint":
            ep_name = props.get("EndpointName")
            if ep_name == SENTIMENT_ENDPOINT:
                expected["sentiment_endpoint"] = {
                    "endpoint_name": ep_name,
                    "endpoint_config_name": props.get("EndpointConfigName"),
                }
            elif ep_name == LLM_ENDPOINT:
                expected["llm_endpoint"] = {"endpoint_name": ep_name}

        elif res_type == "AWS::Lambda::Function" and props.get("FunctionName") == LAMBDA_FUNCTION_NAME:
            expected["lambda"] = {
                "function_name": props.get("FunctionName"),
                "runtime": props.get("Runtime"),
                "handler": props.get("Handler"),
                "memory_size": props.get("MemorySize"),
                "timeout": props.get("Timeout"),
                "env_vars": dict(sorted(props.get("Environment", {}).get("Variables", {}).items())),
                "code_files_sha256": (
                    compute_local_lambda_files_sha256(lambda_dir)
                    if lambda_dir.is_dir()
                    else None
                ),
            }

        elif res_type == "AWS::ApiGateway::Stage" and props.get("StageName") == API_STAGE:
            method_settings = props.get("MethodSettings", [])
            rate = method_settings[0].get("ThrottlingRateLimit") if method_settings else None
            burst = method_settings[0].get("ThrottlingBurstLimit") if method_settings else None
            expected["api_stage"] = {
                "stage_name": API_STAGE,
                "throttling_rate_limit": rate,
                "throttling_burst_limit": burst,
            }

    return expected


def compare_runtime_state(
    cdk_expected: dict[str, Any],
    live_state: dict[str, Any],
) -> list[RuntimeDriftItem]:
    """Compare expected CDK runtime properties against live AWS resource descriptions."""
    items: list[RuntimeDriftItem] = []

    def _add(resource: str, field_name: str, exp: Any, act: Any, note: str = "") -> None:
        items.append(
            RuntimeDriftItem(
                resource=resource,
                field=field_name,
                cdk_expected=redact_obj(exp),
                aws_actual=redact_obj(act),
                matches=(exp == act),
                note=note,
            )
        )

    # 1. Sentiment SageMaker endpoint + config + model
    live_sm = live_state.get("sentiment_endpoint", {})
    exp_ep = cdk_expected.get("sentiment_endpoint", {})
    exp_cfg = cdk_expected.get("sentiment_endpoint_config", {})
    exp_mdl = cdk_expected.get("sentiment_model", {})

    if live_sm.get("exists"):
        _add(
            SENTIMENT_ENDPOINT,
            "EndpointConfigName",
            exp_cfg.get("endpoint_config_name"),
            live_sm.get("endpoint_config_name"),
            "Differs if endpoint config was updated manually via AWS CLI/console.",
        )
        _add(
            SENTIMENT_ENDPOINT,
            "ServerlessConfig.MemorySizeInMB",
            exp_cfg.get("memory_size_in_mb"),
            live_sm.get("memory_size_in_mb"),
        )
        _add(
            SENTIMENT_ENDPOINT,
            "ServerlessConfig.MaxConcurrency",
            exp_cfg.get("max_concurrency"),
            live_sm.get("max_concurrency"),
        )
        _add(
            SENTIMENT_ENDPOINT,
            "Model.Image",
            exp_mdl.get("image"),
            live_sm.get("model_image"),
        )
        _add(
            SENTIMENT_ENDPOINT,
            "Model.HF_MODEL_ID",
            exp_mdl.get("hf_model_id"),
            live_sm.get("hf_model_id"),
        )
    else:
        _add(SENTIMENT_ENDPOINT, "exists", bool(exp_ep), False, "Sentiment endpoint not found in AWS.")

    # 2. LLM SageMaker endpoint presence
    live_llm = live_state.get("llm_endpoint", {})
    if live_llm.get("error"):
        items.append(
            RuntimeDriftItem(
                resource=LLM_ENDPOINT,
                field="exists",
                cdk_expected=cdk_expected.get("llm_endpoint") is not None,
                aws_actual=redact(f"ERROR: {live_llm['error']}"),
                matches=False,
                note="Could not verify LLM endpoint status in AWS.",
            )
        )
    else:
        _add(
            LLM_ENDPOINT,
            "exists",
            cdk_expected.get("llm_endpoint") is not None,
            bool(live_llm.get("exists")),
            "Present in CDK only when LLM_PROVIDER=sagemaker.",
        )

    # 3. Lambda configuration
    live_fn = live_state.get("lambda", {})
    exp_fn = cdk_expected.get("lambda", {})
    if live_fn.get("exists"):
        for field_key, label in (
            ("runtime", "Runtime"),
            ("handler", "Handler"),
            ("memory_size", "MemorySize"),
            ("timeout", "Timeout"),
        ):
            _add(LAMBDA_FUNCTION_NAME, label, exp_fn.get(field_key), live_fn.get(field_key))
        _add(
            LAMBDA_FUNCTION_NAME,
            "Environment.Variables",
            exp_fn.get("env_vars", {}),
            dict(sorted((live_fn.get("env_vars") or {}).items())),
            "Manual CLI updates or provider switches show up here.",
        )
        if live_fn.get("code_fetch_error"):
            items.append(
                RuntimeDriftItem(
                    resource=LAMBDA_FUNCTION_NAME,
                    field="Code.FilesSha256",
                    cdk_expected=exp_fn.get("code_files_sha256"),
                    aws_actual=redact(f"ERROR: {live_fn['code_fetch_error']}"),
                    matches=False,
                    note="Could not inspect deployed Lambda package contents.",
                )
            )
        else:
            _add(
                LAMBDA_FUNCTION_NAME,
                "Code.FilesSha256",
                exp_fn.get("code_files_sha256"),
                live_fn.get("code_files_sha256"),
                "Detects out-of-band CLI code-only Lambda updates.",
            )
    else:
        _add(LAMBDA_FUNCTION_NAME, "exists", True, False, "Lambda function not found in AWS.")

    # 4. API Gateway stage throttling
    live_api = live_state.get("api_stage", {})
    exp_api = cdk_expected.get("api_stage", {})
    if live_api.get("exists"):
        _add(
            f"{API_NAME}/{API_STAGE}",
            "ThrottlingRateLimit",
            exp_api.get("throttling_rate_limit"),
            live_api.get("throttling_rate_limit"),
        )
        _add(
            f"{API_NAME}/{API_STAGE}",
            "ThrottlingBurstLimit",
            exp_api.get("throttling_burst_limit"),
            live_api.get("throttling_burst_limit"),
        )
    else:
        _add(f"{API_NAME}/{API_STAGE}", "exists", True, False, "API Gateway stage not found in AWS.")

    return items


# ---------------------------------------------------------------------------
# Reproducible cdk diff command builder & optional runner
# ---------------------------------------------------------------------------

def build_cdk_diff_command(
    *,
    llm_provider: str,
    region: str,
    bedrock_model_id: str | None = None,
    llm_instance_type: str | None = None,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Return a strictly read-only, reproducible shell command and argv for ``cdk diff``."""
    py = python_executable or sys.executable
    cdk_bin = shutil.which("cdk")
    app_arg = f"{shlex.quote(py)} app.py"
    if cdk_bin:
        argv = [cdk_bin, "diff", STACK_NAME, "--no-change-set", "--app", app_arg]
        cli_display = f"cdk diff {STACK_NAME} --no-change-set --app {shlex.quote(app_arg)}"
    else:
        argv = ["npx", "--yes", "aws-cdk@2", "diff", STACK_NAME, "--no-change-set", "--app", app_arg]
        cli_display = (
            f"npx --yes aws-cdk@2 diff {STACK_NAME} --no-change-set --app {shlex.quote(app_arg)}"
        )

    env_parts = [
        f"AWS_REGION={shlex.quote(region)}",
        f"AWS_DEFAULT_REGION={shlex.quote(region)}",
        f"CDK_DEFAULT_REGION={shlex.quote(region)}",
        f"LLM_PROVIDER={shlex.quote(llm_provider)}",
    ]
    if bedrock_model_id and bedrock_model_id != DEFAULT_BEDROCK_MODEL_ID:
        env_parts.append(f"BEDROCK_MODEL_ID={shlex.quote(bedrock_model_id)}")
    if llm_instance_type and llm_instance_type != DEFAULT_LLM_INSTANCE_TYPE:
        env_parts.append(f"LLM_INSTANCE_TYPE={shlex.quote(llm_instance_type)}")

    shell_cmd = f"cd infrastructure && {' '.join(env_parts)} {cli_display}"
    return {"argv": argv, "shell_command": shell_cmd}


def run_cdk_diff(
    *,
    llm_provider: str,
    region: str,
    account: str,
    bedrock_model_id: str = DEFAULT_BEDROCK_MODEL_ID,
    llm_instance_type: str = DEFAULT_LLM_INSTANCE_TYPE,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Execute strictly read-only ``cdk diff --no-change-set`` and return redacted output."""
    cmd_info = build_cdk_diff_command(
        llm_provider=llm_provider,
        region=region,
        bedrock_model_id=bedrock_model_id,
        llm_instance_type=llm_instance_type,
        python_executable=python_executable,
    )
    env = os.environ.copy()
    env.update(
        {
            "AWS_REGION": region,
            "AWS_DEFAULT_REGION": region,
            "CDK_DEFAULT_ACCOUNT": account,
            "CDK_DEFAULT_REGION": region,
            "LLM_PROVIDER": llm_provider,
            "BEDROCK_MODEL_ID": bedrock_model_id,
            "LLM_INSTANCE_TYPE": llm_instance_type,
        }
    )
    with tempfile.TemporaryDirectory(prefix="cp-cdk-diff-") as tmpdir:
        env["CDK_OUTDIR"] = tmpdir
        proc = subprocess.run(
            cmd_info["argv"],
            cwd=str(INFRA_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    return {
        "command": cmd_info["shell_command"],
        "exit_code": proc.returncode,
        "stdout": redact(proc.stdout),
        "stderr": redact(proc.stderr),
    }


# ---------------------------------------------------------------------------
# Live AWS read-only inspection (requires credentials; zero mutations)
# ---------------------------------------------------------------------------

def _is_sagemaker_endpoint_not_found(exc: Exception) -> bool:
    """Return True only when SageMaker explicitly reports the endpoint does not exist."""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        err = response.get("Error", {})
        code = err.get("Code", "")
        msg = str(err.get("Message", ""))
        if code == "ValidationException" and "could not find endpoint" in msg.lower():
            return True
    return False


def compute_live_exit_code(live_section: dict[str, Any]) -> int:
    """Return 0 only when all live AWS checks succeeded with zero drift or template diff."""
    stack = live_section.get("stack", {})
    if not stack.get("exists") or stack.get("error"):
        return 1

    cfn_drift = live_section.get("cloudformation_drift", {})
    if (
        cfn_drift.get("detection_status") == "DETECTION_FAILED"
        or cfn_drift.get("status") in ("DRIFTED", "UNKNOWN")
        or bool(cfn_drift.get("drifted_resources"))
    ):
        return 1

    tpl_diff = live_section.get("template_diff")
    if tpl_diff is None:
        return 1
    if any(
        tpl_diff.get(k)
        for k in (
            "added_resources",
            "removed_resources",
            "modified_resources",
            "added_outputs",
            "removed_outputs",
            "modified_outputs",
        )
    ):
        return 1

    if any(not item.get("matches") for item in live_section.get("runtime_drift", [])):
        return 1

    cdk_diff = live_section.get("cdk_diff")
    if cdk_diff is not None and cdk_diff.get("exit_code", 1) != 0:
        return 1

    return 0


def _boto(service: str, region: str):
    import boto3

    return boto3.client(service, region_name=region)


def fetch_live_aws_state(region: str, *, detect_drift: bool = True) -> dict[str, Any]:
    """Read live CloudFormation, SageMaker, Lambda, and API Gateway state (strictly read-only)."""
    sts = _boto("sts", region)
    identity = sts.get_caller_identity()
    account = identity["Account"]

    cfn = _boto("cloudformation", region)
    stack_info: dict[str, Any] = {"exists": False}
    deployed_template: dict[str, Any] | None = None
    drift_summary: dict[str, Any] = {"status": "NOT_RUN", "drifted_resources": []}

    try:
        stacks = cfn.describe_stacks(StackName=STACK_NAME)["Stacks"]
        if stacks:
            s = stacks[0]
            stack_info = {
                "exists": True,
                "stack_status": s.get("StackStatus"),
                "last_updated_time": str(s.get("LastUpdatedTime") or s.get("CreationTime") or ""),
                "outputs": {o["OutputKey"]: redact(str(o.get("OutputValue", ""))) for o in s.get("Outputs", [])},
            }
            tpl_resp = cfn.get_template(StackName=STACK_NAME, TemplateStage="Original")
            raw_body = tpl_resp.get("TemplateBody")
            if isinstance(raw_body, str):
                deployed_template = json.loads(raw_body)
            elif isinstance(raw_body, dict):
                deployed_template = raw_body

            if detect_drift:
                drift_id = cfn.detect_stack_drift(StackName=STACK_NAME)["StackDriftDetectionId"]
                for _ in range(30):
                    status_resp = cfn.describe_stack_drift_detection_status(StackDriftDetectionId=drift_id)
                    if status_resp.get("DetectionStatus") != "DETECTION_IN_PROGRESS":
                        drift_summary["detection_status"] = status_resp.get("DetectionStatus")
                        drift_summary["status"] = status_resp.get("StackDriftStatus", "UNKNOWN")
                        break
                    time.sleep(2)
                drifts = cfn.describe_stack_resource_drifts(
                    StackName=STACK_NAME,
                    StackResourceDriftStatusFilters=["MODIFIED", "DELETED"],
                ).get("StackResourceDrifts", [])
                drift_summary["drifted_resources"] = [
                    {
                        "logical_id": d.get("LogicalResourceId"),
                        "type": d.get("ResourceType"),
                        "status": d.get("StackResourceDriftStatus"),
                        "property_differences": [
                            {
                                "path": pd.get("PropertyPath"),
                                "difference_type": pd.get("DifferenceType"),
                            }
                            for pd in d.get("PropertyDifferences", [])
                        ],
                    }
                    for d in drifts
                ]
    except Exception as exc:  # noqa: BLE001
        stack_info["error"] = redact(f"{type(exc).__name__}: {exc}")

    # SageMaker live endpoints
    sm = _boto("sagemaker", region)
    sentiment_live: dict[str, Any] = {"exists": False}
    try:
        ep = sm.describe_endpoint(EndpointName=SENTIMENT_ENDPOINT)
        cfg_name = ep["EndpointConfigName"]
        cfg = sm.describe_endpoint_config(EndpointConfigName=cfg_name)
        variant = cfg["ProductionVariants"][0]
        model_name = variant["ModelName"]
        model = sm.describe_model(ModelName=model_name)
        container = model.get("PrimaryContainer", {})
        env = container.get("Environment", {})
        serverless = variant.get("ServerlessConfig", {})
        sentiment_live = {
            "exists": True,
            "status": ep.get("EndpointStatus"),
            "endpoint_config_name": cfg_name,
            "model_name": model_name,
            "memory_size_in_mb": serverless.get("MemorySizeInMB"),
            "max_concurrency": serverless.get("MaxConcurrency"),
            "instance_type": variant.get("InstanceType"),
            "model_image": container.get("Image"),
            "hf_model_id": env.get("HF_MODEL_ID"),
            "hf_task": env.get("HF_TASK"),
        }
    except Exception as exc:  # noqa: BLE001
        sentiment_live["error"] = redact(f"{type(exc).__name__}: {exc}")

    llm_live: dict[str, Any] = {"exists": False}
    try:
        ep = sm.describe_endpoint(EndpointName=LLM_ENDPOINT)
        llm_live = {
            "exists": True,
            "status": ep.get("EndpointStatus"),
            "endpoint_config_name": ep.get("EndpointConfigName"),
        }
    except Exception as exc:  # noqa: BLE001
        if _is_sagemaker_endpoint_not_found(exc):
            llm_live = {"exists": False}
        else:
            llm_live = {
                "exists": None,
                "error": redact(f"{type(exc).__name__}: {exc}"),
            }

    # Lambda live configuration & deployed package hash
    lmb = _boto("lambda", region)
    lambda_live: dict[str, Any] = {"exists": False}
    try:
        fn_resp = lmb.get_function(FunctionName=LAMBDA_FUNCTION_NAME)
        fn = fn_resp.get("Configuration", {})
        code_files_sha256: str | None = None
        code_fetch_error: str | None = None
        code_location = fn_resp.get("Code", {}).get("Location")
        if code_location:
            try:
                with urllib.request.urlopen(code_location, timeout=30) as resp:
                    code_files_sha256 = compute_zip_files_sha256(resp.read())
            except Exception as exc:  # noqa: BLE001
                code_fetch_error = redact(f"{type(exc).__name__}: {exc}")
        else:
            code_fetch_error = "Lambda GetFunction response omitted Code.Location"
        lambda_live = {
            "exists": True,
            "runtime": fn.get("Runtime"),
            "handler": fn.get("Handler"),
            "memory_size": fn.get("MemorySize"),
            "timeout": fn.get("Timeout"),
            "last_modified": fn.get("LastModified"),
            "code_sha256": fn.get("CodeSha256"),
            "code_files_sha256": code_files_sha256,
            "code_fetch_error": code_fetch_error,
            "env_vars": fn.get("Environment", {}).get("Variables", {}),
        }
    except Exception as exc:  # noqa: BLE001
        lambda_live["error"] = redact(f"{type(exc).__name__}: {exc}")

    # API Gateway live stage
    apigw = _boto("apigateway", region)
    api_live: dict[str, Any] = {"exists": False}
    try:
        apis = apigw.get_rest_apis(limit=500).get("items", [])
        match = next((a for a in apis if a.get("name") == API_NAME), None)
        if match:
            stage = apigw.get_stage(restApiId=match["id"], stageName=API_STAGE)
            settings = stage.get("methodSettings", {}).get("*/*", {})
            api_live = {
                "exists": True,
                "stage_name": API_STAGE,
                "throttling_rate_limit": settings.get("throttlingRateLimit"),
                "throttling_burst_limit": settings.get("throttlingBurstLimit"),
            }
    except Exception as exc:  # noqa: BLE001
        api_live["error"] = redact(f"{type(exc).__name__}: {exc}")

    return {
        "account": account,
        "region": region,
        "stack": stack_info,
        "deployed_template": deployed_template,
        "cloudformation_drift": drift_summary,
        "runtime": {
            "sentiment_endpoint": sentiment_live,
            "llm_endpoint": llm_live,
            "lambda": lambda_live,
            "api_stage": api_live,
        },
    }


# ---------------------------------------------------------------------------
# Report formatting
# ---------------------------------------------------------------------------

def render_markdown_report(report: dict[str, Any]) -> str:
    lines: list[str] = [
        "# CDK Reconciliation Report — Community Pulse AI",
        "",
        f"- **Generated (UTC):** `{report['generated_at_utc']}`",
        f"- **Mode:** `{report['mode']}`",
        f"- **Region:** `{report['region']}`",
        f"- **Target `LLM_PROVIDER`:** `{report['llm_provider']}`",
        "",
        "## 1. Static CDK Audit Findings",
        "",
    ]

    findings = report.get("audit_findings", [])
    if not findings:
        lines.append("No static audit findings.")
    else:
        lines.append("| Severity | Logical ID | Type | Code | Detail |")
        lines.append("|---|---|---|---|---|")
        for f in findings:
            lines.append(
                f"| `{f['severity']}` | `{f['logical_id']}` | `{f['resource_type']}` | `{f['code']}` | {f['message']} |"
            )

    if "provider_diff_bedrock_to_sagemaker" in report:
        pdiff = report["provider_diff_bedrock_to_sagemaker"]
        lines.extend(
            [
                "",
                "## 2. Synthesized Delta: `LLM_PROVIDER=bedrock` -> `LLM_PROVIDER=sagemaker`",
                "",
                f"- Added resources: **{len(pdiff['added_resources'])}** "
                + (
                    "(" + ", ".join(f"`{r['logical_id']}`" for r in pdiff["added_resources"]) + ")"
                    if pdiff["added_resources"]
                    else ""
                ),
                f"- Removed resources: **{len(pdiff['removed_resources'])}**",
                f"- Modified resources: **{len(pdiff['modified_resources'])}** "
                + (
                    "("
                    + ", ".join(
                        f"`{r['logical_id']}` [{', '.join(r['changed_properties'])}]"
                        for r in pdiff["modified_resources"]
                    )
                    + ")"
                    if pdiff["modified_resources"]
                    else ""
                ),
                f"- Added outputs: **{len(pdiff['added_outputs'])}** "
                + (f"({', '.join(f'`{o}`' for o in pdiff['added_outputs'])})" if pdiff["added_outputs"] else ""),
            ]
        )

    if "live_reconciliation" in report:
        live = report["live_reconciliation"]
        lines.extend(["", "## 3. Live AWS vs CDK Reconciliation", ""])
        stack = live.get("stack", {})
        lines.append(f"- CloudFormation stack `{STACK_NAME}` exists: **{stack.get('exists')}** (status: `{stack.get('stack_status', 'N/A')}`)")
        drift = live.get("cloudformation_drift", {})
        lines.append(f"- CloudFormation drift status: `{drift.get('status', 'N/A')}` ({len(drift.get('drifted_resources', []))} drifted resources)")

        tpl_diff = live.get("template_diff")
        if tpl_diff:
            lines.extend(
                [
                    f"- Deployed CFN template vs synthesized CDK: "
                    f"+{len(tpl_diff['added_resources'])} added, "
                    f"-{len(tpl_diff['removed_resources'])} removed, "
                    f"~{len(tpl_diff['modified_resources'])} modified",
                ]
            )

        rt = live.get("runtime_drift", [])
        if rt:
            lines.extend(
                [
                    "",
                    "### Runtime Resource Checks (detects out-of-band CLI/console edits)",
                    "",
                    "| Resource | Field | Match | CDK Expected | AWS Actual |",
                    "|---|---|---|---|---|",
                ]
            )
            for item in rt:
                icon = "OK" if item["matches"] else "DRIFT"
                lines.append(
                    f"| `{item['resource']}` | `{item['field']}` | **{icon}** | "
                    f"`{json.dumps(item['cdk_expected'], ensure_ascii=False)}` | "
                    f"`{json.dumps(item['aws_actual'], ensure_ascii=False)}` |"
                )

    lines.extend(
        [
            "",
            "## Reproducible `cdk diff` Commands (Read-Only)",
            "",
            "```bash",
            "# 1. Compare against current deployed baseline (no GPU endpoint):",
            report["reproducible_commands"]["bedrock"],
            "",
            "# 2. Preview planned SageMaker GPU LLM rollout (only after baseline is reconciled):",
            report["reproducible_commands"]["sagemaker"],
            "```",
            "",
        ]
    )
    return redact("\n".join(lines))


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Run static CDK synthesis audit and bedrock-vs-sagemaker diff without AWS credentials.",
    )
    parser.add_argument(
        "--llm-provider",
        choices=("bedrock", "sagemaker"),
        default="bedrock",
        help="Provider to synthesize for reconciliation (default: bedrock to match deployed baseline).",
    )
    parser.add_argument(
        "--region",
        default=os.environ.get("AWS_REGION", os.environ.get("CDK_DEFAULT_REGION", EXPECTED_REGION)),
        help=f"AWS region (default: {EXPECTED_REGION}).",
    )
    parser.add_argument(
        "--skip-drift",
        action="store_true",
        help="Skip CloudFormation DetectStackDrift polling during live reconciliation.",
    )
    parser.add_argument(
        "--run-cdk-diff",
        action="store_true",
        help="Also execute read-only `cdk diff` against the live stack (never deploys).",
    )
    parser.add_argument("--json-out", help="Write redacted JSON report to this path.")
    parser.add_argument("--md-out", help="Write redacted Markdown report to this path.")
    args = parser.parse_args(argv)

    bedrock_model_id = os.environ.get("BEDROCK_MODEL_ID", DEFAULT_BEDROCK_MODEL_ID)
    llm_instance_type = os.environ.get("LLM_INSTANCE_TYPE", DEFAULT_LLM_INSTANCE_TYPE)

    # Synthesize both provider variants locally for complete visibility
    bedrock_tpl = synthesize_template(
        llm_provider="bedrock",
        region=args.region,
        bedrock_model_id=bedrock_model_id,
        llm_instance_type=llm_instance_type,
    )
    sagemaker_tpl = synthesize_template(
        llm_provider="sagemaker",
        region=args.region,
        bedrock_model_id=bedrock_model_id,
        llm_instance_type=llm_instance_type,
    )
    target_tpl = bedrock_tpl if args.llm_provider == "bedrock" else sagemaker_tpl

    audit = audit_template(target_tpl, target_region=args.region)
    provider_diff = diff_templates(bedrock_tpl, sagemaker_tpl)

    report: dict[str, Any] = {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": "offline" if args.offline else "live",
        "region": args.region,
        "llm_provider": args.llm_provider,
        "bedrock_model_id": bedrock_model_id,
        "llm_instance_type": llm_instance_type,
        "synthesized_resource_counts": {
            "bedrock": len(bedrock_tpl.get("Resources", {})),
            "sagemaker": len(sagemaker_tpl.get("Resources", {})),
        },
        "audit_findings": [asdict(f) for f in audit],
        "provider_diff_bedrock_to_sagemaker": asdict(provider_diff),
        "reproducible_commands": {
            "bedrock": build_cdk_diff_command(
                llm_provider="bedrock",
                region=args.region,
                bedrock_model_id=bedrock_model_id,
                llm_instance_type=llm_instance_type,
            )["shell_command"],
            "sagemaker": build_cdk_diff_command(
                llm_provider="sagemaker",
                region=args.region,
                bedrock_model_id=bedrock_model_id,
                llm_instance_type=llm_instance_type,
            )["shell_command"],
        },
    }

    exit_code = 0

    if not args.offline:
        try:
            live = fetch_live_aws_state(args.region, detect_drift=not args.skip_drift)
        except Exception as exc:  # noqa: BLE001
            print(
                redact(
                    f"[ERROR] Could not query AWS ({type(exc).__name__}: {exc}). "
                    "Configure AWS credentials or re-run with --offline for static CDK audit."
                ),
                file=sys.stderr,
            )
            return 2

        account = live.pop("account")
        live_tpl = live.pop("deployed_template")
        target_live_tpl = synthesize_template(
            llm_provider=args.llm_provider,
            region=args.region,
            account=account,
            bedrock_model_id=bedrock_model_id,
            llm_instance_type=llm_instance_type,
        )
        expected_rt = extract_cdk_expectations(target_live_tpl)
        rt_drift = compare_runtime_state(expected_rt, live["runtime"])
        tpl_diff = asdict(diff_templates(live_tpl, target_live_tpl)) if live_tpl else None

        live_section: dict[str, Any] = {
            "stack": live["stack"],
            "cloudformation_drift": live["cloudformation_drift"],
            "template_diff": tpl_diff,
            "runtime_drift": [asdict(item) for item in rt_drift],
        }

        if args.run_cdk_diff:
            live_section["cdk_diff"] = run_cdk_diff(
                llm_provider=args.llm_provider,
                region=args.region,
                account=account,
                bedrock_model_id=bedrock_model_id,
                llm_instance_type=llm_instance_type,
            )

        report["live_reconciliation"] = redact_obj(live_section)
        exit_code = compute_live_exit_code(live_section)

    redacted_report = redact_obj(report)
    md = render_markdown_report(redacted_report)
    print(md)

    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(redacted_report, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    if args.md_out:
        Path(args.md_out).write_text(md, encoding="utf-8")

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
