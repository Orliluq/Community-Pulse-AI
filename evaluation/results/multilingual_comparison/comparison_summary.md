# Multilingual Sentiment Model Comparison — Run Summary

- **Evaluated at (UTC):** `2026-12-28T19:59:33.812003+00:00`
- **Dataset:** `evaluation/datasets/sentiment_pilot_bilingual.csv` (90 records)
- **Dataset SHA-256 (on-disk LF):** `a7594e0e3d739d45677ac3a15761e29f263cc01e3a70509ff1dc3244267546cf`
- **Dataset SHA-256 (CRLF-normalized):** `b8746b08173cc17fe3b1f10b121efbda8b0c89aa3683aa54cfc74b2bb70bd9c0`
- **Baseline (local):** `cardiffnlp/twitter-roberta-base-sentiment` (rev `daefdd1f6ae9`)
- **Candidate (local):** `cardiffnlp/twitter-xlm-roberta-base-sentiment` (rev `f2f1202b1bde`)
- **Execution device:** `cpu` (local PyTorch, independent of AWS)

## Local Comparative Metrics (Same Environment & Dataset)

| Métrica | Baseline actual (local) | Modelo candidato (local) | Diferencia |
|---|---:|---:|---:|
| Accuracy overall | 62.22% | 94.44% | +32.22 pp |
| Accuracy English | 91.11% | 95.56% | +4.44 pp |
| Accuracy Spanish | 33.33% | 93.33% | +60.00 pp |
| Macro F1 | 61.80% | 94.41% | +32.60 pp |
| English Macro F1 | 91.05% | 95.54% | +4.48 pp |
| Spanish Macro F1 | 16.67% | 93.27% | +76.60 pp |

## Additional Local Metrics (Overall)

| Metric | Baseline (local) | Candidate (local) |
|---|---:|---:|
| Correct predictions | 56/90 | 85/90 |
| Incorrect predictions | 34 | 5 |
| Precision macro | 0.8017 | 0.9524 |
| Recall macro | 0.6222 | 0.9444 |
| F1 macro | 0.6180 | 0.9441 |
| F1 weighted | 0.6180 | 0.9441 |
| Mean local latency (ms) | 35.02 | 20.49 |

## Record-Level Outcome Changes

- Right in both models: **55**
- Fixed by candidate (wrong in baseline → right in candidate): **30**
- Regressed by candidate (right in baseline → wrong in candidate): **1**
- Wrong in both models: **4**

## Historical SageMaker Baseline (Reported Separately)

- **Date:** 2026-11-21 (`20261121T181929Z`)
- **Endpoint:** `community-pulse-sentiment` (`us-east-2`)
- **Overall:** 56/90 (62.22%)
- **English:** 41/45 (91.11%)
- **Spanish:** 15/45 (33.33%)

> **Methodological notes:**
> 1. Model scores are raw softmax outputs and must not be interpreted as calibrated probabilities.
> 2. Local CPU latencies are not directly comparable to AWS SageMaker Serverless latencies.
> 3. Historical SageMaker baseline results are shown separately because runtime conditions differ.
