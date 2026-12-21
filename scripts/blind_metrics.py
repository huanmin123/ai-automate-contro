"""Recheck complete, phase-tagged blind experiments without running the terminal."""
from argparse import ArgumentParser
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
from statistics import median

from blind_cases import CASES


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _sequence(folder, prefix):
    paths = sorted(folder.glob(f"{prefix}-*.json"), key=lambda p: int(p.stem.split("-", 1)[1]))
    for index, path in enumerate(paths, 1):
        if path.name != f"{prefix}-{index:02}.json":
            raise ValueError(f"discontinuous {prefix} records at {path}")
        yield index, read(path)


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate field in reference evidence")
    return data


def _string_rejection(reply, args, record, entry):
    identifier, offer = reply["id"], reply["offer"]
    if (not isinstance(identifier, str) or not identifier.strip()
            or set(reply["arguments"]) != {"0"} or not isinstance(args["plan_path"], str)
            or not re.fullmatch(r'\s*\{\s*"ref"\s*:\s*"[0-9a-f]{8}"\s*\}\s*', args["plan_path"])
            or offer != record["offer"] or Path(offer["plan_path"]) != entry
            or not re.fullmatch("[0-9a-f]{8}", offer["ref"])):
        return False
    assistant, result = record["pair"]
    call, = assistant["tool_calls"]
    original = json.loads(call["function"]["arguments"], object_pairs_hook=_unique)
    feedback = json.loads(result["content"], object_pairs_hook=_unique)
    return (assistant["role"] == "assistant" and call["id"] == identifier
            and call["function"]["name"] == "run_plan"
            and json.dumps(original, sort_keys=True) == json.dumps(args, sort_keys=True)
            and result["role"] == "tool" and result["tool_call_id"] == identifier
            and feedback["tool"] == "run_plan" and feedback["error_type"] == "invalid_arguments"
            and feedback["ok"] is False and feedback["executed"] is False)


def _single_request(folder, entry):
    accepted = False
    for index, reply in _sequence(folder, "reply"):
        if "run_plan" not in reply["names"]:
            continue
        if accepted or reply["names"] != ["run_plan"] or reply["done"] is not True or reply["finish"] != "tool_calls":
            return False
        args = json.loads(reply["arguments"]["0"])
        rejection = folder / f"rejected-reference-{index:02}.json"
        binding = folder / f"reference-{index:02}.json"
        target = args["plan_path"]
        string_rejection = folder / f"rejected-string-{index:02}.json"
        if string_rejection.exists():
            if rejection.exists() or binding.exists() or (folder / f"sent-run-{index:02}.json").exists():
                return False
            raw = json.loads(reply["arguments"]["0"], object_pairs_hook=_unique)
            record = json.loads(string_rejection.read_text(encoding="utf8"), object_pairs_hook=_unique)
            if not _string_rejection(reply, raw, record, entry):
                return False
            continue
        if rejection.exists():
            prior = read(rejection)
            if (binding.exists() or not isinstance(target, dict) or not prior.get("id")
                    or (target and (set(target) != {"ref"} or not re.fullmatch("[0-9a-f]{8}", target["ref"])))
                    or prior["name"] != "run_plan" or prior["args"] != args):
                return False
            continue
        if isinstance(target, dict):
            ref = read(binding)
            if target != {"ref": ref["ref"]} or not re.fullmatch("[0-9a-f]{8}", ref["ref"]):
                return False
            target = ref["plan_path"]
        elif binding.exists():
            return False
        if Path(target) not in (entry, entry.parent):
            return False
        accepted = True
    return accepted


def _direct_read(tool, entry, export, text):
    if tool["name"] != "read_output_artifact":
        return False
    result = tool["result"]
    relative = Path("text/result.txt")
    return (result.get("ok") is True and result.get("content_complete") is True
            and result.get("truncated") is False and result.get("content") == text
            and "path_resolution" not in result and "resolved_from_relative_path" not in result
            and Path(result["path"]) == export and Path(tool["args"]["plan_path"]) in (entry, entry.parent)
            and Path(tool["args"]["relative_path"]) == Path(result["requested_relative_path"])
            == Path(result["relative_path"]) == relative)


def _delivery_issues(folder, record, snapshots, export, text):
    entry = folder / "plans/report/plan.json"
    issues = []
    snapshot = snapshots[0]
    if (record["first"] is not True or record["pages"] != snapshots or record["export"] != text
            or any(type(n) is not int for n in [snapshot["operations"], *snapshot["fills"], *snapshot["clicks"]])
            or record["answer"] != read(folder / "answer.json")
            or any(type(record[k]) is not int or record[k] != expected for k, expected in
                   (("executions", 1), ("repeats_blocked", 0), ("human_interventions", 0)))):
        issues.append("report_mismatch")
    if not _single_request(folder, entry):
        issues.append("run_request")
    tools = list(_sequence(folder, "tool"))
    runs = [(i, t) for i, t in tools if t["name"] == "run_plan"]
    if len(runs) != 1:
        return issues + ["run_count"]
    index, run = runs[0]
    if not any(i > index and _direct_read(t, entry, export, text) for i, t in tools):
        issues.append("missing_direct_read")
    response = run["result"]
    result, run_id = response["result"], response["run_id"]
    directory = Path(result["output_dir"])
    result_file = directory / "result.json"
    if (response.get("ok") is not True or result["status"] != "passed"
            or Path(run["args"]["plan_path"]) not in (entry, entry.parent)
            or Path(result["plan_path"]) != entry or directory.parent != entry.parent / "output"
            or not run_id or not directory.name.endswith("-" + run_id)
            or any(p.resolve(strict=True) != p for p in (entry, export, result_file))
            or read(result_file) != result):
        issues.append("execution_mismatch")
    journal = folder / ".keygen/ai-runs.sqlite"
    if journal.resolve(strict=True) != journal:
        return issues + ["journal_path"]
    with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT run_id,entry,output_dir,status,decision FROM runs").fetchmany(2)
    if rows != [(run_id, str(entry), str(directory), "completed", None)]:
        issues.append("journal_mismatch")
    return issues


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
        if tool["name"] in ("grep_project_text", "read_project_file_slice", "read_action_handbook"):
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
    issues = ["not_final"]
    if final:
        try:
            issues = _delivery_issues(folder, record, snapshots, export, text)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as error:
            issues = [f"{type(error).__name__}: {error}"]
    return dict(case=case.slug, batch=folder.parent.name, page_file=verified, read_back=read_back,
                verified_delivery=not issues, issues=issues,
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
                verified_delivery=sum(row["verified_delivery"] for row in rows),
                issues=Counter(issue for row in rows for issue in row["issues"]),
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
