#!/usr/bin/env bash
# Run one Verilog demo scenario with Icarus and the Python trace checker.
# Usage: scripts/run_sim.sh [full|same_addr|reject|pause|stream|stress|patrol]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCEN="${1:-full}"
case "$SCEN" in
  full) ID=0 ;;
  same_addr) ID=1 ;;
  reject) ID=2 ;;
  pause) ID=3 ;;
  stream) ID=4 ;;
  stress) ID=5 ;;
  patrol) ID=6 ;;
  *) echo "unknown scenario: $SCEN"; exit 2 ;;
esac

# Unprivileged local EDA install (see scripts/setup_local_eda.sh), if present.
if [ -d "$HOME/eda/bin" ] && ! command -v iverilog >/dev/null 2>&1; then
  export PATH="$HOME/eda/bin:$PATH"
fi
command -v iverilog >/dev/null || { echo "iverilog not found (run scripts/setup_local_eda.sh or apt install iverilog)"; exit 3; }
command -v vvp >/dev/null || { echo "vvp not found"; exit 3; }

OUT="$ROOT/results/demo/$SCEN"
mkdir -p "$OUT"
cp "$ROOT/sim/thresholds.hex" "$OUT/thresholds.hex"

echo "[run_sim] compiling $SCEN (SCEN=$ID) ..."
iverilog -g2012 -DSIM -Wall \
  -o "$OUT/tb_demo.vvp" \
  "$ROOT/rtl/threshold_ram.v" \
  "$ROOT/rtl/sfifo.v" \
  "$ROOT/rtl/patrol_monitor.v" \
  "$ROOT/rtl/threshold_ctrl.v" \
  "$ROOT/sim/tb_demo.v"

echo "[run_sim] running vvp ..."
# Patrol fault parameters default to the canonical acceptance case
# (backup channel 2, bit 0, window cycle 10); override via env if needed:
#   PAT_CH=7 PAT_BIT=15 PAT_CYC=31 scripts/run_sim.sh patrol
PAT_PLUS=""
if [ "$SCEN" = "patrol" ]; then
  PAT_CH="${PAT_CH:-2}"; PAT_BIT="${PAT_BIT:-0}"; PAT_CYC="${PAT_CYC:-10}"
  PAT_PLUS="+PATROL_CH=$PAT_CH +PATROL_BIT=$PAT_BIT +PATROL_CYC=$PAT_CYC"
fi
( cd "$OUT" && vvp tb_demo.vvp +SCEN="$ID" $PAT_PLUS > run.log 2>&1 )

grep -E 'TB_RESULT|STREAM accepted' "$OUT/run.log" || true

echo "[run_sim] independent Python checks ..."
CHECK_ARGS=("$OUT/trace.jsonl" "$SCEN")
if [ "$SCEN" = "patrol" ]; then
  # Keep the independent checker aligned with the plusargs actually simulated.
  CHECK_ARGS+=("$PAT_CH" "$PAT_BIT" "$PAT_CYC")
fi
python3 -I "$ROOT/tests/check_trace.py" "${CHECK_ARGS[@]}" | tee "$OUT/check.txt"

grep -q 'TB_RESULT PASS' "$OUT/run.log"
grep -q 'TRACE_CHECK RESULT PASS' "$OUT/check.txt"
echo "[run_sim] PASS: $SCEN artifacts in $OUT"
