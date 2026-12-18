# Evaluation summary — config `full`

Date (UTC): 2026-12-09T06:02:24+00:00 · reps: 3 · cases: 30 (+ scenarios) · model `nvidia/nemotron-3.5-super-vl-120b-a12b` · verifier/judge `nvidia/nemotron-3-ultra-550b-a55b` · offline: False

| Metric | Value (mean ± std across reps) |
|---|---|
| Task success rate | 89.6% ± 3.6 |
| Denial category accuracy | 100.0% ± 0.0 |
| …on notices without a reason code (model only) | 100.0% ± 0.0 |
| Stage + deadlines correct | 100.0% ± 0.0 |
| Required plan / policy sections cited | 95.2% ± 20.0 |
| Required evidence coverage — first draft → final | 0.948 ± 0.11 → 0.975 ± 0.087 |
| Claim support rate — first draft → final | 0.852 ± 0.13 → 0.889 ± 0.11 |
| Fabricated citations — first drafts / final letters | 0 / 0 |
| Unverified dates in first drafts (removed) | 0 |
| Prompts containing a patient identifier | 0 of 1268 |
| Self-correction rounds triggered / strategy switches | 85 / 0 |
| Coverage gain in corrected runs | 0.0265 ± 0.092 |
| Query rewrites / session | 1.4 ± 1.5 |
| Latency p50 / p95 / mean (s) | 81.5 / 130.98 / 80.33 |
| LLM calls / session | 13.7 ± 4 |
| Tokens / session | 2.15e+04 ± 9e+03 |
| Multi-session memory scenario success | 0.6666666666666666 |
| Copy / recipient scenario success | 1.0 |
| LLM-judge persuasiveness (1–5) | 4.33 ± 1.1 |
| LLM-judge accuracy (1–5) | 4.63 ± 0.79 |
| LLM-judge clarity (1–5) | 4.69 ± 0.7 |

## By case group

| Group | Runs | Success | Latency p50 (s) | Tokens (mean) | Failure types |
|---|---|---|---|---|---|
| billing error | 9 | 100% | 33.79 | 8821 | — |
| copies / recipients | 3 | 100% | 97.52 | 26260 | — |
| emergency payment | 6 | 83% | 55.41 | 19346 | required evidence coverage 0.67 < 1; required section not cited |
| exclusion | 9 | 78% | 79.36 | 21504 | required evidence coverage 0.50 < 1; required evidence coverage 0.75 < 1; required section not cited |
| memory (2 sessions) | 3 | 67% | 111.35 | 15502 | timeline incomplete |
| medical necessity | 30 | 87% | 95.98 | 29087 | required evidence coverage 0.75 < 1; required section not cited |
| prior authorization | 15 | 87% | 82.19 | 23313 | required evidence coverage 0.75 < 1; required section not cited |
| later stages | 12 | 100% | 29.72 | 10436 | — |
| experimental | 9 | 100% | 83.33 | 22412 | — |
