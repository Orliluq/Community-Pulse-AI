#!/usr/bin/env python3
"""Local comparative evaluation of sentiment models for Community Pulse AI.

Compares the current production baseline (`cardiffnlp/twitter-roberta-base-sentiment`)
against the multilingual candidate (`cardiffnlp/twitter-xlm-roberta-base-sentiment`)
locally using Hugging Face Transformers + PyTorch, completely independent of AWS.

Run from the repository root:
    python evaluation/scripts/compare_local_models.py --validate-only
    python evaluation/scripts/compare_local_models.py

Important notes:
- Model scores are raw softmax outputs, NOT calibrated probabilities.
- Local inference latencies are NOT comparable to AWS SageMaker endpoint latencies.
- Historical SageMaker baseline results (2026-11-21) are reported separately from
  the local baseline run because execution environments differ.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import platform
import statistics
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from sklearn.metrics import (  # noqa: E402
    accuracy_score,
    classification_report,
    confusion_matrix,
    f1_score,
    precision_score,
    recall_score,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
LAMBDA_PATH = REPO_ROOT / "backend" / "lambda"
if str(LAMBDA_PATH) not in sys.path:
    sys.path.insert(0, str(LAMBDA_PATH))

from sentiment_aggregator import normalise_label  # noqa: E402

LOGGER = logging.getLogger("community_pulse_local_comparison")

LABELS = ["negative", "neutral", "positive"]
LANGUAGES = ["en", "es"]
LANGUAGE_NAMES = {"en": "English", "es": "Spanish"}

DEFAULT_DATASET = REPO_ROOT / "evaluation" / "datasets" / "sentiment_pilot_bilingual.csv"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "evaluation" / "results" / "multilingual_comparison"

BASELINE_MODEL_ID = "cardiffnlp/twitter-roberta-base-sentiment"
CANDIDATE_MODEL_ID = "cardiffnlp/twitter-xlm-roberta-base-sentiment"

# Expected dataset SHA-256 hashes (same content; LF on POSIX vs CRLF on Windows Git checkout)
EXPECTED_DATASET_SHA256_CRLF = (
    "b8746b08173cc17fe3b1f10b121efbda8b0c89aa3683aa54cfc74b2bb70bd9c0"
)
EXPECTED_DATASET_SHA256_LF = (
    "a7594e0e3d739d45677ac3a15761e29f263cc01e3a70509ff1dc3244267546cf"
)

# Historical SageMaker baseline recorded in evaluation/BASELINE_RESULTS.md (2026-11-21)
HISTORICAL_SAGEMAKER_BASELINE: dict[str, Any] = {
    "date": "2026-11-21",
    "evaluation_run": "20261121T181929Z",
    "endpoint": "community-pulse-sentiment",
    "region": "us-east-2",
    "model_id": BASELINE_MODEL_ID,
    "dataset_sha256_recorded": EXPECTED_DATASET_SHA256_CRLF,
    "overall": {
        "sample_count": 90,
        "correct_predictions": 56,
        "incorrect_predictions": 34,
        "accuracy": round(56 / 90, 6),
    },
    "by_language": {
        "en": {
            "sample_count": 45,
            "correct_predictions": 41,
            "incorrect_predictions": 4,
            "accuracy": round(41 / 45, 6),
        },
        "es": {
            "sample_count": 45,
            "correct_predictions": 15,
            "incorrect_predictions": 30,
            "accuracy": round(15 / 45, 6),
        },
    },
    "note": (
        "Executed on deployed AWS SageMaker Serverless endpoint on 2026-11-21. "
        "Reported separately from local runs because runtime, container, and "
        "dependency versions differ."
    ),
}


class ModelLoadError(RuntimeError):
    """Raised when a local Hugging Face model or tokenizer cannot be loaded."""


class ModelInferenceError(RuntimeError):
    """Raised when local inference fails for a dataset record."""


@dataclass(frozen=True)
class ModelMetadata:
    """Resolved metadata for a loaded local Hugging Face model."""

    model_id: str
    revision: str
    model_type: str
    architecture: str
    tokenizer_class: str
    id2label: dict[str, str]
    normalized_id2label: dict[str, str]
    max_length: int
    device: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "revision": self.revision,
            "model_type": self.model_type,
            "architecture": self.architecture,
            "tokenizer_class": self.tokenizer_class,
            "id2label": self.id2label,
            "normalized_id2label": self.normalized_id2label,
            "max_length": self.max_length,
            "device": self.device,
        }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Locally compare baseline and multilingual Hugging Face sentiment "
            "models on the Community Pulse AI bilingual pilot dataset."
        )
    )
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help=(
            "Directory for output artifacts. Defaults to "
            "evaluation/results/multilingual_comparison for full runs, or a "
            "timestamped smoke-test folder under evaluation/results/ when --limit is set."
        ),
    )
    parser.add_argument("--baseline-model", default=BASELINE_MODEL_ID)
    parser.add_argument("--candidate-model", default=CANDIDATE_MODEL_ID)
    parser.add_argument(
        "--device",
        default="cpu",
        choices=["cpu", "cuda"],
        help="Execution device for local PyTorch inference (default: cpu).",
    )
    parser.add_argument(
        "--max-length",
        type=int,
        default=512,
        help="Maximum sequence length for tokenization with truncation (default: 512).",
    )
    parser.add_argument(
        "--skip-balance-check",
        action="store_true",
        help="Allow a custom dataset that is not balanced by language and class.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Optional row limit for a smoke test. Limited runs are not final pilot metrics.",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate dataset structure, balance, and SHA-256 without loading models.",
    )
    return parser.parse_args(argv)


def load_dataset(path: Path, require_balanced: bool = True) -> list[dict[str, str]]:
    """Load and validate the bilingual sentiment CSV dataset."""
    if not path.is_file():
        raise FileNotFoundError(f"Dataset not found: {path}")

    required = ["id", "language", "expected_label", "text"]
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = set(required) - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"Dataset is missing required columns: {sorted(missing)}")

        records: list[dict[str, str]] = []
        seen_ids: set[str] = set()
        for line_number, row in enumerate(reader, start=2):
            record = {key: (row.get(key) or "").strip() for key in required}
            if not all(record.values()):
                raise ValueError(f"Empty required value at CSV line {line_number}.")
            if record["id"] in seen_ids:
                raise ValueError(
                    f"Duplicate id '{record['id']}' at CSV line {line_number}."
                )
            if record["language"] not in LANGUAGES:
                raise ValueError(
                    f"Unsupported language '{record['language']}' at line {line_number}."
                )
            if record["expected_label"] not in LABELS:
                raise ValueError(
                    f"Invalid expected_label '{record['expected_label']}' at line {line_number}."
                )
            seen_ids.add(record["id"])
            records.append(record)

    if not records:
        raise ValueError("Dataset contains no records.")

    if require_balanced:
        counts = Counter((row["language"], row["expected_label"]) for row in records)
        expected = {(language, label) for language in LANGUAGES for label in LABELS}
        wrong_counts = {
            f"{language}/{label}": counts[(language, label)]
            for language, label in expected
            if counts[(language, label)] != 15
        }
        unexpected = set(counts) - expected
        if len(records) != 90 or wrong_counts or unexpected:
            raise ValueError(
                "The pilot must contain exactly 90 rows and 15 examples for each "
                f"language/class pair. Total={len(records)}, counts={wrong_counts}, "
                f"unexpected={sorted(unexpected)}."
            )

    return records


def compute_dataset_hashes(path: Path) -> dict[str, Any]:
    """Return raw and line-ending-normalized SHA-256 digests for traceability."""
    raw_bytes = path.read_bytes()
    lf_bytes = raw_bytes.replace(b"\r\n", b"\n")
    crlf_bytes = lf_bytes.replace(b"\n", b"\r\n")

    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    lf_sha = hashlib.sha256(lf_bytes).hexdigest()
    crlf_sha = hashlib.sha256(crlf_bytes).hexdigest()

    return {
        "raw_sha256": raw_sha,
        "lf_sha256": lf_sha,
        "crlf_sha256": crlf_sha,
        "matches_baseline_crlf_sha256": crlf_sha == EXPECTED_DATASET_SHA256_CRLF,
        "matches_repo_lf_sha256": lf_sha == EXPECTED_DATASET_SHA256_LF,
    }


def verify_pilot_dataset_hash(dataset_path: Path, hashes: dict[str, Any]) -> None:
    """Ensure the official pilot dataset has not been modified."""
    if not hashes["matches_baseline_crlf_sha256"]:
        raise ValueError(
            f"Pilot dataset integrity check failed for {dataset_path}: "
            f"expected CRLF SHA-256 {EXPECTED_DATASET_SHA256_CRLF}, "
            f"got {hashes['crlf_sha256']} (on-disk SHA-256: {hashes['raw_sha256']})."
        )


def validate_model_label_mapping(
    id2label: dict[Any, str],
) -> dict[str, str]:
    """Verify that a model's id2label covers negative, neutral, and positive."""
    if not id2label:
        raise ValueError("Model config does not define id2label.")

    normalized_map: dict[str, str] = {}
    for raw_id, raw_label in id2label.items():
        norm = normalise_label(str(raw_label))
        normalized_map[str(raw_id)] = norm

    found_labels = set(normalized_map.values())
    expected_labels = set(LABELS)
    if found_labels != expected_labels or len(normalized_map) != len(LABELS):
        raise ValueError(
            f"Model id2label must map cleanly to {LABELS}; "
            f"got id2label={id2label} -> {normalized_map}"
        )
    return normalized_map


def preprocess_comment(text: str) -> str:
    """Apply the same minimal preprocessing used by backend/lambda/sagemaker_client.py."""
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("Comment text must not be empty.")
    return cleaned


class LocalSentimentClassifier:
    """Thin local PyTorch + Transformers wrapper for 3-class sentiment models."""

    def __init__(
        self,
        model_id: str,
        device: str = "cpu",
        max_length: int = 512,
    ) -> None:
        self.model_id = model_id
        self.device = device
        self.max_length = max_length

        try:
            import torch
            from transformers import (
                AutoConfig,
                AutoModelForSequenceClassification,
                AutoTokenizer,
            )
        except ImportError as exc:
            raise ModelLoadError(
                "Missing local model dependencies. Install them with: "
                "pip install -r evaluation/requirements-local-models.txt"
            ) from exc

        self._torch = torch

        try:
            config = AutoConfig.from_pretrained(model_id)
            raw_id2label = {
                str(k): str(v) for k, v in (getattr(config, "id2label", None) or {}).items()
            }
            normalized_id2label = validate_model_label_mapping(raw_id2label)

            tokenizer = AutoTokenizer.from_pretrained(model_id)
            model = AutoModelForSequenceClassification.from_pretrained(model_id)
            model.to(device)
            model.eval()
        except Exception as exc:
            raise ModelLoadError(
                f"Failed to load local model '{model_id}': {exc}"
            ) from exc

        self._tokenizer = tokenizer
        self._model = model
        self._id2label_int = {int(k): v for k, v in raw_id2label.items()}

        revision = getattr(config, "_commit_hash", None) or "unknown"
        architectures = getattr(config, "architectures", None) or []
        self.metadata = ModelMetadata(
            model_id=model_id,
            revision=str(revision),
            model_type=str(getattr(config, "model_type", "unknown")),
            architecture=str(architectures[0]) if architectures else type(model).__name__,
            tokenizer_class=type(tokenizer).__name__,
            id2label=raw_id2label,
            normalized_id2label=normalized_id2label,
            max_length=max_length,
            device=device,
        )

    def predict(self, text: str) -> dict[str, Any]:
        """Classify a single comment and return raw_label, normalized label, and score."""
        cleaned = preprocess_comment(text)
        torch = self._torch
        try:
            encoded = self._tokenizer(
                cleaned,
                return_tensors="pt",
                truncation=True,
                max_length=self.max_length,
            )
            encoded = {k: v.to(self.device) for k, v in encoded.items()}
            with torch.no_grad():
                outputs = self._model(**encoded)
                logits = outputs.logits[0]
                probs = torch.softmax(logits, dim=-1)
                top_idx = int(torch.argmax(probs).item())
                score = float(probs[top_idx].item())
        except Exception as exc:
            raise ModelInferenceError(
                f"Inference failed for model '{self.model_id}': {exc}"
            ) from exc

        raw_label = self._id2label_int[top_idx]
        predicted_label = normalise_label(raw_label)
        if not 0.0 <= score <= 1.0:
            raise ModelInferenceError(f"Model score is outside [0, 1]: {score}")

        return {
            "raw_label": raw_label,
            "label": predicted_label,
            "score": score,
        }


def percentile(values: list[float], percentile_value: float) -> float:
    """Nearest-rank percentile, in milliseconds."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, int((percentile_value / 100.0) * len(ordered) + 0.999999))
    return ordered[min(rank - 1, len(ordered) - 1)]


def evaluate_model_locally(
    records: list[dict[str, str]],
    predict_fn: Callable[[str], dict[str, Any]],
    model_name: str,
) -> tuple[list[dict[str, Any]], dict[str, float]]:
    """Run sequential single-comment inference on all records and measure local latency."""
    predictions: list[dict[str, Any]] = []
    latencies_ms: list[float] = []

    for index, record in enumerate(records, start=1):
        started = time.perf_counter()
        try:
            result = predict_fn(record["text"])
            latency_ms = (time.perf_counter() - started) * 1000.0
            raw_label = str(result.get("raw_label", result["label"]))
            predicted_label = normalise_label(str(result["label"]))
            score = float(result["score"])
            if not 0.0 <= score <= 1.0:
                raise ValueError(f"Model score is outside [0, 1]: {score}")
        except Exception as exc:
            LOGGER.exception(
                "[%s] Inference failed for %s (%d/%d). Stopping.",
                model_name,
                record["id"],
                index,
                len(records),
            )
            raise ModelInferenceError(
                f"[{model_name}] Inference failed for {record['id']} "
                f"({index}/{len(records)}): {exc}"
            ) from exc

        latencies_ms.append(latency_ms)
        predictions.append(
            {
                "id": record["id"],
                "language": record["language"],
                "text": record["text"],
                "expected_label": record["expected_label"],
                "raw_label": raw_label,
                "predicted_label": predicted_label,
                "is_correct": predicted_label == record["expected_label"],
                "score": round(score, 6),
                "latency_ms": round(latency_ms, 3),
            }
        )

    latency_summary = {
        "mean_ms": round(statistics.mean(latencies_ms), 3) if latencies_ms else 0.0,
        "median_ms": round(statistics.median(latencies_ms), 3) if latencies_ms else 0.0,
        "p95_nearest_rank_ms": round(percentile(latencies_ms, 95), 3),
        "min_ms": round(min(latencies_ms), 3) if latencies_ms else 0.0,
        "max_ms": round(max(latencies_ms), 3) if latencies_ms else 0.0,
        "total_ms": round(sum(latencies_ms), 3),
    }
    return predictions, latency_summary


def compute_subset_metrics(predictions: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute mandatory metrics for a set of predictions."""
    if not predictions:
        raise ValueError("Cannot compute metrics for an empty prediction list.")

    y_true = [item["expected_label"] for item in predictions]
    y_pred = [item["predicted_label"] for item in predictions]

    correct = sum(1 for t, p in zip(y_true, y_pred) if t == p)
    total = len(predictions)
    incorrect = total - correct

    report_dict = classification_report(
        y_true,
        y_pred,
        labels=LABELS,
        target_names=LABELS,
        output_dict=True,
        zero_division=0,
    )

    per_class = {
        label: {
            "precision": round(float(report_dict[label]["precision"]), 6),
            "recall": round(float(report_dict[label]["recall"]), 6),
            "f1_score": round(float(report_dict[label]["f1-score"]), 6),
            "support": int(report_dict[label]["support"]),
        }
        for label in LABELS
    }

    misclassified = [
        {
            "id": item["id"],
            "language": item["language"],
            "expected_label": item["expected_label"],
            "predicted_label": item["predicted_label"],
            "score": item["score"],
            "text": item["text"],
        }
        for item in predictions
        if item["expected_label"] != item["predicted_label"]
    ]

    return {
        "sample_count": total,
        "correct_predictions": correct,
        "incorrect_predictions": incorrect,
        "accuracy": round(float(accuracy_score(y_true, y_pred)), 6),
        "precision_macro": round(
            float(precision_score(y_true, y_pred, labels=LABELS, average="macro", zero_division=0)),
            6,
        ),
        "recall_macro": round(
            float(recall_score(y_true, y_pred, labels=LABELS, average="macro", zero_division=0)),
            6,
        ),
        "f1_macro": round(
            float(f1_score(y_true, y_pred, labels=LABELS, average="macro", zero_division=0)),
            6,
        ),
        "f1_weighted": round(
            float(f1_score(y_true, y_pred, labels=LABELS, average="weighted", zero_division=0)),
            6,
        ),
        "per_class": per_class,
        "confusion_matrix": confusion_matrix(y_true, y_pred, labels=LABELS).tolist(),
        "misclassified_count": len(misclassified),
        "misclassified": misclassified,
    }


def compute_model_metrics(predictions: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute overall and per-language metrics for one model."""
    overall = compute_subset_metrics(predictions)
    by_language: dict[str, Any] = {}
    for language in LANGUAGES:
        subset = [item for item in predictions if item["language"] == language]
        if subset:
            by_language[language] = compute_subset_metrics(subset)
    return {
        "overall": overall,
        "by_language": by_language,
    }


def build_comparison_table(
    baseline_metrics: dict[str, Any],
    candidate_metrics: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build the core metric comparison table (local baseline vs local candidate)."""
    rows: list[tuple[str, float, float]] = [
        (
            "Accuracy overall",
            baseline_metrics["overall"]["accuracy"],
            candidate_metrics["overall"]["accuracy"],
        ),
    ]
    if "en" in baseline_metrics["by_language"] and "en" in candidate_metrics["by_language"]:
        rows.append(
            (
                "Accuracy English",
                baseline_metrics["by_language"]["en"]["accuracy"],
                candidate_metrics["by_language"]["en"]["accuracy"],
            )
        )
    if "es" in baseline_metrics["by_language"] and "es" in candidate_metrics["by_language"]:
        rows.append(
            (
                "Accuracy Spanish",
                baseline_metrics["by_language"]["es"]["accuracy"],
                candidate_metrics["by_language"]["es"]["accuracy"],
            )
        )
    rows.append(
        (
            "Macro F1",
            baseline_metrics["overall"]["f1_macro"],
            candidate_metrics["overall"]["f1_macro"],
        )
    )
    if "en" in baseline_metrics["by_language"] and "en" in candidate_metrics["by_language"]:
        rows.append(
            (
                "English Macro F1",
                baseline_metrics["by_language"]["en"]["f1_macro"],
                candidate_metrics["by_language"]["en"]["f1_macro"],
            )
        )
    if "es" in baseline_metrics["by_language"] and "es" in candidate_metrics["by_language"]:
        rows.append(
            (
                "Spanish Macro F1",
                baseline_metrics["by_language"]["es"]["f1_macro"],
                candidate_metrics["by_language"]["es"]["f1_macro"],
            )
        )

    return [
        {
            "metric": name,
            "baseline_local": round(base_val, 6),
            "candidate_local": round(cand_val, 6),
            "difference": round(cand_val - base_val, 6),
        }
        for name, base_val, cand_val in rows
    ]


def analyze_disagreements(
    baseline_predictions: list[dict[str, Any]],
    candidate_predictions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare per-record outcomes between baseline and candidate."""
    cand_by_id = {item["id"]: item for item in candidate_predictions}
    fixed: list[dict[str, Any]] = []
    regressed: list[dict[str, Any]] = []
    wrong_in_both: list[dict[str, Any]] = []
    right_in_both_count = 0

    for base in baseline_predictions:
        cand = cand_by_id[base["id"]]
        base_ok = base["predicted_label"] == base["expected_label"]
        cand_ok = cand["predicted_label"] == cand["expected_label"]
        entry = {
            "id": base["id"],
            "language": base["language"],
            "expected_label": base["expected_label"],
            "baseline_predicted": base["predicted_label"],
            "baseline_score": base["score"],
            "candidate_predicted": cand["predicted_label"],
            "candidate_score": cand["score"],
            "text": base["text"],
        }
        if not base_ok and cand_ok:
            fixed.append(entry)
        elif base_ok and not cand_ok:
            regressed.append(entry)
        elif not base_ok and not cand_ok:
            wrong_in_both.append(entry)
        else:
            right_in_both_count += 1

    return {
        "right_in_both_count": right_in_both_count,
        "fixed_by_candidate_count": len(fixed),
        "regressed_by_candidate_count": len(regressed),
        "wrong_in_both_count": len(wrong_in_both),
        "fixed_by_candidate": fixed,
        "regressed_by_candidate": regressed,
        "wrong_in_both": wrong_in_both,
    }


def write_predictions_csv(path: Path, predictions: list[dict[str, Any]]) -> None:
    fields = [
        "id",
        "language",
        "text",
        "expected_label",
        "raw_label",
        "predicted_label",
        "is_correct",
        "score",
        "latency_ms",
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(predictions)


def write_confusion_matrix_png(
    path: Path,
    matrix: list[list[int]],
    title: str,
) -> None:
    """Render and save a labeled 3x3 confusion matrix PNG."""
    figure, axis = plt.subplots(figsize=(6.5, 5.5))
    image = axis.imshow(matrix, cmap="Blues")
    axis.set(
        xticks=range(len(LABELS)),
        yticks=range(len(LABELS)),
        xticklabels=LABELS,
        yticklabels=LABELS,
        xlabel="Predicted label",
        ylabel="Expected label",
        title=title,
    )
    figure.colorbar(image, ax=axis, label="Number of comments")
    threshold = max((max(row) for row in matrix), default=0) / 2.0
    for row_index, row in enumerate(matrix):
        for column_index, value in enumerate(row):
            axis.text(
                column_index,
                row_index,
                str(value),
                ha="center",
                va="center",
                fontsize=12,
                fontweight="bold",
                color="white" if value > threshold else "black",
            )
    figure.tight_layout()
    figure.savefig(path, dpi=160)
    plt.close(figure)


def collect_environment_versions() -> dict[str, str]:
    """Capture installed library versions for reproducibility."""
    versions: dict[str, str] = {
        "python": platform.python_version(),
        "platform": platform.platform(),
    }
    for pkg in ("torch", "transformers", "sentencepiece", "sklearn", "matplotlib"):
        try:
            mod = __import__(pkg)
            versions[pkg] = str(getattr(mod, "__version__", "unknown"))
        except ImportError:
            versions[pkg] = "not-installed"
    return versions


def _fmt_pct(value: float) -> str:
    return f"{value * 100:.2f}%"


def _fmt_delta_pct(value: float) -> str:
    sign = "+" if value >= 0 else ""
    return f"{sign}{value * 100:.2f} pp"


def generate_comparison_summary_md(report: dict[str, Any]) -> str:
    """Generate a concise Markdown summary of the local comparison run."""
    meta = report["metadata"]
    base = report["models"]["baseline"]
    cand = report["models"]["candidate"]
    hist = report["historical_sagemaker_baseline"]
    dis = report["disagreements"]

    lines: list[str] = [
        "# Multilingual Sentiment Model Comparison — Run Summary",
        "",
        f"- **Evaluated at (UTC):** `{meta['evaluated_at_utc']}`",
        f"- **Dataset:** `{meta['dataset_path']}` ({meta['total_records_evaluated']} records)",
        f"- **Dataset SHA-256 (on-disk LF):** `{meta['dataset_hashes']['raw_sha256']}`",
        f"- **Dataset SHA-256 (CRLF-normalized):** `{meta['dataset_hashes']['crlf_sha256']}`",
        f"- **Baseline (local):** `{base['metadata']['model_id']}` (rev `{base['metadata']['revision'][:12]}`)",
        f"- **Candidate (local):** `{cand['metadata']['model_id']}` (rev `{cand['metadata']['revision'][:12]}`)",
        f"- **Execution device:** `{meta['device']}` (local PyTorch, independent of AWS)",
        "",
        "## Local Comparative Metrics (Same Environment & Dataset)",
        "",
        "| Métrica | Baseline actual (local) | Modelo candidato (local) | Diferencia |",
        "|---|---:|---:|---:|",
    ]

    for row in report["comparison_table"]:
        lines.append(
            f"| {row['metric']} | {_fmt_pct(row['baseline_local'])} "
            f"| {_fmt_pct(row['candidate_local'])} | {_fmt_delta_pct(row['difference'])} |"
        )

    lines.extend(
        [
            "",
            "## Additional Local Metrics (Overall)",
            "",
            "| Metric | Baseline (local) | Candidate (local) |",
            "|---|---:|---:|",
            f"| Correct predictions | {base['metrics']['overall']['correct_predictions']}/{base['metrics']['overall']['sample_count']} | {cand['metrics']['overall']['correct_predictions']}/{cand['metrics']['overall']['sample_count']} |",
            f"| Incorrect predictions | {base['metrics']['overall']['incorrect_predictions']} | {cand['metrics']['overall']['incorrect_predictions']} |",
            f"| Precision macro | {base['metrics']['overall']['precision_macro']:.4f} | {cand['metrics']['overall']['precision_macro']:.4f} |",
            f"| Recall macro | {base['metrics']['overall']['recall_macro']:.4f} | {cand['metrics']['overall']['recall_macro']:.4f} |",
            f"| F1 macro | {base['metrics']['overall']['f1_macro']:.4f} | {cand['metrics']['overall']['f1_macro']:.4f} |",
            f"| F1 weighted | {base['metrics']['overall']['f1_weighted']:.4f} | {cand['metrics']['overall']['f1_weighted']:.4f} |",
            f"| Mean local latency (ms) | {base['latency_ms']['mean_ms']:.2f} | {cand['latency_ms']['mean_ms']:.2f} |",
            "",
            "## Record-Level Outcome Changes",
            "",
            f"- Right in both models: **{dis['right_in_both_count']}**",
            f"- Fixed by candidate (wrong in baseline → right in candidate): **{dis['fixed_by_candidate_count']}**",
            f"- Regressed by candidate (right in baseline → wrong in candidate): **{dis['regressed_by_candidate_count']}**",
            f"- Wrong in both models: **{dis['wrong_in_both_count']}**",
            "",
            "## Historical SageMaker Baseline (Reported Separately)",
            "",
            f"- **Date:** {hist['date']} (`{hist['evaluation_run']}`)",
            f"- **Endpoint:** `{hist['endpoint']}` (`{hist['region']}`)",
            f"- **Overall:** {hist['overall']['correct_predictions']}/{hist['overall']['sample_count']} ({_fmt_pct(hist['overall']['accuracy'])})",
            f"- **English:** {hist['by_language']['en']['correct_predictions']}/{hist['by_language']['en']['sample_count']} ({_fmt_pct(hist['by_language']['en']['accuracy'])})",
            f"- **Spanish:** {hist['by_language']['es']['correct_predictions']}/{hist['by_language']['es']['sample_count']} ({_fmt_pct(hist['by_language']['es']['accuracy'])})",
            "",
            "> **Methodological notes:**",
            "> 1. Model scores are raw softmax outputs and must not be interpreted as calibrated probabilities.",
            "> 2. Local CPU latencies are not directly comparable to AWS SageMaker Serverless latencies.",
            "> 3. Historical SageMaker baseline results are shown separately because runtime conditions differ.",
            "",
        ]
    )
    return "\n".join(lines)


def write_all_artifacts(
    output_dir: Path,
    baseline_predictions: list[dict[str, Any]],
    candidate_predictions: list[dict[str, Any]],
    report: dict[str, Any],
) -> list[Path]:
    """Write all CSV, JSON, Markdown, and PNG artifacts to output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    base_csv = output_dir / "baseline_predictions.csv"
    write_predictions_csv(base_csv, baseline_predictions)
    written.append(base_csv)

    cand_csv = output_dir / "multilingual_predictions.csv"
    write_predictions_csv(cand_csv, candidate_predictions)
    written.append(cand_csv)

    report_json = output_dir / "comparison_report.json"
    with report_json.open("w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    written.append(report_json)

    summary_md = output_dir / "comparison_summary.md"
    summary_md.write_text(generate_comparison_summary_md(report), encoding="utf-8")
    written.append(summary_md)

    base_metrics = report["models"]["baseline"]["metrics"]
    cand_metrics = report["models"]["candidate"]["metrics"]

    cm_specs = [
        (
            output_dir / "confusion_matrix_baseline.png",
            base_metrics["overall"]["confusion_matrix"],
            "Baseline (twitter-roberta-base-sentiment) — Overall (n=90)",
        ),
        (
            output_dir / "confusion_matrix_multilingual.png",
            cand_metrics["overall"]["confusion_matrix"],
            "Candidate (twitter-xlm-roberta-base-sentiment) — Overall (n=90)",
        ),
    ]

    for lang in LANGUAGES:
        lang_label = LANGUAGE_NAMES[lang]
        if lang in base_metrics["by_language"]:
            n_lang = base_metrics["by_language"][lang]["sample_count"]
            cm_specs.append(
                (
                    output_dir / f"confusion_matrix_baseline_{lang}.png",
                    base_metrics["by_language"][lang]["confusion_matrix"],
                    f"Baseline (twitter-roberta-base-sentiment) — {lang_label} (n={n_lang})",
                )
            )
        if lang in cand_metrics["by_language"]:
            n_lang = cand_metrics["by_language"][lang]["sample_count"]
            cm_specs.append(
                (
                    output_dir / f"confusion_matrix_multilingual_{lang}.png",
                    cand_metrics["by_language"][lang]["confusion_matrix"],
                    f"Candidate (twitter-xlm-roberta-base-sentiment) — {lang_label} (n={n_lang})",
                )
            )

    for path, matrix, title in cm_specs:
        write_confusion_matrix_png(path, matrix, title)
        written.append(path)

    return written


def run_comparison(
    records: list[dict[str, str]],
    dataset_path: Path,
    output_dir: Path,
    baseline_classifier: Any,
    candidate_classifier: Any,
    device: str = "cpu",
) -> dict[str, Any]:
    """Execute full comparison between two loaded classifiers and write artifacts."""
    dataset_hashes = compute_dataset_hashes(dataset_path)

    LOGGER.info(
        "Evaluating baseline model '%s' on %d records...",
        baseline_classifier.metadata.model_id,
        len(records),
    )
    baseline_preds, baseline_latency = evaluate_model_locally(
        records, baseline_classifier.predict, "baseline"
    )

    LOGGER.info(
        "Evaluating candidate model '%s' on %d records...",
        candidate_classifier.metadata.model_id,
        len(records),
    )
    candidate_preds, candidate_latency = evaluate_model_locally(
        records, candidate_classifier.predict, "candidate"
    )

    baseline_metrics = compute_model_metrics(baseline_preds)
    candidate_metrics = compute_model_metrics(candidate_preds)
    comparison_table = build_comparison_table(baseline_metrics, candidate_metrics)
    disagreements = analyze_disagreements(baseline_preds, candidate_preds)

    rel_dataset = (
        str(dataset_path.relative_to(REPO_ROOT))
        if dataset_path.is_relative_to(REPO_ROOT)
        else str(dataset_path)
    )

    report: dict[str, Any] = {
        "metadata": {
            "evaluated_at_utc": datetime.now(timezone.utc).isoformat(),
            "dataset_path": rel_dataset,
            "dataset_hashes": dataset_hashes,
            "total_records_evaluated": len(records),
            "languages": sorted({item["language"] for item in records}),
            "labels": LABELS,
            "device": device,
            "preprocessing": "text.strip() with truncation=True (matching SageMaker DLC path)",
            "environment_versions": collect_environment_versions(),
            "notes": {
                "score_interpretation": (
                    "Model scores are raw softmax outputs and must NOT be "
                    "interpreted as calibrated probabilities."
                ),
                "latency_comparability": (
                    "Local inference latencies are measured on local hardware and "
                    "are NOT directly comparable to AWS SageMaker endpoint latencies."
                ),
                "dataset_limitation": (
                    "Synthetic 90-comment pilot with author-assigned labels. "
                    "Controlled comparative check, not a real-world production benchmark."
                ),
            },
        },
        "models": {
            "baseline": {
                "metadata": baseline_classifier.metadata.to_dict(),
                "latency_ms": baseline_latency,
                "metrics": baseline_metrics,
            },
            "candidate": {
                "metadata": candidate_classifier.metadata.to_dict(),
                "latency_ms": candidate_latency,
                "metrics": candidate_metrics,
            },
        },
        "comparison_table": comparison_table,
        "disagreements": disagreements,
        "historical_sagemaker_baseline": HISTORICAL_SAGEMAKER_BASELINE,
    }

    write_all_artifacts(output_dir, baseline_preds, candidate_preds, report)
    return report


def resolve_output_dir(output_dir: Path | None, limit: int | None) -> Path:
    """Resolve artifact directory without letting smoke tests overwrite full pilot outputs."""
    if output_dir is not None:
        return output_dir.resolve()
    if limit is not None:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return (REPO_ROOT / "evaluation" / "results" / f"smoke_{timestamp}").resolve()
    return DEFAULT_OUTPUT_DIR.resolve()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    if args.limit is not None and args.limit < 1:
        LOGGER.error("--limit must be at least 1.")
        return 2

    dataset_path = args.dataset.resolve()
    records = load_dataset(dataset_path, require_balanced=not args.skip_balance_check)
    hashes = compute_dataset_hashes(dataset_path)
    if not args.skip_balance_check and dataset_path == DEFAULT_DATASET.resolve():
        verify_pilot_dataset_hash(dataset_path, hashes)

    if args.validate_only:
        counts = Counter((row["language"], row["expected_label"]) for row in records)
        LOGGER.info("Dataset validation passed: %d rows", len(records))
        for language in LANGUAGES:
            LOGGER.info(
                "%s: %s",
                language,
                {label: counts[(language, label)] for label in LABELS},
            )
        LOGGER.info("Dataset SHA-256 (on-disk): %s", hashes["raw_sha256"])
        LOGGER.info("Dataset SHA-256 (CRLF):    %s", hashes["crlf_sha256"])
        return 0

    if args.limit is not None:
        LOGGER.warning(
            "Running a limited smoke test (%d rows). Do not report it as final pilot metrics.",
            args.limit,
        )
        records = records[: args.limit]

    baseline_clf = LocalSentimentClassifier(
        model_id=args.baseline_model,
        device=args.device,
        max_length=args.max_length,
    )
    candidate_clf = LocalSentimentClassifier(
        model_id=args.candidate_model,
        device=args.device,
        max_length=args.max_length,
    )

    output_dir = resolve_output_dir(args.output_dir, args.limit)
    report = run_comparison(
        records=records,
        dataset_path=dataset_path,
        output_dir=output_dir,
        baseline_classifier=baseline_clf,
        candidate_classifier=candidate_clf,
        device=args.device,
    )

    LOGGER.info("Comparison completed successfully.")
    for row in report["comparison_table"]:
        LOGGER.info(
            "  %-18s | baseline=%6.2f%% | candidate=%6.2f%% | diff=%+6.2f pp",
            row["metric"],
            row["baseline_local"] * 100,
            row["candidate_local"] * 100,
            row["difference"] * 100,
        )
    LOGGER.info("Artifacts written to: %s", output_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
