"""Session-scoped failure evidence and offline repair of a debug copy."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path

from ai_automate_contro.agent import _run_plan
from ai_automate_contro.debug.fill_binding import _check_path, _file_digest, _tree_digest


_ARTIFACTS = {
    "failure_screenshots": "failure-screenshots",
    "failure_htmls": "failure-html",
    "failure_page_states": "failure-page-state",
    "failure_desktop_states": "failure-desktop-state",
    "failure_desktop_screenshots": "failure-desktop-screenshots",
}


def _snapshot(folder: Path) -> dict:
    # Unlike package copies, the run has no ignored file or directory names.
    _check_path(folder, directory=True)
    return {p.name: _snapshot(p) if p.is_dir() else _file_digest(p) for p in folder.iterdir()}


def _read(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"现场格式错误：{path}")
    return value


def _check_reports(entry: Path, run: Path, error: str) -> None:
    expected = dict(status="failed", plan_path=str(entry), output_dir=str(run), error=error)
    result = _read(run / "result.json")
    for report in (result, _read(run / "state.json")):
        if any(report.get(k) != v for k, v in expected.items()):
            raise ValueError("失败记录与运行回执不一致。")
    for field, folder in _ARTIFACTS.items():
        refs = result.get(field, [])
        if not isinstance(refs, list):
            raise ValueError(f"现场引用格式错误：{field}")
        for ref in refs:
            path = Path(ref)
            if path.parent != run / folder or not path.is_file():
                raise ValueError(f"现场引用不属于本次运行：{ref}")
            if field == "failure_page_states":
                state = _read(path)
                for key, source in (("html", "failure_htmls"), ("screenshot", "failure_screenshots")):
                    if state.get(key) and state[key] not in result.get(source, []):
                        raise ValueError(f"现场附件与运行记录不一致：{state[key]}")
            elif field == "failure_desktop_states":
                state = _read(path)
                artifacts = state.get("artifacts", {})
                if not isinstance(artifacts, dict) or artifacts.get("state_path", ref) != ref:
                    raise ValueError(f"桌面现场路径不一致：{ref}")
                for shot in (state.get("screenshot"), artifacts.get("screenshot_path")):
                    if shot and shot not in result.get("failure_desktop_screenshots", []):
                        raise ValueError(f"桌面截图与运行记录不一致：{shot}")


@dataclass(frozen=True)
class Failure:
    entry: Path
    run: Path
    package: str
    evidence: dict

    def verify(self):
        _check_path(self.entry.parent, directory=True)
        _check_path(self.run.parent, directory=True)
        if self.entry.resolve() != self.entry or _tree_digest(self.entry.parent) != self.package:
            raise ValueError("原计划已改变。")
        if _snapshot(self.run) != self.evidence:
            raise ValueError("失败现场已改变。")


def run_and_bind(failures: dict, root: Path, entry: Path, args: dict) -> dict:
    request_id = args["request_id"]
    try:
        original = _file_digest(entry)
    except (ValueError, OSError) as exc:
        original = None
        problem = str(exc)
    receipt = _run_plan(entry, root, request_id, args["variables"])
    if receipt["status"] == "failed":
        key = (args["plan_id"], request_id)
        try:
            if original is None:
                raise ValueError(problem)
            run = entry.parent / "output" / f"agent-{request_id}"
            if receipt["output_dir"] != str(run) or run.resolve() != run:
                raise ValueError("运行目录不一致。")
            _check_path(run.parent, directory=True)
            if _file_digest(entry) != original:
                raise ValueError("运行期间原计划已改变。")
            bound = Failure(entry, run, _tree_digest(entry.parent), _snapshot(run))
            _check_reports(entry, run, receipt["error"])
            bound.verify()
            failures[key] = bound
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            # Preserve the v1 execution receipt even if later diagnosis is unavailable.
            failures[key] = f"{type(exc).__name__}: {exc}"
    return receipt


def inspect_failure(failures: dict, root: Path, args: dict) -> dict:
    from ai_automate_contro.app.cli import _analyze_latest_run_failure_for_cplan

    reply = dict(request_id=args["request_id"], status="rejected")
    bound = failures.get((args["plan_id"], args["run_request_id"]))
    if not isinstance(bound, Failure):
        return dict(reply, error=bound or "本次服务没有对应的失败运行。")
    try:
        bound.verify()
        analysis = _analyze_latest_run_failure_for_cplan(
            bound.entry, output_dir=bound.run, log_lines=40, event_lines=80,
        )
        diagnosis = analysis["diagnosis"]
        reply.update(output_dir=str(bound.run), failed_step=analysis["failed_step"],
                     diagnosis=diagnosis, next_action=diagnosis["next_action"])
        if "user_hint" not in args:
            return dict(reply, status="passed", error=analysis["error"])
        hint = args["user_hint"].strip()
        if not hint:
            raise ValueError("user_hint 必须指明原目标。")
        if diagnosis["kind"] != "locator":
            raise ValueError(diagnosis["reason"])
        _repair(root, bound, analysis, hint, reply)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        reply.update(error=f"{type(exc).__name__}: {exc}")
    return reply


def _repair(root: Path, bound: Failure, analysis: dict, hint: str, reply: dict) -> None:
    from ai_automate_contro.ai import debug_tools, debug_workspace_tools

    def analyze(path, *, output_dir=None, **kwargs):
        # Proposal normally asks for the latest run. Pin both phases to the same evidence.
        if Path(path) != bound.entry or (output_dir is not None and Path(output_dir) != bound.run):
            raise ValueError("调试副本来源不符。")
        bound.verify()
        return analysis

    debug = bound.run.parent / "debug"
    if debug.exists() or debug.is_symlink():
        _check_path(debug, directory=True)
    prepared = debug_tools.prepare_failure_debug_workspace_tool(
        root, bound.entry, analyze_latest_run_failure=analyze, output_dir=bound.run,
    )
    workspace = Path(prepared["workspace"]["root"])
    reply.update(workspace=str(workspace), replayed=False, validated=False)
    if not prepared["ok"]:
        raise ValueError(str(prepared["validation"]))
    result = debug_tools.propose_debug_fix_tool(
        root, workspace=workspace, analyze_latest_run_failure=analyze,
        patch_debug_workspace_json=debug_workspace_tools.patch_debug_workspace_json_tool,
        validate_debug_plan=debug_workspace_tools.validate_debug_plan_tool,
        generate_debug_patch_result=debug_workspace_tools.generate_debug_patch_tool,
        run_debug_plan=None, user_hint=hint, apply=True, run_after_apply=False,
    )
    bound.verify()
    if not result["applied"]:
        reply.update(duplicate=result.get("duplicate", False))
        raise ValueError(result["reason"])
    patch = workspace / "patch.diff"
    reply.update(patch_path=str(patch))
    if not result["ok"] or not result["validation"]["ok"]:
        raise ValueError(str(result["validation"]))
    if not patch.stat().st_size:
        raise ValueError("候选补丁为空。")
    reply.update(status="passed", validated=True, original_modified=False,
                 next_action="复核 patch.diff 并在授权范围内验证调试副本。")
