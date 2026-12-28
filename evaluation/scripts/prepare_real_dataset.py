#!/usr/bin/env python3
"""
prepare_real_dataset.py
-----------------------
Offline CLI implementing the Community Pulse AI real-data evaluation protocol:

  1. ``deidentify``  -- enforces explicit opt-in consent, scrubs common PII
                        patterns, and flags rows for manual PII review.
  2. ``adjudicate``  -- computes inter-annotator agreement (Cohen's kappa for
                        2 annotators, Fleiss' kappa for >=2 equal-count
                        annotators), writes majority-consensus rows, and
                        exports disagreements for human adjudication.
  3. ``split``       -- validates zero duplicates and zero residual PII, then
                        creates a deterministic stratified dev / test_holdout
                        split with SHA-256 manifest locking.

Pure Python standard library; never makes network or AWS calls.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import random
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VALID_LABELS = ("positive", "neutral", "negative")
VALID_LANGUAGES = ("en", "es")
DEFAULT_KAPPA_THRESHOLD = 0.75

# Ordered carefully: URLs and emails before phones/IDs so digits inside URLs
# or emails are scrubbed cleanly as [URL] / [EMAIL].
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_URL_RE = re.compile(r"\b(?:https?://|www\.)[^\s<>\"']+", re.IGNORECASE)
_HANDLE_RE = re.compile(r"(?<!\w)@[A-Za-z0-9_]{2,32}\b")
_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)|\d{2,4})[\s.-]\d{3,4}[\s.-]\d{3,4}(?!\w)"
)
_LONG_ID_RE = re.compile(r"(?<!\d)\d{7,}(?!\d)")

_MANUAL_REVIEW_HINT_RE = re.compile(
    r"\b(?:calle|avenida|av\.|blvd|street|st\.|ave\.|depto|apt\.?|casa\s*#|vecin[oa]|sr\.|sra\.|dr\.|dra\.)\b",
    re.IGNORECASE,
)
_PROPER_NAME_PAIR_RE = re.compile(r"(?<!^)(?<![.!?]\s)\b[A-ZÁÉÍÓÚÑ][a-záéíóúñ]{2,}\s+[A-ZÁÉÍÓÚÑ][a-záéíóúñ]{2,}\b")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def normalise_text_key(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def neutralize_csv_cell(value: str) -> str:
    """Prevent spreadsheet formula execution when human reviewers open CSVs."""
    if value and value.lstrip(" ")[0:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def unneutralize_csv_cell(value: str) -> str:
    """Strip the single-quote prefix added by neutralize_csv_cell before model evaluation."""
    if value.startswith("'") and len(value) > 1 and value[1:].lstrip(" ")[0:1] in ("=", "+", "-", "@", "\t", "\r"):
        return value[1:]
    return value


def scrub_pii(text: str) -> tuple[str, dict[str, int]]:
    """Replace common PII patterns with typed placeholders and return counts."""
    counts: dict[str, int] = {}

    def _sub(pattern: re.Pattern[str], token: str, key: str, value: str) -> str:
        new_value, n = pattern.subn(token, value)
        if n:
            counts[key] = counts.get(key, 0) + n
        return new_value

    cleaned = text
    cleaned = _sub(_URL_RE, "[URL]", "url", cleaned)
    cleaned = _sub(_EMAIL_RE, "[EMAIL]", "email", cleaned)
    cleaned = _sub(_HANDLE_RE, "[HANDLE]", "handle", cleaned)
    cleaned = _sub(_PHONE_RE, "[PHONE]", "phone", cleaned)
    cleaned = _sub(_LONG_ID_RE, "[ID]", "id_number", cleaned)
    return cleaned, counts


def detect_residual_pii(text: str) -> list[str]:
    """Return list of automated PII categories still present in text."""
    found: list[str] = []
    if _EMAIL_RE.search(text):
        found.append("email")
    if _URL_RE.search(text):
        found.append("url")
    if _HANDLE_RE.search(text):
        found.append("handle")
    if _PHONE_RE.search(text):
        found.append("phone")
    if _LONG_ID_RE.search(text):
        found.append("id_number")
    return found


def needs_manual_pii_review(cleaned_text: str, scrub_counts: dict[str, int]) -> bool:
    if scrub_counts:
        return True
    if _MANUAL_REVIEW_HINT_RE.search(cleaned_text):
        return True
    if _PROPER_NAME_PAIR_RE.search(cleaned_text):
        return True
    return False


# ---------------------------------------------------------------------------
# Subcommand 1: deidentify
# ---------------------------------------------------------------------------

def run_deidentify(
    input_path: Path,
    output_path: Path,
    report_path: Path | None = None,
    *,
    drop_unconsented: bool = False,
) -> dict[str, Any]:
    required = {
        "record_id",
        "consent_id",
        "consent_verified",
        "collected_at",
        "source_channel",
        "language",
        "raw_text",
    }
    with input_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames is None or not required.issubset(set(reader.fieldnames)):
            missing = sorted(required - set(reader.fieldnames or []))
            raise ValueError(f"Missing required intake columns: {missing}")
        rows = list(reader)

    seen_ids: set[str] = set()
    deidentified_rows: list[dict[str, str]] = []
    unconsented_ids: list[str] = []
    total_scrubs: Counter[str] = Counter()
    manual_review_count = 0

    for idx, row in enumerate(rows, start=2):
        rid = (row.get("record_id") or "").strip()
        if not rid:
            raise ValueError(f"Row {idx}: empty record_id.")
        if rid in seen_ids:
            raise ValueError(f"Row {idx}: duplicate record_id '{rid}'.")
        seen_ids.add(rid)

        consent_id = (row.get("consent_id") or "").strip()
        consent_ok = (row.get("consent_verified") or "").strip().lower() == "true"
        if not consent_id or not consent_ok:
            if not drop_unconsented:
                raise ValueError(
                    f"Row {idx} (record_id={rid}): missing consent_id or consent_verified != true."
                )
            unconsented_ids.append(rid)
            continue

        language = (row.get("language") or "").strip().lower()
        if language not in VALID_LANGUAGES:
            raise ValueError(f"Row {idx} (record_id={rid}): unsupported language '{language}'.")

        raw_text = (row.get("raw_text") or "").strip()
        if not raw_text:
            raise ValueError(f"Row {idx} (record_id={rid}): empty raw_text.")

        cleaned, counts = scrub_pii(raw_text)
        total_scrubs.update(counts)
        flag_manual = needs_manual_pii_review(cleaned, counts)
        if flag_manual:
            manual_review_count += 1

        deidentified_rows.append(
            {
                "id": rid,
                "language": language,
                "text": neutralize_csv_cell(cleaned),
                "source_channel": neutralize_csv_cell((row.get("source_channel") or "").strip()),
                "needs_manual_pii_review": "true" if flag_manual else "false",
            }
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["id", "language", "text", "source_channel", "needs_manual_pii_review"],
        )
        writer.writeheader()
        writer.writerows(deidentified_rows)

    audit = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "input_rows": len(rows),
        "exported_rows": len(deidentified_rows),
        "dropped_unconsented_rows": len(unconsented_ids),
        "scrubbed_pii_counts": dict(total_scrubs),
        "flagged_for_manual_pii_review": manual_review_count,
        "output_sha256": sha256_file(output_path),
    }
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")
    return audit


# ---------------------------------------------------------------------------
# Subcommand 2: adjudicate (Inter-Annotator Agreement)
# ---------------------------------------------------------------------------

def cohens_kappa(labels_a: list[str], labels_b: list[str]) -> float | None:
    """Compute unweighted Cohen's kappa for two aligned label sequences."""
    n = len(labels_a)
    if n == 0 or n != len(labels_b):
        return None
    observed = sum(1 for a, b in zip(labels_a, labels_b) if a == b) / n
    counts_a = Counter(labels_a)
    counts_b = Counter(labels_b)
    expected = sum((counts_a[c] / n) * (counts_b[c] / n) for c in VALID_LABELS)
    if math.isclose(1.0 - expected, 0.0, abs_tol=1e-12):
        return None
    return (observed - expected) / (1.0 - expected)


def fleiss_kappa(item_label_lists: list[list[str]]) -> float | None:
    """Compute Fleiss' kappa when every item has the same number of ratings k >= 2."""
    if not item_label_lists:
        return None
    k = len(item_label_lists[0])
    if k < 2 or any(len(labels) != k for labels in item_label_lists):
        return None
    n_items = len(item_label_lists)
    total_ratings = n_items * k

    category_totals: Counter[str] = Counter()
    p_i_sum = 0.0
    for labels in item_label_lists:
        c = Counter(labels)
        category_totals.update(c)
        p_i = (sum(v * (v - 1) for v in c.values())) / (k * (k - 1))
        p_i_sum += p_i

    p_bar = p_i_sum / n_items
    p_e = sum((category_totals[cat] / total_ratings) ** 2 for cat in VALID_LABELS)
    if math.isclose(1.0 - p_e, 0.0, abs_tol=1e-12):
        return None
    return (p_bar - p_e) / (1.0 - p_e)


def _compute_iaa_metrics(
    items: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], float | None]:
    multi_rated = [it for it in items.values() if len(it["ratings"]) >= 2]
    if not multi_rated:
        return (
            {
                "multi_rated_items": 0,
                "exact_agreement_rate": None,
                "cohens_kappa": None,
                "fleiss_kappa": None,
            },
            None,
        )

    exact = sum(1 for it in multi_rated if len(set(it["ratings"].values())) == 1)
    exact_rate = exact / len(multi_rated)

    annotator_sets = {frozenset(it["ratings"].keys()) for it in multi_rated}
    ck: float | None = None
    if len(annotator_sets) == 1:
        annotators = sorted(next(iter(annotator_sets)))
        if len(annotators) == 2:
            a1, a2 = annotators
            ck = cohens_kappa(
                [it["ratings"][a1] for it in multi_rated],
                [it["ratings"][a2] for it in multi_rated],
            )

    fk = fleiss_kappa([list(it["ratings"].values()) for it in multi_rated])
    raw_primary = ck if ck is not None else fk
    return (
        {
            "multi_rated_items": len(multi_rated),
            "exact_agreement_rate": round(exact_rate, 4),
            "cohens_kappa": round(ck, 4) if ck is not None else None,
            "fleiss_kappa": round(fk, 4) if fk is not None else None,
        },
        raw_primary,
    )


def run_adjudicate(
    input_paths: list[Path],
    consensus_output: Path,
    disagreements_output: Path,
    report_path: Path | None = None,
    *,
    kappa_threshold: float = DEFAULT_KAPPA_THRESHOLD,
) -> dict[str, Any]:
    required = {"id", "language", "text", "annotator_id", "label"}
    items: dict[str, dict[str, Any]] = {}

    for path in input_paths:
        with path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            if reader.fieldnames is None or not required.issubset(set(reader.fieldnames)):
                missing = sorted(required - set(reader.fieldnames or []))
                raise ValueError(f"{path}: missing required annotation columns: {missing}")

            for idx, row in enumerate(reader, start=2):
                rid = (row.get("id") or "").strip()
                lang = (row.get("language") or "").strip().lower()
                text = unneutralize_csv_cell((row.get("text") or "").strip())
                ann = (row.get("annotator_id") or "").strip()
                label = (row.get("label") or "").strip().lower()

                if not rid or not text or not ann:
                    raise ValueError(f"{path} row {idx}: id, text, and annotator_id are required.")
                if lang not in VALID_LANGUAGES:
                    raise ValueError(f"{path} row {idx}: invalid language '{lang}'.")
                if label not in VALID_LABELS:
                    raise ValueError(f"{path} row {idx}: invalid label '{label}'.")

                if rid not in items:
                    items[rid] = {"id": rid, "language": lang, "text": text, "ratings": {}}
                else:
                    if items[rid]["language"] != lang or items[rid]["text"] != text:
                        raise ValueError(f"{path} row {idx}: inconsistent language/text for id '{rid}'.")
                    if ann in items[rid]["ratings"]:
                        raise ValueError(f"{path} row {idx}: duplicate rating by '{ann}' for id '{rid}'.")

                items[rid]["ratings"][ann] = label

    consensus_rows: list[dict[str, str]] = []
    disagreement_rows: list[dict[str, str]] = []

    for rid in sorted(items):
        it = items[rid]
        ratings: dict[str, str] = it["ratings"]
        counts = Counter(ratings.values())
        top_label, top_count = counts.most_common(1)[0]
        total = len(ratings)

        # Require >=2 annotators and a strict majority (> 50%) for automatic consensus.
        if total >= 2 and top_count > total / 2:
            consensus_rows.append(
                {
                    "id": rid,
                    "language": it["language"],
                    "expected_label": top_label,
                    "text": it["text"],
                }
            )
        else:
            disagreement_rows.append(
                {
                    "id": rid,
                    "language": it["language"],
                    "text": neutralize_csv_cell(it["text"]),
                    "annotator_labels": json.dumps(ratings, ensure_ascii=False, sort_keys=True),
                    "expected_label": "",
                    "adjudication_notes": "",
                }
            )

    consensus_output.parent.mkdir(parents=True, exist_ok=True)
    with consensus_output.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["id", "language", "expected_label", "text"])
        writer.writeheader()
        writer.writerows(consensus_rows)

    disagreements_output.parent.mkdir(parents=True, exist_ok=True)
    with disagreements_output.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["id", "language", "text", "annotator_labels", "expected_label", "adjudication_notes"],
        )
        writer.writeheader()
        writer.writerows(disagreement_rows)

    overall_iaa, overall_raw_kappa = _compute_iaa_metrics(items)
    by_language: dict[str, Any] = {}
    language_raw_kappas: dict[str, float | None] = {}
    for lang in sorted({it["language"] for it in items.values()}):
        lang_items = {k: v for k, v in items.items() if v["language"] == lang}
        lang_iaa, lang_raw = _compute_iaa_metrics(lang_items)
        by_language[lang] = lang_iaa
        language_raw_kappas[lang] = lang_raw

    overall_ok = overall_raw_kappa is not None and overall_raw_kappa >= kappa_threshold
    languages_ok = bool(language_raw_kappas) and all(
        k is not None and k >= kappa_threshold for k in language_raw_kappas.values()
    )
    report = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total_items": len(items),
        "consensus_items": len(consensus_rows),
        "disagreement_items": len(disagreement_rows),
        "kappa_threshold": kappa_threshold,
        "meets_threshold": overall_ok and languages_ok,
        "overall": overall_iaa,
        "by_language": by_language,
    }
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


# ---------------------------------------------------------------------------
# Subcommand 3: split (Stratified dev / test_holdout with SHA-256 lock)
# ---------------------------------------------------------------------------

def run_split(
    input_path: Path,
    output_dir: Path,
    *,
    holdout_ratio: float = 0.30,
    seed: int = 42,
    force_overwrite: bool = False,
) -> dict[str, Any]:
    if not (0.05 <= holdout_ratio <= 0.50):
        raise ValueError("holdout_ratio must be between 0.05 and 0.50.")

    existing_manifest = output_dir / "split_manifest.json"
    existing_holdout = output_dir / "test_holdout.csv"
    if not force_overwrite and (existing_manifest.exists() or existing_holdout.exists()):
        raise ValueError(
            f"Refusing to overwrite existing locked holdout in '{output_dir}'. "
            "Use a new output directory or pass --force-overwrite explicitly."
        )

    required = {"id", "language", "expected_label", "text"}
    with input_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames is None or not required.issubset(set(reader.fieldnames)):
            missing = sorted(required - set(reader.fieldnames or []))
            raise ValueError(f"Missing required gold columns: {missing}")
        rows = list(reader)

    seen_ids: set[str] = set()
    seen_texts: set[str] = set()
    strata: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)

    for idx, row in enumerate(rows, start=2):
        rid = (row.get("id") or "").strip()
        lang = (row.get("language") or "").strip().lower()
        label = (row.get("expected_label") or "").strip().lower()
        text = unneutralize_csv_cell((row.get("text") or "").strip())

        if not rid or not text:
            raise ValueError(f"Row {idx}: id and text are required.")
        if rid in seen_ids:
            raise ValueError(f"Row {idx}: duplicate id '{rid}'.")
        seen_ids.add(rid)

        norm = normalise_text_key(text)
        if norm in seen_texts:
            raise ValueError(f"Row {idx} (id={rid}): duplicate text detected (risk of dev/holdout leakage).")
        seen_texts.add(norm)

        if lang not in VALID_LANGUAGES:
            raise ValueError(f"Row {idx} (id={rid}): invalid language '{lang}'.")
        if label not in VALID_LABELS:
            raise ValueError(f"Row {idx} (id={rid}): invalid expected_label '{label}'.")

        residual = detect_residual_pii(text)
        if residual:
            raise ValueError(
                f"Row {idx} (id={rid}): residual PII detected ({', '.join(residual)}). "
                "De-identify before creating evaluation splits."
            )

        strata[(lang, label)].append(
            {"id": rid, "language": lang, "expected_label": label, "text": text}
        )

    rng = random.Random(seed)
    dev_rows: list[dict[str, str]] = []
    holdout_rows: list[dict[str, str]] = []
    stratum_summary: dict[str, dict[str, int]] = {}

    for key in sorted(strata):
        bucket = list(strata[key])
        if len(bucket) < 2:
            raise ValueError(
                f"Stratum {key} has only {len(bucket)} record(s); need at least 2 to split dev and holdout."
            )
        rng.shuffle(bucket)
        n_holdout = max(1, min(len(bucket) - 1, round(len(bucket) * holdout_ratio)))
        holdout_part = bucket[:n_holdout]
        dev_part = bucket[n_holdout:]

        holdout_rows.extend(holdout_part)
        dev_rows.extend(dev_part)
        stratum_summary[f"{key[0]}:{key[1]}"] = {
            "total": len(bucket),
            "dev": len(dev_part),
            "test_holdout": len(holdout_part),
        }

    dev_rows.sort(key=lambda r: r["id"])
    holdout_rows.sort(key=lambda r: r["id"])

    output_dir.mkdir(parents=True, exist_ok=True)
    dev_path = output_dir / "dev.csv"
    holdout_path = output_dir / "test_holdout.csv"
    manifest_path = output_dir / "split_manifest.json"

    for out_path, data in ((dev_path, dev_rows), (holdout_path, holdout_rows)):
        with out_path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=["id", "language", "expected_label", "text"])
            writer.writeheader()
            writer.writerows(data)

    manifest = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_sha256": sha256_file(input_path),
        "seed": seed,
        "holdout_ratio": holdout_ratio,
        "holdout_locked": True,
        "counts": {
            "total": len(rows),
            "dev": len(dev_rows),
            "test_holdout": len(holdout_rows),
        },
        "strata": stratum_summary,
        "files": {
            "dev.csv": {"sha256": sha256_file(dev_path), "rows": len(dev_rows)},
            "test_holdout.csv": {"sha256": sha256_file(holdout_path), "rows": len(holdout_rows)},
        },
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Community Pulse AI real-data evaluation protocol CLI."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_deid = sub.add_parser("deidentify", help="Validate consent and scrub PII from raw intake CSV.")
    p_deid.add_argument("--input", type=Path, required=True)
    p_deid.add_argument("--output", type=Path, required=True)
    p_deid.add_argument("--report", type=Path, default=None)
    p_deid.add_argument(
        "--drop-unconsented",
        action="store_true",
        help="Drop rows without verified consent instead of failing.",
    )

    p_adj = sub.add_parser("adjudicate", help="Compute IAA (Cohen's/Fleiss' kappa) and export disagreements.")
    p_adj.add_argument("--inputs", type=Path, nargs="+", required=True)
    p_adj.add_argument("--consensus-output", type=Path, required=True)
    p_adj.add_argument("--disagreements-output", type=Path, required=True)
    p_adj.add_argument("--report", type=Path, default=None)
    p_adj.add_argument("--kappa-threshold", type=float, default=DEFAULT_KAPPA_THRESHOLD)

    p_split = sub.add_parser("split", help="Create deterministic stratified dev and locked test_holdout splits.")
    p_split.add_argument("--input", type=Path, required=True)
    p_split.add_argument("--output-dir", type=Path, required=True)
    p_split.add_argument("--holdout-ratio", type=float, default=0.30)
    p_split.add_argument("--seed", type=int, default=42)
    p_split.add_argument(
        "--force-overwrite",
        action="store_true",
        help="Allow overwriting an existing locked holdout split in --output-dir.",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "deidentify":
            result = run_deidentify(
                args.input,
                args.output,
                args.report,
                drop_unconsented=args.drop_unconsented,
            )
        elif args.command == "adjudicate":
            result = run_adjudicate(
                args.inputs,
                args.consensus_output,
                args.disagreements_output,
                args.report,
                kappa_threshold=args.kappa_threshold,
            )
        elif args.command == "split":
            result = run_split(
                args.input,
                args.output_dir,
                holdout_ratio=args.holdout_ratio,
                seed=args.seed,
                force_overwrite=args.force_overwrite,
            )
        else:
            raise ValueError(f"Unknown command: {args.command}")
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
