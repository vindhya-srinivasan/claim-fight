# Evaluation summary — config `single_shot`

Date (UTC): 2026-12-09T08:20:33+00:00 · reps: 1 · cases: 30 (+ scenarios) · model `nvidia/nemotron-3.5-super-vl-120b-a12b` · verifier/judge `nvidia/nemotron-3-ultra-550b-a55b` · offline: False

| Metric | Value (mean ± std across reps) |
|---|---|
| Task success rate | 68.8% ± 0.0 |
| Denial category accuracy | 100.0% ± 0.0 |
| …on notices without a reason code (model only) | 100.0% ± 0.0 |
| Stage + deadlines correct | 100.0% ± 0.0 |
| Required plan / policy sections cited | 89.3% ± 31.5 |
| Required evidence coverage — first draft → final | 0.917 ± 0.13 → 0.917 ± 0.13 |
| Claim support rate — first draft → final | 0.872 ± 0.13 → 0.872 ± 0.13 |
| Fabricated citations — first drafts / final letters | 0 / 0 |
| Unverified dates in first drafts (removed) | 0 |
| Prompts containing a patient identifier | 0 of 262 |
| Self-correction rounds triggered / strategy switches | 0 / 0 |
| Coverage gain in corrected runs | n/a |
| Query rewrites / session | 0 ± 0 |
| Latency p50 / p95 / mean (s) | 33.13 / 56.98 / 34.64 |
| LLM calls / session | 8.38 ± 2 |
| Tokens / session | 9.43e+03 ± 3.7e+03 |
| Multi-session memory scenario success | 1.0 |
| Copy / recipient scenario success | 1.0 |

## By case group

| Group | Runs | Success | Latency p50 (s) | Tokens (mean) | Failure types |
|---|---|---|---|---|---|
| billing error | 3 | 67% | 18.9 | 5554 | required evidence coverage 0.67 < 1 |
| copies / recipients | 1 | 100% | 47.31 | 11195 | — |
| emergency payment | 2 | 0% | 22.35 | 6944 | required evidence coverage 0.67 < 1; required section not cited |
| exclusion | 3 | 67% | 30.58 | 9686 | required evidence coverage 0.75 < 1 |
| memory (2 sessions) | 1 | 100% | 93.67 | 10718 | — |
| medical necessity | 10 | 80% | 40.23 | 12034 | required evidence coverage 0.75 < 1 |
| prior authorization | 5 | 40% | 25.07 | 8965 | actions [] != gold ['send_appeal']; approved letter was not sent; required evidence coverage 0.75 < 1; required section not cited; run status error |
| later stages | 4 | 75% | 15.47 | 4887 | sent letter not correctly re-identified |
| experimental | 3 | 100% | 52.72 | 11835 | — |
