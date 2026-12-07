# AutoCedar CedarBench Performance Summary

This file records the locally verified performance artifacts currently present
in the repository for paper reporting.

## Full CedarBench GPT-5.5 Run

Source artifact:
`experiments/cedarbench_aitl_fast/cedarbench-aitl-fast-gpt55-low-20260630/scenario_results.jsonl`

| Model configuration | Scenarios | Converged | Rate | Mean iterations | Median iterations | Max iterations | Wall-clock time | Tokens | Est. cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| GPT-5.5 low, AutoCedar AITL fast path | 221 | 221 | 100.0% | 1.67 | 1 | 20 | 5434.74s | 2,007,477 | $8.9441 |

Notes:

- All 221 rows report `model = phase1_model = phase2_model = gpt-5.5`.
- Mean wall-clock time per scenario is 24.59s.
- Mean token usage per scenario is 9,083.61 tokens.
- The summary artifact for this run is
  `experiments/cedarbench_aitl_fast/cedarbench-aitl-fast-gpt55-low-20260630/summary.json`.

## Locally Verified Haiku Final Subset

Source artifacts:
`eval_runs/github_postfix/`, `eval_runs/clinical_postfix/`,
`eval_runs/doccloud_postfix/`, `eval_runs/streaming_postfix/`,
`eval_runs/tax_postfix/`, and `eval_runs/realworld/`.

| Model configuration | Scenarios | Converged | Rate | Mean iterations | Median iterations | Max iterations | Wall-clock time | Tokens | Est. cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Opus 4.6 planner + Haiku 4.5 synthesizer | 66 | 66 | 100.0% | 2.48 | 2 | 6 | 1897.52s | 1,088,348 | $14.1454 |

Notes:

- These are the final/non-test Haiku artifacts locally present in `eval_runs`.
- The runs use `phase1_model = claude-opus-4-6` and
  `phase2_model = claude-haiku-4-5-20251001`.
- Mean wall-clock time per scenario is 28.75s.
- Mean token usage per scenario is 16,490.12 tokens.
- This is not a full 221-scenario Haiku run artifact. It is the locally
  verifiable final subset.

## Haiku Including Scratch/Fallback Artifacts

If older scratch and fallback runs are included to maximize scenario coverage,
the repository contains 71 unique Haiku-associated scenario results.

| Model configuration | Scenarios | Converged | Rate | Mean iterations | Median iterations | Max iterations | Wall-clock time | Tokens | Est. cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Haiku-associated rows, deduped by scenario | 71 | 67 | 94.37% | 3.48 | 2 | 20 | 2527.69s | 1,870,950 | $16.9540 |

This row should be treated as diagnostic only because it mixes final runs with
older scratch/pre-fix artifacts.
