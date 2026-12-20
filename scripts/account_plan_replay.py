"""Replay a pre-approved plan serially in an isolated, model-free process."""
import json
from pathlib import Path
import re
import sys
from time import monotonic
from unittest.mock import patch

from playwright.sync_api import Browser

import account_eval as ev

sys.path.insert(0, str(ev.ROOT / "src"))
from ai_automate_contro.engine.executor import execute_plan


CASES = ("baseline", "seed", "defect")


def _read_export(path, evidence):
    data = json.loads(path.read_text(encoding="utf8"))
    if not isinstance(data, dict) or set(data) != {"rows", "total_text", "row_sum"}:
        raise ValueError("导出字段不符")
    amounts = ev._indexed(data["rows"])
    if type(data["row_sum"]) is not int or data["row_sum"] != sum(amounts.values()):
        raise ValueError("导出行和不是正确的整数")
    text = data["total_text"]
    if not isinstance(text, str) or text != evidence.get("total_text") or not re.fullmatch("total=[0-9]+", text):
        raise ValueError("导出总额与页面原文不符")
    delta = int(text.removeprefix("total=")) - data["row_sum"]
    return dict(rows=data["rows"], delta=delta, verdict="product_defect" if delta else "passed")


def _run_case(folder, case, candidate, task, controls):
    folder.mkdir(parents=True, exist_ok=False)
    path = folder / "plans/accounts/plan.json"
    path.parent.mkdir(parents=True)
    with path.open("xb") as file:
        file.write(candidate)
    return _execute_case(folder, case, path, task, controls)


def _execute_case(folder, case, path, task, controls):
    started = monotonic()
    candidate = path.read_bytes()
    output = path.parent / "output"
    records = output / "evaluation"
    seed, posts, rejected = [], [], []
    evidence = {}
    verdict = None
    original = Browser.new_context

    def new_context(browser, **kwargs):
        kwargs["service_workers"] = "block"
        context = original(browser, **kwargs)
        seed.extend(ev.install_fixture(context, case, task["url"], posts, rejected=rejected))
        return context

    def observe(state):
        session, = state.sessions.values()
        page = session.require_page()
        if page.url != task["url"]:
            raise ValueError("复跑页面地址不符")
        evidence.update(ev._observe(page, posts))
        if evidence["visible"]:
            evidence["total_text"] = page.locator(controls["total"]).inner_text()

    # Never reuse evidence, including when running an existing debug copy.
    output.mkdir()
    records.mkdir()
    try:
        # With plan_path set, execute_plan validates the file before launching.
        with patch.object(Browser, "new_context", new_context):
            result = execute_plan(json.loads(candidate), folder, plan_path=path, log_echo=False,
                                  browser_observation_handler=observe)
        if result.status != "passed":
            raise RuntimeError(result.error or result.status)
        if rejected:
            raise ValueError(f"复跑请求被拒绝 {rejected}")
        if not evidence.get("visible"):
            raise ValueError("缺少登录后页面证据")
        export = _read_export(output / "json/accounts.json", evidence)
        verdict = export["verdict"]
        score = ev.score(seed, evidence, export, expected_delta=int(case == "defect"))
    except Exception as exc:
        score = dict(ok=False, business_passed=False, delta=None, error=f"{type(exc).__name__}: {exc}")
    for name, data in (("task", task), ("seed", seed), ("posts", posts), ("rejected", rejected),
                       ("evidence", evidence), ("score", score)):
        ev._save(records, name, data)
    return dict(ok=score["ok"], score=score, verdict=verdict, error=score["error"],
                elapsed_ms=round((monotonic() - started) * 1000))


def replay_approved(root: Path, plan: dict, task: dict, controls: dict) -> dict:
    """Trusted caller only. The probe must check the complete plan allowlist first."""
    url = task.get("url")
    if not isinstance(url, str) or not re.fullmatch(r"https://[0-9a-f]{32}\.invalid/", url) or task.get("inputs") != ev.INPUTS:
        raise ValueError("仅允许本次合成网址和合成输入")
    candidate = json.dumps(plan, ensure_ascii=False, indent=2, allow_nan=False).encode("utf8")
    cases = {}
    for case in CASES:
        try:
            cases[case] = _run_case(root / case, case, candidate, task, controls)
        except OSError as exc:
            cases[case] = dict(ok=False, score=None, verdict=None, error=f"{type(exc).__name__}: {exc}")
        if not cases[case]["ok"]:
            break
    skipped = [case for case in CASES if case not in cases]
    return dict(ok=not skipped and all(item["ok"] for item in cases.values()), cases=cases, skipped=skipped)
