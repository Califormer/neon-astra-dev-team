"""Offline Promptfoo provider. The prompt cannot select or modify the command."""
import json
from pathlib import Path
import subprocess
import sys


def call_api(prompt, options, context):
    runner = Path(__file__).resolve().parents[1] / "scripts/workflow_runner.py"
    result = subprocess.run([sys.executable, "-B", runner, "--self-test"],
                            capture_output=True, text=True, timeout=360)
    if result.returncode:
        return {"error": f"workflow_runner --self-test exited {result.returncode}"}
    report = json.loads(result.stdout)
    if not report["ok"] or report["total"] != 24 or len(report["results"]) != 24:
        return {"error": "incomplete runner self-test"}
    if not all(case["passed"] for case in report["results"]):
        return {"error": "runner case failed"}
    return {"output": "PASS 24/24"}


if __name__ == "__main__":
    response = call_api("", {}, {})
    print(json.dumps(response))
    sys.exit(int("error" in response))
