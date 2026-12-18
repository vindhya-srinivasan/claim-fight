#!/usr/bin/env bash
# Produces every number in docs/EVALUATION_REPORT.md. Needs CLAIMFIGHT_LLM_API_KEY in .env.
# ~1.5-3 h on NIM free tier. Keep the laptop awake:  caffeinate -i scripts/run_all_evals.sh
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; [ -f .env ] && . ./.env; set +a
export PYTHONPATH=src
mkdir -p evals/results
python -m pytest -q | tee "evals/results/pytest_$(date -u +%Y%m%dT%H%M%SZ).txt"
python -m evals.adversarial
python -m evals.harness --reps 3 --judge
python -m evals.harness --config single_shot --reps 1
python -m evals.make_report
python scripts/capability_map.py
echo "Done -> docs/EVALUATION_REPORT.md"
