#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
repo="$tmp/repo"
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export DEMO_GATE="$root/examples/review_gate.py" DEMO_RESULT="$tmp/verdict"
git init -q -b main "$repo"
git -C "$repo" config user.name Demo
git -C "$repo" config user.email demo@example.invalid
git -C "$repo" commit -qm initial --allow-empty

run_case() {
    local expected=$1 edit=$2 setup=${3:-} before after rc=0
    before=$(git -C "$repo" rev-parse main)
    : > "$DEMO_RESULT"
    python3 -B "$root/scripts/workflow_runner.py" --repo "$repo" \
        --require-structured-verdict --allow-env DEMO_GATE,DEMO_RESULT \
        --dev-cmd "$edit && git add . && git commit -qm demo" \
        --test-cmd 'test "$(cat greeting.txt)" = hello' \
        --review-cmd "$setup"'python3 -I "$DEMO_GATE" > "$DEMO_RESULT"
            rc=$?; cat "$DEMO_RESULT"; exit "$rc"' > "$tmp/run" || rc=$?
    after=$(git -C "$repo" rev-parse main)
    cat "$DEMO_RESULT"
    if ! grep -q "\"$expected\"" "$DEMO_RESULT"; then
        cat "$tmp/run" >&2
        exit 1
    fi
    if [[ $expected == PASS ]]; then
        [[ $rc == 0 && $after != "$before" ]]
        [[ $(git -C "$repo" show main:greeting.txt) == hello ]]
        echo "Promoted main to $after"
    else
        grep -q '"verdict": "BLOCKED"' "$DEMO_RESULT"
        [[ $rc != 0 && $after == "$before" ]]
        echo "Unchanged main at $before"
    fi
}

run_case PASS 'echo hello > greeting.txt'
run_case PROTECTED_PATH 'echo policy > SECURITY.md'
run_case DIFF_TOO_LARGE 'awk "BEGIN {for(i=0;i<501;i++) print i}" > large.txt'
run_case MISSING_EVIDENCE 'echo more > extra.txt' 'unset NA_VERIFICATION_EVIDENCE_PATH; '
