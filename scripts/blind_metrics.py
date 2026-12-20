"""Recheck complete, phase-tagged blind experiments without running the terminal."""
from argparse import ArgumentParser
from collections import Counter
import json
from pathlib import Path
from statistics import median

from blind_cases import CASES


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def measure(folder, case):
    report, failure = folder / "report.json", folder / "failure.json"
    if report.is_file() == failure.is_file():
        raise ValueError(f"expected one terminal record in {folder}")
    pages = folder / "observation.json"
    snapshots = read(pages) if pages.is_file() else []
    export = folder / "plans/report/output/text/result.txt"
    text = export.read_text(encoding="utf-8-sig") if export.is_file() else None
    verified = len(snapshots) == 1 and case.verify(snapshots[0], text)
    searches = 0
    read_back = False
    for path in folder.glob("tool-*.json"):
        tool = read(path)
        if tool["name"] in ("grep_project_text", "read_project_file_slice"):
            searches += 1
        if tool["name"] == "read_output_artifact":
            result = tool["result"]
            if (result.get("ok") is True and result.get("content_complete") is True
                    and result.get("truncated") is False and Path(result["path"]) == export
                    and isinstance(result.get("content"), str) and result["content"].strip() == case.expected):
                read_back = True
    final = False
    if report.is_file():
        record = read(report)
        if record["final"] is True:
            if not (verified and record["answer"] and case.verify(snapshots[0], text, record["answer"])):
                raise ValueError(f"report disagrees with evidence in {folder}")
            final = True
        reason = "" if final else "rejected report"
    else:
        reason = read(failure)["reason"].partition("(")[0]
    return dict(case=case.slug, batch=folder.parent.name, page_file=verified, read_back=read_back,
                final=final, searches=searches, reason=reason)


def summarize(root, phase):
    cases = {}
    models = set()
    for path in root.glob("*/manifest.json"):
        manifest = read(path)
        if manifest.get("phase") != phase:
            continue
        models.add(manifest["model"])
        for number in manifest["cases"]:
            if type(number) is not int or not 1 <= number <= len(CASES) or number in cases:
                raise ValueError(f"invalid or duplicate case {number} in {path}")
            cases[number] = path.parent
    missing = sorted(set(range(1, len(CASES) + 1)) - cases.keys())
    if missing or len(models) != 1 or not all(models):
        raise ValueError(f"phase {phase}: missing cases {missing}, models {models}")
    rows = [measure(cases[n] / case.slug, case) for n, case in enumerate(CASES, 1)]
    totals = {key: sum(row[key] for row in rows) for key in ("page_file", "read_back", "final", "searches")}
    return dict(phase=phase, model=models.pop(), total=len(rows), **totals,
                median_searches=median(row["searches"] for row in rows),
                read_without_final=[row["case"] for row in rows if row["read_back"] and not row["final"]],
                errors=Counter(row["reason"] for row in rows if not row["final"]), cases=rows)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("phase", type=int, nargs="+")
    root = Path(__file__).resolve().parents[1] / ".keygen/blind-terminal"
    results = [summarize(root, phase) for phase in parser.parse_args().phase]
    if len({result["model"] for result in results}) != 1:
        parser.error("cannot compare mixed models")
    print(json.dumps(results, ensure_ascii=False, indent=2))
