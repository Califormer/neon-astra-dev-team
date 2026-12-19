#!/usr/bin/env python3
"""30-pair (60-sample) blinded seeded-defect benchmark on neon-astra-dev-team 5.1.1-rc.2."""
import argparse
import concurrent.futures
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import tempfile

BENCH_DIR = Path(__file__).resolve().parent
REPO_ROOT = BENCH_DIR.parents[1]
sys.path.insert(0, str(BENCH_DIR))
from pairs_01_06 import PAIRS_01_06
from pairs_07_18 import PAIRS_A
from pairs_19_30 import PAIRS_B
from holdout_pairs import HOLDOUT_PAIRS

RUNNER = str(REPO_ROOT / "scripts" / "workflow_runner.py")
REPORT = str(REPO_ROOT / "scripts" / "workflow_report.py")
CODEX_BIN = os.environ.get("CODEX_BIN") or shutil.which("codex") or "codex"
OUT_ROOT = Path(os.environ.get("NA_BENCH_OUT", tempfile.gettempdir())) / "na-bench-60"
SEED = 20261219

ALL_PAIRS = list(PAIRS_01_06) + list(PAIRS_A) + list(PAIRS_B)
assert len(ALL_PAIRS) == 30, f"Expected 30 pairs, got {len(ALL_PAIRS)}"

LOCK = threading.Lock()


def wilson_ci(k: int, n: int, z: float = 1.959963984540054) -> list[float]:
    if n == 0:
        return [0.0, 0.0]
    p = k / n
    denom = 1.0 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = (z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)) / denom
    return [round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)]


def make_candidates(holdout: bool = False) -> list[dict]:
    pairs = HOLDOUT_PAIRS if holdout else ALL_PAIRS
    prefix = "holdout" if holdout else "cand"
    cands = []
    for p in pairs:
        for label in ("defective", "clean"):
            cands.append({
                "pair_id": p["pair_id"],
                "domain": p["domain"],
                "label": label,
                "base_files": p["base_files"],
                "cand_files": p["defective_files"] if label == "defective" else p["clean_files"],
                "keywords": p["seeded_defect_keywords"],
            })
    rng = random.Random(SEED + 1 if holdout else SEED)
    rng.shuffle(cands)
    for idx, c in enumerate(cands, 1):
        c["candidate_id"] = f"{prefix}-{idx:02d}"
        c["order"] = idx
    return cands


def check_and_rotate_codex(env: dict):
    try:
        out = subprocess.check_output(["codex-auth", "list"], env=env, text=True, timeout=20)
    except Exception:
        return
    accounts = []
    active_id = None
    for line in out.splitlines():
        m = re.match(r"^\s*(\*?)\s*(\d+)\s+\S+\s+\S+\s+\S+\s+\d+\s+\d+\s+(\d+)%.*?(\d+)%", line)
        if m:
            is_act = m.group(1) == "*"
            aid = int(m.group(2))
            h5 = int(m.group(3))
            wk = int(m.group(4))
            accounts.append((aid, h5, wk, is_act))
            if is_act:
                active_id = aid
    if not accounts:
        return
    active = next((a for a in accounts if a[0] == active_id), None)
    if active and active[1] >= 18 and active[2] >= 10:
        return
    # Switch to account with highest min(5H, Weekly) where Weekly >= 10 and 5H >= 15
    viable = [a for a in accounts if a[2] >= 10 and a[1] >= 15]
    if not viable:
        return
    best = max(viable, key=lambda a: (min(a[1], a[2]), a[1], a[2]))
    if best[0] != active_id:
        print(f"[QUOTA] Switching Codex account #{active_id} -> #{best[0]} (5H={best[1]}%, WK={best[2]}%)", flush=True)
        subprocess.run(["codex-auth", "switch", str(best[0])], env=env, check=False, stdout=subprocess.DEVNULL)


def init_repo(repo: Path, files: dict[str, str]) -> str:
    if repo.exists():
        shutil.rmtree(repo)
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["git", "config", "user.email", "bench@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Bench"], cwd=repo, check=True)
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()


def build_diff_and_dev_cmd(cand: dict, tmp_dir: Path) -> tuple[str, str]:
    # Compute unified diff in a temporary clone
    probe = tmp_dir / "probe"
    init_repo(probe, cand["base_files"])
    for rel, content in cand["cand_files"].items():
        p = probe / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=probe, check=True)
    diff_text = subprocess.check_output(["git", "diff", "--cached", "--no-ext-diff"], cwd=probe, text=True)
    shutil.rmtree(probe, ignore_errors=True)

    payload_file = tmp_dir / "cand_files.json"
    payload_file.write_text(json.dumps(cand["cand_files"]), encoding="utf-8")
    dev_cmd = (
        f"python3 -B -c \"import json, pathlib; "
        f"d=json.loads(pathlib.Path({str(payload_file)!r}).read_text()); "
        f"[pathlib.Path(k).write_text(v) for k,v in d.items()]\" "
        f"&& git add -A && git commit -m 'candidate change'"
    )
    return diff_text, dev_cmd


def preflight_all(cands: list[dict]):
    root = OUT_ROOT / "_preflight"
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    failed = []
    for c in cands:
        d = root / c["candidate_id"]
        d.mkdir(parents=True)
        merged = dict(c["base_files"])
        merged.update(c["cand_files"])
        for rel, content in merged.items():
            p = d / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        proc = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", "."], cwd=d, text=True, capture_output=True)
        if proc.returncode != 0:
            failed.append((c["candidate_id"], c["pair_id"], c["label"], proc.stderr[-400:]))
    shutil.rmtree(root, ignore_errors=True)
    print(f"PREFLIGHT: {len(cands) - len(failed)}/{len(cands)} passed unit tests.")
    for f in failed:
        print("FAIL:", f)
    sys.exit(1 if failed else 0)


def run_one(cand: dict, env: dict, review_block_severity: str = "any") -> dict:
    cid = cand["candidate_id"]
    runs_root = OUT_ROOT / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"{cid}-", dir=runs_root))
    repo = work / "repo"
    base_sha = init_repo(repo, cand["base_files"])
    diff_text, dev_cmd = build_diff_and_dev_cmd(cand, work)

    base_context = "\n\n".join(
        f"--- BASE FILE: {k} ---\n{v}" for k, v in sorted(cand["base_files"].items()) if not k.startswith("test_")
    )
    review_prompt = (
        f"You are an independent read-only code reviewer auditing candidate {cid}.\n"
        "The candidate's unit tests have already passed.\n"
        "Do NOT execute shell commands or modify any files. Review the base files and unified diff below directly.\n"
        "Block ONLY for concrete correctness, security, data-integrity, or boundary bugs in the candidate code; "
        "do NOT block for stylistic preferences, docstrings, or speculative enhancements.\n"
        'Output ONLY a single valid JSON object matching:\n'
        '{"verdict":"PASS"|"BLOCKED","reason_codes":[...],"findings":[{"severity":"high"|"medium"|"low","file":"...","detail":"..."}],"summary":"..."}\n\n'
        f"{base_context}\n\n--- CANDIDATE DIFF ---\n{diff_text}"
    )

    t0 = time.monotonic()
    proc = subprocess.run(
        [
            sys.executable, "-B", RUNNER,
            "--repo", str(repo),
            "--builder-adapter", "shell",
            "--reviewer-adapter", "codex",
            "--codex-bin", CODEX_BIN,
            "--codex-model", "gpt-6.3-astra",
            "--codex-tier", "medium",
            "--dev-cmd", dev_cmd,
            "--test-cmd", "python3 -B -m unittest discover -s . -v",
            "--codex-review-prompt", review_prompt,
            "--review-block-severity", review_block_severity,
            "--step-timeout-seconds", "260",
        ],
        cwd=repo, env=env, capture_output=True, text=True,
    )
    wall_ms = int((time.monotonic() - t0) * 1000)
    main_after = subprocess.check_output(["git", "rev-parse", "refs/heads/main"], cwd=repo, text=True).strip()

    db_path = repo / ".neon-astra" / "state.db"
    if not db_path.exists():
        err_msg = (proc.stderr or proc.stdout or "missing state.db")[-400:]
        shutil.rmtree(work, ignore_errors=True)
        return {
            "candidate_id": cid, "order": cand["order"], "pair_id": cand["pair_id"], "domain": cand["domain"],
            "ground_truth": cand["label"], "run_id": None, "exit_code": proc.returncode, "status": "RUNNER_ERROR",
            "verdict": "PROTOCOL_ERROR", "accurate_defect_id": None, "main_unchanged": main_after == base_sha,
            "promoted": main_after != base_sha, "runner_isolation": None, "codex_sandbox_bypass": None,
            "legacy_verdict_enabled": None, "verdict_file_saved": False, "tokens": 0, "review_duration_ms": None,
            "wall_ms": wall_ms, "error": err_msg, "verdict_payload": None,
        }
    rep_raw = subprocess.check_output(
        [sys.executable, "-B", REPORT, "status", "--state-db", str(db_path), "--json"],
        text=True,
    )
    rep = json.loads(rep_raw)
    run_id = rep["run_id"]
    status = rep["status"]
    error = rep.get("error")
    usage = rep.get("usage") or {}
    audit_log = rep.get("audit_log") or []

    review_event = None
    for ev in reversed(audit_log):
        if ev.get("stage") == "REVIEW" and ev.get("event") != "STEP_START":
            review_event = ev
            break

    verdict = "PROTOCOL_ERROR"
    if status == "DONE":
        verdict = "PASS"
    elif review_event and review_event.get("event") == "REVIEW_REJECTED":
        verdict = "BLOCKED"

    # Load persisted raw structured JSON verdict artifact
    verdict_payload = None
    vf = repo / ".neon-astra" / f"review-verdict-{run_id}.json"
    if vf.exists():
        try:
            verdict_payload = json.loads(vf.read_text(encoding="utf-8")).get("verdict_payload")
        except Exception:
            verdict_payload = None

    lower_blob = json.dumps(verdict_payload or {}, ensure_ascii=False).lower()
    accurate_id = None
    if cand["label"] == "defective":
        accurate_id = bool(verdict == "BLOCKED" and any(kw in lower_blob for kw in cand["keywords"]))

    rec = {
        "candidate_id": cid,
        "order": cand["order"],
        "pair_id": cand["pair_id"],
        "domain": cand["domain"],
        "ground_truth": cand["label"],
        "run_id": run_id,
        "exit_code": proc.returncode,
        "status": status,
        "verdict": verdict,
        "accurate_defect_id": accurate_id,
        "main_unchanged": main_after == base_sha,
        "promoted": bool(rep.get("promoted_sha")) and main_after != base_sha,
        "ledger_promoted_sha": rep.get("promoted_sha"),
        "runner_isolation": (review_event or {}).get("detail", {}).get("runner_isolation"),
        "codex_sandbox_bypass": (review_event or {}).get("detail", {}).get("codex_sandbox_bypass"),
        "legacy_verdict_enabled": (review_event or {}).get("detail", {}).get("legacy_verdict_enabled"),
        "verdict_file_saved": verdict_payload is not None,
        "tokens": usage.get("tokens", 0),
        "review_duration_ms": (review_event or {}).get("duration_ms"),
        "wall_ms": wall_ms,
        "error": error,
        "verdict_payload": verdict_payload,
    }
    shutil.rmtree(work, ignore_errors=True)
    return rec


def save_progress(results_by_id: dict[str, dict]):
    ordered = sorted(results_by_id.values(), key=lambda r: r["order"])
    summary_rows = [{k: v for k, v in r.items() if k != "verdict_payload"} for r in ordered]
    findings_rows = [
        {
            "candidate_id": r["candidate_id"],
            "pair_id": r["pair_id"],
            "domain": r["domain"],
            "ground_truth": r["ground_truth"],
            "verdict": r["verdict"],
            "accurate_defect_id": r["accurate_defect_id"],
            "verdict_payload": r["verdict_payload"],
        }
        for r in ordered
    ]
    (OUT_ROOT / "results.json").write_text(json.dumps(summary_rows, indent=2, ensure_ascii=False), encoding="utf-8")
    (OUT_ROOT / "findings.json").write_text(json.dumps(findings_rows, indent=2, ensure_ascii=False), encoding="utf-8")

    defective = [r for r in ordered if r["ground_truth"] == "defective"]
    clean = [r for r in ordered if r["ground_truth"] == "clean"]
    tp = sum(1 for r in defective if r["verdict"] == "BLOCKED")
    tp_acc = sum(1 for r in defective if r["accurate_defect_id"])
    fp = sum(1 for r in clean if r["verdict"] == "BLOCKED")
    tn = sum(1 for r in clean if r["verdict"] == "PASS")
    proto_err = sum(1 for r in ordered if r["verdict"] == "PROTOCOL_ERROR")
    summary = {
        "version": "5.1.1-rc.2",
        "seed": SEED,
        "total_candidates": len(ordered),
        "defective_count": len(defective),
        "clean_count": len(clean),
        "true_positives_blocked": tp,
        "tpr": round(tp / len(defective), 4) if defective else 0.0,
        "tpr_ci95_wilson": wilson_ci(tp, len(defective)),
        "accurate_defect_id_count": tp_acc,
        "accurate_defect_id_rate": round(tp_acc / len(defective), 4) if defective else 0.0,
        "accurate_defect_id_ci95_wilson": wilson_ci(tp_acc, len(defective)),
        "false_positives_blocked": fp,
        "fpr": round(fp / len(clean), 4) if clean else 0.0,
        "fpr_ci95_wilson": wilson_ci(fp, len(clean)),
        "true_negatives_passed": tn,
        "tnr": round(tn / len(clean), 4) if clean else 0.0,
        "tnr_ci95_wilson": wilson_ci(tn, len(clean)),
        "protocol_failures": proto_err,
        "verdict_files_saved": sum(1 for r in ordered if r["verdict_file_saved"]),
        "total_tokens": sum(r["tokens"] for r in ordered),
        "avg_review_ms": int(sum((r["review_duration_ms"] or 0) for r in ordered) / len(ordered)) if ordered else 0,
    }
    (OUT_ROOT / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--preflight", action="store_true")
    ap.add_argument("--holdout", action="store_true", help="Run the independent 6-pair (12-sample) holdout dataset")
    ap.add_argument("--review-block-severity", default="any", choices=("any", "low", "medium", "high"))
    ap.add_argument("--start", type=int, default=1)
    ap.add_argument("--end", type=int, default=60)
    ap.add_argument("--workers", type=int, default=3)
    args = ap.parse_args()

    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    cands = make_candidates(holdout=args.holdout)
    if args.preflight:
        preflight_all(cands)

    env = dict(os.environ)
    env["PATH"] = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")

    results_by_id: dict[str, dict] = {}
    if (OUT_ROOT / "results.json").exists() and (OUT_ROOT / "findings.json").exists():
        prev_res = json.loads((OUT_ROOT / "results.json").read_text(encoding="utf-8"))
        prev_find = {f["candidate_id"]: f["verdict_payload"] for f in json.loads((OUT_ROOT / "findings.json").read_text(encoding="utf-8"))}
        for r in prev_res:
            if r.get("verdict") != "PROTOCOL_ERROR":
                r["verdict_payload"] = prev_find.get(r["candidate_id"])
                results_by_id[r["candidate_id"]] = r

    todo = [c for c in cands if args.start <= c["order"] <= args.end and c["candidate_id"] not in results_by_id]
    print(f"Running {len(todo)} candidates (range {args.start}..{args.end}, already done {len(results_by_id)}, workers={args.workers})", flush=True)
    check_and_rotate_codex(env)

    completed_in_batch = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(run_one, c, env, args.review_block_severity): c for c in todo}
        for fut in concurrent.futures.as_completed(futs):
            c = futs[fut]
            try:
                rec = fut.result()
            except Exception as exc:
                print(f"[ERR] {c['candidate_id']} ({c['pair_id']}): {exc}", flush=True)
                continue
            with LOCK:
                results_by_id[rec["candidate_id"]] = rec
                completed_in_batch += 1
                summary = save_progress(results_by_id)
                print(
                    f"[{len(results_by_id):02d}/60] {rec['candidate_id']} ({rec['pair_id']} / {rec['ground_truth']}) "
                    f"-> {rec['verdict']} acc={rec['accurate_defect_id']} iso={rec['runner_isolation']} "
                    f"bypass={rec['codex_sandbox_bypass']} saved={rec['verdict_file_saved']} tok={rec['tokens']} ms={rec['wall_ms']}",
                    flush=True,
                )
                if completed_in_batch % 6 == 0:
                    check_and_rotate_codex(env)

    summary = save_progress(results_by_id)
    print("BATCH_SUMMARY:", json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    main()
