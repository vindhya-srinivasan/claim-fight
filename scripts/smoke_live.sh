#!/usr/bin/env bash
# ~3 minutes: two cases + the memory scenario against the real model, to catch config problems early.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; [ -f .env ] && . ./.env; set +a
export PYTHONPATH=src
python -m evals.harness --reps 1 --only MN01,BE01 --imr 0 --out /tmp/claimfight_smoke
