"""Unit tests for evaluation/scripts/compare_local_models.py.

Runs completely offline using synthetic fixtures and stub classifiers
(no Hugging Face downloads, no AWS calls).
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "evaluation" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import compare_local_models as clm  # noqa: E402


class StubClassifier:
    """Deterministic stub classifier matching LocalSentimentClassifier's interface."""

    def __init__(
        self,
        model_id: str,
        predictions_map: dict[str, tuple[str, float]] | None = None,
        default_raw_label: str = "neutral",
        default_score: float = 0.85,
        fail_on_text: str | None = None,
    ) -> None:
        self.predictions_map = predictions_map or {}
        self.default_raw_label = default_raw_label
        self.default_score = default_score
        self.fail_on_text = fail_on_text
        self.metadata = clm.ModelMetadata(
            model_id=model_id,
            revision="deadbeef1234567890",
            model_type="stub",
            architecture="StubForSequenceClassification",
            tokenizer_class="StubTokenizer",
            id2label={"0": "negative", "1": "neutral", "2": "positive"},
            normalized_id2label={"0": "negative", "1": "neutral", "2": "positive"},
            max_length=512,
            device="cpu",
        )

    def predict(self, text: str) -> dict[str, object]:
        if self.fail_on_text and text == self.fail_on_text:
            raise clm.ModelInferenceError("simulated inference failure")
        raw_label, score = self.predictions_map.get(
            text, (self.default_raw_label, self.default_score)
        )
        return {
            "raw_label": raw_label,
            "label": clm.normalise_label(raw_label),
            "score": score,
        }


def _write_csv(path: Path, rows: list[dict[str, str]], fieldnames: list[str] | None = None) -> Path:
    cols = fieldnames or ["id", "language", "expected_label", "text"]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=cols)
        writer.writeheader()
        writer.writerows(rows)
    return path


def _make_mini_records() -> list[dict[str, str]]:
    """Six balanced records (1 per language x label)."""
    return [
        {"id": "E1", "language": "en", "expected_label": "negative", "text": "Bad experience."},
        {"id": "E2", "language": "en", "expected_label": "neutral", "text": "Meeting at 5pm."},
        {"id": "E3", "language": "en", "expected_label": "positive", "text": "Great workshop!"},
        {"id": "S1", "language": "es", "expected_label": "negative", "text": "Mala experiencia."},
        {"id": "S2", "language": "es", "expected_label": "neutral", "text": "Reunion a las 5pm."},
        {"id": "S3", "language": "es", "expected_label": "positive", "text": "Excelente taller!"},
    ]


class TestDatasetValidationAndIntegrity:
    def test_pilot_dataset_loads_and_matches_expected_sha256(self):
        records = clm.load_dataset(clm.DEFAULT_DATASET, require_balanced=True)
        assert len(records) == 90
        hashes = clm.compute_dataset_hashes(clm.DEFAULT_DATASET)
        assert hashes["matches_baseline_crlf_sha256"] is True
        assert hashes["matches_repo_lf_sha256"] is True
        assert hashes["crlf_sha256"] == clm.EXPECTED_DATASET_SHA256_CRLF

    def test_missing_dataset_raises_file_not_found(self, tmp_path: Path):
        with pytest.raises(FileNotFoundError):
            clm.load_dataset(tmp_path / "does_not_exist.csv")

    def test_missing_required_column_raises(self, tmp_path: Path):
        csv_path = _write_csv(
            tmp_path / "bad_cols.csv",
            [{"id": "1", "language": "en", "text": "hello"}],
            fieldnames=["id", "language", "text"],
        )
        with pytest.raises(ValueError, match="missing required columns"):
            clm.load_dataset(csv_path, require_balanced=False)

    def test_duplicate_id_raises(self, tmp_path: Path):
        rows = _make_mini_records()[:2]
        rows[1]["id"] = rows[0]["id"]
        csv_path = _write_csv(tmp_path / "dup.csv", rows)
        with pytest.raises(ValueError, match="Duplicate id"):
            clm.load_dataset(csv_path, require_balanced=False)

    def test_invalid_language_raises(self, tmp_path: Path):
        rows = [{"id": "1", "language": "fr", "expected_label": "positive", "text": "Super"}]
        csv_path = _write_csv(tmp_path / "bad_lang.csv", rows)
        with pytest.raises(ValueError, match="Unsupported language"):
            clm.load_dataset(csv_path, require_balanced=False)

    def test_invalid_expected_label_raises(self, tmp_path: Path):
        rows = [{"id": "1", "language": "en", "expected_label": "mixed", "text": "Ok"}]
        csv_path = _write_csv(tmp_path / "bad_label.csv", rows)
        with pytest.raises(ValueError, match="Invalid expected_label"):
            clm.load_dataset(csv_path, require_balanced=False)

    def test_unbalanced_dataset_raises_when_balance_required(self, tmp_path: Path):
        csv_path = _write_csv(tmp_path / "mini.csv", _make_mini_records())
        with pytest.raises(ValueError, match="exactly 90 rows"):
            clm.load_dataset(csv_path, require_balanced=True)


class TestLabelNormalisationAndMapping:
    def test_baseline_raw_labels_normalise_cleanly(self):
        mapping = clm.validate_model_label_mapping(
            {"0": "LABEL_0", "1": "LABEL_1", "2": "LABEL_2"}
        )
        assert mapping == {"0": "negative", "1": "neutral", "2": "positive"}

    def test_candidate_human_labels_normalise_cleanly(self):
        mapping = clm.validate_model_label_mapping(
            {0: "Negative", 1: "Neutral", 2: "Positive"}
        )
        assert mapping == {"0": "negative", "1": "neutral", "2": "positive"}

    def test_missing_category_in_id2label_raises(self):
        with pytest.raises(ValueError, match="must map cleanly"):
            clm.validate_model_label_mapping({"0": "negative", "1": "positive"})

    def test_unknown_label_in_id2label_raises(self):
        with pytest.raises(ValueError, match="Unrecognised sentiment label"):
            clm.validate_model_label_mapping(
                {"0": "negative", "1": "neutral", "2": "joy"}
            )

    def test_empty_id2label_raises(self):
        with pytest.raises(ValueError, match="does not define id2label"):
            clm.validate_model_label_mapping({})

    def test_preprocess_comment_strips_and_rejects_empty(self):
        assert clm.preprocess_comment("  hello world  ") == "hello world"
        with pytest.raises(ValueError, match="must not be empty"):
            clm.preprocess_comment("   ")


class TestMetricsAndComparison:
    def test_compute_metrics_perfect_and_partial(self):
        records = _make_mini_records()
        # Baseline gets English right, collapses Spanish to neutral
        base_map = {
            "Bad experience.": ("LABEL_0", 0.90),
            "Meeting at 5pm.": ("LABEL_1", 0.85),
            "Great workshop!": ("LABEL_2", 0.95),
            "Mala experiencia.": ("LABEL_1", 0.70),
            "Reunion a las 5pm.": ("LABEL_1", 0.80),
            "Excelente taller!": ("LABEL_1", 0.75),
        }
        cand_map = {
            "Bad experience.": ("negative", 0.91),
            "Meeting at 5pm.": ("neutral", 0.88),
            "Great workshop!": ("positive", 0.96),
            "Mala experiencia.": ("negative", 0.89),
            "Reunion a las 5pm.": ("neutral", 0.84),
            "Excelente taller!": ("positive", 0.93),
        }
        base_clf = StubClassifier("baseline-stub", base_map)
        cand_clf = StubClassifier("candidate-stub", cand_map)

        base_preds, _ = clm.evaluate_model_locally(records, base_clf.predict, "baseline")
        cand_preds, _ = clm.evaluate_model_locally(records, cand_clf.predict, "candidate")

        base_metrics = clm.compute_model_metrics(base_preds)
        cand_metrics = clm.compute_model_metrics(cand_preds)

        assert base_metrics["overall"]["correct_predictions"] == 4
        assert base_metrics["overall"]["incorrect_predictions"] == 2
        assert base_metrics["by_language"]["en"]["accuracy"] == 1.0
        assert base_metrics["by_language"]["es"]["accuracy"] == pytest.approx(1 / 3, abs=1e-5)

        assert cand_metrics["overall"]["accuracy"] == 1.0
        assert cand_metrics["overall"]["f1_macro"] == 1.0
        assert cand_metrics["overall"]["f1_weighted"] == 1.0
        assert cand_metrics["by_language"]["es"]["accuracy"] == 1.0

        table = clm.build_comparison_table(base_metrics, cand_metrics)
        by_name = {row["metric"]: row for row in table}
        assert by_name["Accuracy Spanish"]["difference"] == pytest.approx(2 / 3, abs=1e-5)
        assert by_name["Accuracy English"]["difference"] == 0.0

        dis = clm.analyze_disagreements(base_preds, cand_preds)
        assert dis["fixed_by_candidate_count"] == 2
        assert dis["regressed_by_candidate_count"] == 0
        assert dis["wrong_in_both_count"] == 0
        assert dis["right_in_both_count"] == 4


class TestReportGeneration:
    def test_run_comparison_writes_all_expected_artifacts(self, tmp_path: Path):
        records = _make_mini_records()
        dataset_path = _write_csv(tmp_path / "mini.csv", records)
        out_dir = tmp_path / "artifacts"

        base_clf = StubClassifier("baseline-stub", default_raw_label="LABEL_1")
        cand_clf = StubClassifier(
            "candidate-stub",
            predictions_map={r["text"]: (r["expected_label"], 0.92) for r in records},
        )

        report = clm.run_comparison(
            records=records,
            dataset_path=dataset_path,
            output_dir=out_dir,
            baseline_classifier=base_clf,
            candidate_classifier=cand_clf,
            device="cpu",
        )

        expected_files = [
            "baseline_predictions.csv",
            "multilingual_predictions.csv",
            "comparison_report.json",
            "comparison_summary.md",
            "confusion_matrix_baseline.png",
            "confusion_matrix_multilingual.png",
            "confusion_matrix_baseline_en.png",
            "confusion_matrix_baseline_es.png",
            "confusion_matrix_multilingual_en.png",
            "confusion_matrix_multilingual_es.png",
        ]
        for filename in expected_files:
            artifact = out_dir / filename
            assert artifact.is_file(), f"Missing artifact: {filename}"
            assert artifact.stat().st_size > 0, f"Empty artifact: {filename}"

        loaded_json = json.loads((out_dir / "comparison_report.json").read_text(encoding="utf-8"))
        assert loaded_json["metadata"]["total_records_evaluated"] == 6
        assert "historical_sagemaker_baseline" in loaded_json
        assert report["models"]["candidate"]["metrics"]["overall"]["accuracy"] == 1.0

        summary_md = (out_dir / "comparison_summary.md").read_text(encoding="utf-8")
        assert "Historical SageMaker Baseline" in summary_md
        assert "Accuracy Spanish" in summary_md


class TestErrorHandling:
    def test_inference_error_stops_immediately(self):
        records = _make_mini_records()
        failing_clf = StubClassifier("failing-stub", fail_on_text="Meeting at 5pm.")
        with pytest.raises(clm.ModelInferenceError, match="E2"):
            clm.evaluate_model_locally(records, failing_clf.predict, "failing")

    def test_score_out_of_range_raises_inference_error(self):
        records = _make_mini_records()[:1]
        bad_score_clf = StubClassifier(
            "bad-score-stub",
            predictions_map={"Bad experience.": ("negative", 1.5)},
        )
        with pytest.raises(clm.ModelInferenceError, match="outside"):
            clm.evaluate_model_locally(records, bad_score_clf.predict, "bad-score")

    def test_model_load_error_wrapped_cleanly(self):
        with patch(
            "transformers.AutoConfig.from_pretrained",
            side_effect=OSError("offline cache miss"),
        ):
            with pytest.raises(clm.ModelLoadError, match="Failed to load local model"):
                clm.LocalSentimentClassifier("nonexistent/model-id")

    def test_invalid_cli_limit_returns_error_code(self):
        exit_code = clm.main(["--limit", "0"])
        assert exit_code == 2

    def test_validate_only_cli_returns_zero(self):
        exit_code = clm.main(["--validate-only"])
        assert exit_code == 0

    def test_validate_only_rejects_modified_pilot_dataset(self, tmp_path: Path, monkeypatch):
        modified_pilot = tmp_path / "sentiment_pilot_bilingual.csv"
        original_text = clm.DEFAULT_DATASET.read_text(encoding="utf-8")
        modified_pilot.write_text(
            original_text.replace("weekly coding sessions", "altered coding sessions", 1),
            encoding="utf-8",
        )
        monkeypatch.setattr(clm, "DEFAULT_DATASET", modified_pilot)
        with pytest.raises(ValueError, match="Pilot dataset integrity check failed"):
            clm.main(["--dataset", str(modified_pilot), "--validate-only"])

    def test_smoke_test_uses_separate_output_dir_by_default(self):
        smoke_dir = clm.resolve_output_dir(output_dir=None, limit=3)
        full_dir = clm.resolve_output_dir(output_dir=None, limit=None)
        assert full_dir == clm.DEFAULT_OUTPUT_DIR.resolve()
        assert smoke_dir != full_dir
        assert smoke_dir.parent == full_dir.parent
        assert smoke_dir.name.startswith("smoke_")
