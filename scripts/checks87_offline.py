"""Offline regression for plan 0087. Records every exit code under .keygen/checks87."""
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / ".keygen" / "checks87"
TESTS = [
    "test_tool_repair", "test_turn_recovery", "test_model_parameters",
    "test_context_budget", "test_pending_context", "test_plan_reference",
    "test_terminal_requests", "test_work_plan_gate", "test_work_plan_progress",
    "test_acceptance_guard", "test_acceptance_stream",
    "test_progress_recovery", "test_control_order", "test_blind_terminal",
    "test_blind_metrics", "test_probe_transport", "test_autonomous_terminal",
]


def main():
    OUT.mkdir(parents=True, exist_ok=False)
    results = {}
    for name in TESTS:
        started = time.time()
        with (OUT / f"{name}.log").open("xb") as log:
            code = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(ROOT / "scripts" / f"{name}.py"), "-v"],
                cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, timeout=900,
            ).returncode
        results[name] = dict(code=code, seconds=round(time.time() - started, 1))
        print(name, code, flush=True)
    started = time.time()
    with (OUT / "ai-terminal.log").open("xb") as log:
        code = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", "main.py", "self-check", "ai-terminal"],
            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, timeout=900,
        ).returncode
    results["ai-terminal"] = dict(code=code, seconds=round(time.time() - started, 1))
    print("ai-terminal", code, flush=True)
    with (OUT / "results.json").open("x", encoding="utf-8") as handle:
        handle.write(json.dumps(results, indent=2, ensure_ascii=False))
    failed = [k for k, v in results.items() if v["code"]]
    print("FAILED:" if failed else "ALL PASSED", failed or "", flush=True)
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
