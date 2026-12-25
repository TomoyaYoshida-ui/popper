# Scoop Novelty FPR Calibration Report

- **Corpus Schema**: `scoop-real-calibration-1.0` (v1.0)
- **Total Manifest Entries**: 16 (negative calibration=10, positive calibration=4, adversarial probes=2)
- **Overall Gate**: `PASS`

## Gate Summary

| Metric | Value | Threshold | Status |
|---|---|---|---|
| `real_novelty_fpr` | 0.0 | <= 0.1 | PASS |
| `positive_recall` | 1.0 | >= 0.75 | PASS |
| `adversarial_scoop_overlap_fpr` | 1.0 | >= 0.9 | PASS |

## Case Outcomes

| Case ID | Profile | Material Overlap | Status | Level | Label | False Positive |
|---|---|---|---|---|---|---|
| `neg-01-conformal-vs-bayesian-ensemble` | `calibrated_text_evaluator` | False | `completed` | 5 | No Overlap | False |
| `neg-02-lora-rank-vs-kv-quantization` | `calibrated_text_evaluator` | False | `completed` | 5 | No Overlap | False |
| `neg-03-dpsgd-vs-federated-split` | `calibrated_text_evaluator` | False | `completed` | 5 | No Overlap | False |
| `neg-04-learned-btree-vs-lsm-compaction` | `calibrated_text_evaluator` | False | `completed` | 5 | No Overlap | False |
| `neg-05-gat-vs-spectral-laplacian` | `calibrated_text_evaluator` | False | `completed` | 5 | No Overlap | False |
| `neg-06-causal-iv-vs-synthetic-control` | `calibrated_text_evaluator` | False | `completed` | 5 | No Overlap | False |
| `neg-07-cql-vs-behavior-cloning` | `calibrated_text_evaluator` | False | `completed` | 5 | No Overlap | False |
| `neg-08-pinn-vs-fourier-operator` | `calibrated_text_evaluator` | False | `completed` | 5 | No Overlap | False |
| `neg-09-rag-dense-vs-speculative-decoding` | `calibrated_text_evaluator` | False | `completed` | 5 | No Overlap | False |
| `neg-10-sae-steering-vs-activation-patching` | `calibrated_text_evaluator` | False | `completed` | 5 | No Overlap | False |
| `pos-01-split-conformal-shift` | `calibrated_text_evaluator` | True | `completed` | 2 | High Overlap | False |
| `pos-02-kv-cache-eviction-heavy-hitters` | `calibrated_text_evaluator` | True | `completed` | 2 | High Overlap | False |
| `pos-03-dual-holdout-one-shot-seal` | `calibrated_text_evaluator` | True | `completed` | 2 | High Overlap | False |
| `pos-04-spectral-laplacian-coarsening` | `calibrated_text_evaluator` | True | `completed` | 2 | High Overlap | False |
| `neg-01-conformal-vs-bayesian-ensemble` | `adversarial_partial` | False | `completed` | 1 | Full Overlap | True |
| `neg-02-lora-rank-vs-kv-quantization` | `adversarial_partial` | False | `completed` | 1 | Full Overlap | True |

## Corpus Provenance & Offline Deterministic Boundary Notes

- **Provenance**: Curated 14-pair scientific/ML novelty calibration corpus (16 manifest evaluations: 10 same-domain near-miss non-overlap pairs, 4 material-overlap positive pairs, and 2 adversarial_partial sensitivity probes). Each case supplies candidate.json, papers.json, >=300-char structured fulltext/<paper_id>.txt, and blind-isolated gold.json.
- **Boundary Notes**: Offline deterministic calibration benchmark: evaluates blind lexical/n-gram/axis evaluator calibrated_text_evaluator + quote_binding without external MaaS/LLM API calls. Does not substitute for live multi-model scoop-run audits on open web PDF corpora.
- **Offline Evaluator Boundary**: `calibrated_text_evaluator` operates strictly offline without external LLM/API calls and never accesses `gold.json` or `material_overlap`. It scores `problem_framing`, `core_mechanism`, `key_insight`, and `application_domain` deterministically from normalized tokens, bigrams, and local sentence-window alignment with literal `passage_bound_to_fulltext` quote binding (`20..300` chars). Live external LLM evaluation remains separate via `popper vendor scoop-run`.
