#!/bin/bash
# ForgeBench verifier (Harbor 0.25, shared mode).
# Reward contract - /logs/verifier/reward.txt ALWAYS receives exactly one float:
#   0.0  if any pass_to_pass test fails, or on any crash / missing report
#   1.0  if every pass_to_pass and fail_to_pass test passes
#   else passed_f2p / total_f2p
set -u
LOG_DIR=/logs/verifier
REWARD="0.0"
mkdir -p "$LOG_DIR"

finalize() {
  if ! [[ "$REWARD" =~ ^(0|1)(\.[0-9]+)?$ ]]; then REWARD="0.0"; fi
  printf '%s\n' "$REWARD" > "$LOG_DIR/reward.txt"
}
trap finalize EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

cd /app || exit 1

# Anti-tamper: restore the pinned test tree, then add the feature tests next to Click's
# conftest.py so the `runner` fixture resolves. Pinned SHA, not HEAD, so commits can't evade it.
git checkout --quiet cf19179e8e2fd54c601378cec9e0d21bb12b6fb1 -- tests || exit 1
git clean -fdq -- tests
cp /tests/test_forge_context_ephemeral_meta.py tests/test_forge_context_ephemeral_meta.py

python -m pytest -p no:randomly -p no:cacheprovider -q --no-header \
  --json-report --json-report-file="$LOG_DIR/report.json" tests \
  > "$LOG_DIR/pytest-stdout.txt" 2>&1
echo "pytest exit code: $?" >> "$LOG_DIR/pytest-stdout.txt"

RESULT="$(python /tests/grade.py "$LOG_DIR/report.json" /tests/spec.json)" && REWARD="$RESULT"
exit 0
