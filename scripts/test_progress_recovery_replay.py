"""Replay test_progress_recovery.py whole-script N times and record every exit code.

The progress-recovery test was intermittently red before plan 0087 (about 44%), so a single
green run proves little. Output directory is created exclusively: a rerun must keep the old one.
"""
from argparse import ArgumentParser
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--out", default=str(ROOT / ".keygen" / "flaky87" / "after"))
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=False)
    runs = []
    for index in range(args.runs):
        started = time.time()
        with (out / f"run-{index:02}.log").open("xb") as log:
            code = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(ROOT / "scripts" / "test_progress_recovery.py"), "-v"],
                cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, timeout=900,
            ).returncode
        runs.append(dict(index=index, code=code, seconds=round(time.time() - started, 1)))
        print(f"run-{index:02} code={code}", flush=True)
    summary = dict(runs=runs, all_passed=all(r["code"] == 0 for r in runs))
    with (out / "replay.json").open("x", encoding="utf-8") as handle:
        handle.write(json.dumps(summary, indent=2, ensure_ascii=False))
    print(f"all_passed={summary['all_passed']} runs={args.runs}", flush=True)
    return int(not summary["all_passed"])


if __name__ == "__main__":
    sys.exit(main())
