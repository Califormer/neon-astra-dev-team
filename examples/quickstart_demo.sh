#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
repo="$tmp/repo"
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export DEMO_GATE="$root/examples/review_gate.py"
git init -q -b main "$repo"
git -C "$repo" config user.name Demo
git -C "$repo" config user.email demo@example.invalid
git -C "$repo" commit -qm initial --allow-empty

run_case() {
    local expected=$1 edit=$2 setup=${3:-} before after rc=0
    before=$(git -C "$repo" rev-parse main)
    python3 -B "$root/scripts/workflow_runner.py" --repo "$repo" \
        --allow-env DEMO_GATE \
        --dev-cmd "$edit && git add . && git commit -qm demo" \
        --test-cmd 'test "$(cat greeting.txt)" = hello' \
        --review-cmd "$setup"'python3 -I "$DEMO_GATE"' > "$tmp/run" || rc=$?
    after=$(git -C "$repo" rev-parse main)
    if [[ $expected == PASS ]]; then
        [[ $rc == 0 && $after != "$before" ]]
        [[ $(git -C "$repo" show main:greeting.txt) == hello ]]
        echo "Promoted main to $after"
    else
        python3 - "$tmp/run" "$expected" <<'PYTHON'
import json, sys
with open(sys.argv[1]) as result:
    error = json.load(result)["error"]
verdict = json.loads(error.split(": ", 1)[1])
if verdict["verdict"] != "BLOCKED" or sys.argv[2] not in verdict["reason_codes"]:
    raise SystemExit(error)
print(json.dumps(verdict))
PYTHON
        [[ $rc != 0 && $after == "$before" ]]
        echo "Unchanged main at $before"
    fi
}

run_case PASS 'echo hello > greeting.txt'
run_case PROTECTED_PATH 'echo policy > SECURITY.md'
run_case DIFF_TOO_LARGE 'awk "BEGIN {for(i=0;i<501;i++) print i}" > large.txt'
run_case MISSING_EVIDENCE 'echo more > extra.txt' 'unset NA_VERIFICATION_EVIDENCE_PATH; '
