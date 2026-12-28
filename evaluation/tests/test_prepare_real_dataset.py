"""Unit tests for evaluation/scripts/prepare_real_dataset.py."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import prepare_real_dataset as prd  # noqa: E402


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> Path:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)
    return path


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def test_deidentify_rejects_unconsented_rows_by_default(tmp_path: Path):
    intake = _write_csv(
        tmp_path / "intake.csv",
        ["record_id", "consent_id", "consent_verified", "collected_at", "source_channel", "language", "raw_text"],
        [
            {
                "record_id": "R1",
                "consent_id": "C1",
                "consent_verified": "false",
                "collected_at": "2026-12-28T00:00:00Z",
                "source_channel": "survey",
                "language": "es",
                "raw_text": "Buen servicio.",
            }
        ],
    )
    with pytest.raises(ValueError, match="consent"):
        prd.run_deidentify(intake, tmp_path / "out.csv")


def test_deidentify_scrubs_pii_and_drops_consent_id(tmp_path: Path):
    intake = _write_csv(
        tmp_path / "intake.csv",
        ["record_id", "consent_id", "consent_verified", "collected_at", "source_channel", "language", "raw_text"],
        [
            {
                "record_id": "R1",
                "consent_id": "C1",
                "consent_verified": "true",
                "collected_at": "2026-12-28T00:00:00Z",
                "source_channel": "survey",
                "language": "es",
                "raw_text": "Escribir a maria@example.org o llamar al +34 612-345-678; ver https://mi-barrio.test/a y @vecino99 expediente 12345678.",
            },
            {
                "record_id": "R2",
                "consent_id": "",
                "consent_verified": "false",
                "collected_at": "2026-12-28T00:01:00Z",
                "source_channel": "survey",
                "language": "en",
                "raw_text": "Unconsented comment.",
            },
            {
                "record_id": "R3",
                "consent_id": "C3",
                "consent_verified": "true",
                "collected_at": "2026-12-28T00:02:00Z",
                "source_channel": "survey",
                "language": "en",
                "raw_text": "The library schedule is clear.",
            },
        ],
    )
    out = tmp_path / "deid.csv"
    report = tmp_path / "audit.json"
    audit = prd.run_deidentify(intake, out, report, drop_unconsented=True)

    assert audit["exported_rows"] == 2
    assert audit["dropped_unconsented_rows"] == 1
    assert audit["scrubbed_pii_counts"] == {
        "url": 1,
        "email": 1,
        "handle": 1,
        "phone": 1,
        "id_number": 1,
    }
    rows = _read_csv(out)
    assert "consent_id" not in rows[0]
    assert "[EMAIL]" in rows[0]["text"]
    assert "[PHONE]" in rows[0]["text"]
    assert "[URL]" in rows[0]["text"]
    assert "[HANDLE]" in rows[0]["text"]
    assert "[ID]" in rows[0]["text"]
    assert "maria@example.org" not in rows[0]["text"]
    assert rows[0]["needs_manual_pii_review"] == "true"
    assert rows[1]["needs_manual_pii_review"] == "false"


def test_adjudicate_computes_cohens_and_fleiss_kappa_and_routes_disagreements(tmp_path: Path):
    ann1 = _write_csv(
        tmp_path / "ann1.csv",
        ["id", "language", "text", "annotator_id", "label"],
        [
            {"id": "1", "language": "es", "text": "Excelente parque", "annotator_id": "a1", "label": "positive"},
            {"id": "2", "language": "es", "text": "Sin luz hace semanas", "annotator_id": "a1", "label": "negative"},
            {"id": "3", "language": "en", "text": "Hours changed", "annotator_id": "a1", "label": "neutral"},
            {"id": "4", "language": "en", "text": "Bus is late again", "annotator_id": "a1", "label": "negative"},
        ],
    )
    ann2 = _write_csv(
        tmp_path / "ann2.csv",
        ["id", "language", "text", "annotator_id", "label"],
        [
            {"id": "1", "language": "es", "text": "Excelente parque", "annotator_id": "a2", "label": "positive"},
            {"id": "2", "language": "es", "text": "Sin luz hace semanas", "annotator_id": "a2", "label": "negative"},
            {"id": "3", "language": "en", "text": "Hours changed", "annotator_id": "a2", "label": "neutral"},
            {"id": "4", "language": "en", "text": "Bus is late again", "annotator_id": "a2", "label": "neutral"},
        ],
    )

    consensus = tmp_path / "consensus.csv"
    disagreements = tmp_path / "disagreements.csv"
    report_path = tmp_path / "report.json"

    report = prd.run_adjudicate([ann1, ann2], consensus, disagreements, report_path)
    assert report["consensus_items"] == 3
    assert report["disagreement_items"] == 1
    assert report["overall"]["exact_agreement_rate"] == 0.75
    assert report["overall"]["cohens_kappa"] is not None
    assert report["overall"]["fleiss_kappa"] is not None
    assert report["by_language"]["es"]["cohens_kappa"] == 1.0

    c_rows = _read_csv(consensus)
    d_rows = _read_csv(disagreements)
    assert [r["id"] for r in c_rows] == ["1", "2", "3"]
    assert [r["id"] for r in d_rows] == ["4"]
    assert json.loads(d_rows[0]["annotator_labels"]) == {"a1": "negative", "a2": "neutral"}


def test_adjudicate_majority_vote_with_three_annotators(tmp_path: Path):
    sheet = _write_csv(
        tmp_path / "three.csv",
        ["id", "language", "text", "annotator_id", "label"],
        [
            {"id": "1", "language": "es", "text": "Texto A", "annotator_id": "a1", "label": "negative"},
            {"id": "1", "language": "es", "text": "Texto A", "annotator_id": "a2", "label": "negative"},
            {"id": "1", "language": "es", "text": "Texto A", "annotator_id": "a3", "label": "neutral"},
            {"id": "2", "language": "es", "text": "Texto B", "annotator_id": "a1", "label": "positive"},
            {"id": "2", "language": "es", "text": "Texto B", "annotator_id": "a2", "label": "neutral"},
            {"id": "2", "language": "es", "text": "Texto B", "annotator_id": "a3", "label": "negative"},
        ],
    )
    report = prd.run_adjudicate([sheet], tmp_path / "c.csv", tmp_path / "d.csv")
    assert report["consensus_items"] == 1
    assert report["disagreement_items"] == 1
    assert _read_csv(tmp_path / "c.csv")[0]["expected_label"] == "negative"


def test_split_creates_stratified_disjoint_holdout_with_sha256_manifest(tmp_path: Path):
    rows = []
    idx = 1
    for lang in ("en", "es"):
        for label in ("positive", "neutral", "negative"):
            for k in range(10):
                rows.append(
                    {
                        "id": f"G{idx:03d}",
                        "language": lang,
                        "expected_label": label,
                        "text": f"Unique clean comment {lang} {label} #{k}",
                    }
                )
                idx += 1

    gold = _write_csv(tmp_path / "gold.csv", ["id", "language", "expected_label", "text"], rows)
    out_dir = tmp_path / "splits"
    manifest = prd.run_split(gold, out_dir, holdout_ratio=0.30, seed=42)

    assert manifest["holdout_locked"] is True
    assert manifest["counts"] == {"total": 60, "dev": 42, "test_holdout": 18}
    for stratum in manifest["strata"].values():
        assert stratum == {"total": 10, "dev": 7, "test_holdout": 3}

    dev_rows = _read_csv(out_dir / "dev.csv")
    holdout_rows = _read_csv(out_dir / "test_holdout.csv")
    assert set(r["id"] for r in dev_rows).isdisjoint(r["id"] for r in holdout_rows)
    assert prd.sha256_file(out_dir / "test_holdout.csv") == manifest["files"]["test_holdout.csv"]["sha256"]


def test_split_blocks_residual_pii_and_duplicate_texts(tmp_path: Path):
    gold_pii = _write_csv(
        tmp_path / "gold_pii.csv",
        ["id", "language", "expected_label", "text"],
        [
            {"id": "1", "language": "en", "expected_label": "positive", "text": "Contact john@example.com"},
            {"id": "2", "language": "en", "expected_label": "positive", "text": "Nice park"},
        ],
    )
    with pytest.raises(ValueError, match="residual PII"):
        prd.run_split(gold_pii, tmp_path / "out1")

    gold_dup = _write_csv(
        tmp_path / "gold_dup.csv",
        ["id", "language", "expected_label", "text"],
        [
            {"id": "1", "language": "en", "expected_label": "positive", "text": "Nice park!"},
            {"id": "2", "language": "en", "expected_label": "positive", "text": "  nice   park! "},
        ],
    )
    with pytest.raises(ValueError, match="duplicate text"):
        prd.run_split(gold_dup, tmp_path / "out2")


def test_deidentify_neutralizes_spreadsheet_formulas(tmp_path: Path):
    intake = _write_csv(
        tmp_path / "intake.csv",
        ["record_id", "consent_id", "consent_verified", "collected_at", "source_channel", "language", "raw_text"],
        [
            {
                "record_id": "R1",
                "consent_id": "C1",
                "consent_verified": "true",
                "collected_at": "2026-12-28T00:00:00Z",
                "source_channel": "=HYPERLINK(\"http://evil\")",
                "language": "en",
                "raw_text": "=CMD|' /C calc'!A0",
            }
        ],
    )
    out = tmp_path / "deid.csv"
    prd.run_deidentify(intake, out)
    row = _read_csv(out)[0]
    assert row["text"].startswith("'=")
    assert row["source_channel"].startswith("'=")
    assert prd.unneutralize_csv_cell(row["text"]) == "=CMD|' /C calc'!A0"
    assert prd.unneutralize_csv_cell(prd.neutralize_csv_cell("- El parque mejoró")) == "- El parque mejoró"


def test_kappa_is_none_when_all_ratings_use_one_label():
    assert prd.cohens_kappa(["positive", "positive"], ["positive", "positive"]) is None
    assert prd.fleiss_kappa([["positive", "positive"], ["positive", "positive"]]) is None


def test_adjudicate_threshold_enforces_per_language_and_unrounded_kappa(tmp_path: Path):
    # Spanish has perfect kappa=1.0 (3 balanced items), English has kappa=0.0 (2 items with 1 disagreement)
    rows = [
        {"id": "1", "language": "es", "text": "es pos", "annotator_id": "a1", "label": "positive"},
        {"id": "1", "language": "es", "text": "es pos", "annotator_id": "a2", "label": "positive"},
        {"id": "2", "language": "es", "text": "es neg", "annotator_id": "a1", "label": "negative"},
        {"id": "2", "language": "es", "text": "es neg", "annotator_id": "a2", "label": "negative"},
        {"id": "3", "language": "es", "text": "es neu", "annotator_id": "a1", "label": "neutral"},
        {"id": "3", "language": "es", "text": "es neu", "annotator_id": "a2", "label": "neutral"},
        {"id": "4", "language": "es", "text": "es pos2", "annotator_id": "a1", "label": "positive"},
        {"id": "4", "language": "es", "text": "es pos2", "annotator_id": "a2", "label": "positive"},
        {"id": "7", "language": "es", "text": "es neg2", "annotator_id": "a1", "label": "negative"},
        {"id": "7", "language": "es", "text": "es neg2", "annotator_id": "a2", "label": "negative"},
        {"id": "8", "language": "es", "text": "es neu2", "annotator_id": "a1", "label": "neutral"},
        {"id": "8", "language": "es", "text": "es neu2", "annotator_id": "a2", "label": "neutral"},
        {"id": "5", "language": "en", "text": "en pos", "annotator_id": "a1", "label": "positive"},
        {"id": "5", "language": "en", "text": "en pos", "annotator_id": "a2", "label": "positive"},
        {"id": "6", "language": "en", "text": "en neg", "annotator_id": "a1", "label": "negative"},
        {"id": "6", "language": "en", "text": "en neg", "annotator_id": "a2", "label": "neutral"},
    ]
    sheet = _write_csv(tmp_path / "lang_gate.csv", ["id", "language", "text", "annotator_id", "label"], rows)
    report = prd.run_adjudicate([sheet], tmp_path / "c.csv", tmp_path / "d.csv", kappa_threshold=0.75)
    assert report["overall"]["cohens_kappa"] >= 0.75
    assert report["by_language"]["en"]["cohens_kappa"] < 0.75
    assert report["meets_threshold"] is False


def test_split_refuses_to_overwrite_locked_holdout_without_force(tmp_path: Path):
    rows = [
        {"id": f"G{i}", "language": "en", "expected_label": "positive", "text": f"Clean comment {i}"}
        for i in range(4)
    ]
    gold = _write_csv(tmp_path / "gold.csv", ["id", "language", "expected_label", "text"], rows)
    out_dir = tmp_path / "splits"
    prd.run_split(gold, out_dir)

    with pytest.raises(ValueError, match="locked holdout"):
        prd.run_split(gold, out_dir)

    # Explicit force_overwrite succeeds
    manifest = prd.run_split(gold, out_dir, force_overwrite=True)
    assert manifest["holdout_locked"] is True
