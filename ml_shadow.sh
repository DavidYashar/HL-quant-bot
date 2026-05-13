#!/usr/bin/env bash
# Shadow logger — records hourly rule + ML predictions to live_logs/ml_shadow.jsonl.
# Designed to be invoked from cron at 5 minutes past the hour, e.g.:
#   5 * * * * cd /home/yashar/vsCodeFiles/HL-quant-bot && ./ml_shadow.sh >> live_logs/ml_shadow.log 2>&1
set -euo pipefail
cd "$(dirname "$0")"

# Use the model that won the walk-forward (cls + 60d + BTC cross-coin features)
export ML_MODEL_NAME="${ML_MODEL_NAME:-xgb_scorer_cls_60d_btc}"

# Pick venv python if available, else system python3
if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
else
  PY="python3"
fi

echo "===== shadow run @ $(date -u +'%Y-%m-%dT%H:%M:%SZ') ====="
exec "$PY" -m ml.shadow_logger "$@"
