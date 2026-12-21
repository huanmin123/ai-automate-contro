"""Bind direct fill repairs to the failed run and the initial diagnostic copy."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import stat

from ai_automate_contro.debug.models import DebugWorkspace
from ai_automate_contro.debug.workspace_io import read_debug_manifest
from ai_automate_contro.debug.workspace_lifecycle import _ignore_plan_runtime_files


def is_fill_failure(analysis: dict) -> bool:
    context = analysis.get("plan_context") or {}
    step = context.get("failed_step") or {}
    failed = analysis.get("failed_step") or {}
    # plan_context is reloaded from disk. Never let a newer wait step supersede a fill failure.
    return ((step.get("action"), step.get("type")) == ("element", "fill")
            or (failed.get("action") == "element" and step.get("action") == "wait")
            or str(analysis.get("error")).startswith("Locator.fill:"))


def _check_path(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(f"填写修复路径含链接：{path}")
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"填写修复目录无效：{path}")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"填写修复文件不是独立普通文件：{path}")


def _file_digest(path: Path) -> str:
    _check_path(path)
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _tree_digest(root: Path) -> str:
    _check_path(root, directory=True)
    children = sorted(root.iterdir(), key=lambda path: path.name)
    ignored = _ignore_plan_runtime_files(str(root), [child.name for child in children])
    entries = []
    for child in children:
        if child.name in ignored:
            if child.name == "output":
                # A later diagnostic run may write here. Never follow a redirected output/.
                _check_path(child, directory=True)
            continue
        if child.is_dir():
            entries.append((child.name, "dir", _tree_digest(child)))
        else:
            entries.append((child.name, "file", _file_digest(child)))
    return hashlib.sha256(json.dumps(entries).encode()).hexdigest()


def _artifact(run: Path, paths: list[str], directory: str) -> Path:
    if not isinstance(paths, list) or len(paths) != 1:
        raise ValueError(f"填写修复需要唯一的 {directory} 现场。")
    path = Path(paths[0])
    if path.parent != run / directory:
        raise ValueError(f"填写现场不属于本次运行：{path}")
    _check_path(path.parent, directory=True)
    return path


def _snapshot(root: Path, manifest: dict, analysis: dict) -> tuple[dict, bytes]:
    plan = Path(analysis["plan_path"])
    package = plan.parent
    output = package / "output"
    run = Path(analysis["output_dir"])
    if root.parent != output / "debug" or run.parent != output or run == root.parent:
        raise ValueError("填写修复工作区或失败运行不属于原计划。")
    for directory in (package, output, root.parent, root, run):
        _check_path(directory, directory=True)
    paths = {
        "plan_path": package / "plan.json",
        "package_dir": package,
        "root": root,
        "source_copy_dir": root / "source-copy",
        "injected_plan_dir": root / "injected-plan",
        "notes_path": root / "notes.md",
        "report_path": root / "report.md",
        "patch_path": root / "patch.diff",
        "manifest_path": root / "manifest.json",
    }
    _check_path(paths["manifest_path"])
    disk_manifest = read_debug_manifest(root)
    for key, path in paths.items():
        if Path(manifest[key]) != path or Path(disk_manifest[key]) != path:
            raise ValueError(f"填写修复工作区路径不匹配：{key}")
        if key in {"notes_path", "patch_path", "report_path", "plan_path"}:
            _check_path(path)
    page = _artifact(run, analysis["failure_page_states"], "failure-page-state")
    html = _artifact(run, analysis["failure_htmls"], "failure-html")
    _check_path(page)
    page_bytes = page.read_bytes()
    original = _tree_digest(package)
    source = _tree_digest(paths["source_copy_dir"])
    if original != source:
        raise ValueError("原计划包与 source-copy 快照不一致。")
    return {
        "workspace": str(root),
        "output_dir": str(run),
        "result_sha256": _file_digest(run / "result.json"),
        "page_state": str(page),
        "page_state_sha256": hashlib.sha256(page_bytes).hexdigest(),
        "html": str(html),
        "html_sha256": _file_digest(html),
        "original_sha256": original,
        "source_sha256": source,
        "injected_sha256": _tree_digest(paths["injected_plan_dir"]),
    }, page_bytes


def write_fill_binding(workspace: DebugWorkspace, analysis: dict) -> None:
    try:
        binding, _ = _snapshot(workspace.root, workspace.to_dict(), analysis)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # Keep diagnostics usable while permanently marking this preparation ineligible.
        binding = {"output_dir": analysis.get("output_dir"), "error": f"{type(exc).__name__}: {exc}"}
    with (workspace.root / "fill-binding.json").open("x", encoding="utf-8") as stream:
        json.dump(binding, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def require_fill_binding(root: Path, manifest: dict, analysis: dict) -> dict:
    try:
        path = root / "fill-binding.json"
        _check_path(path)
        binding = json.loads(path.read_bytes())
        if isinstance(binding, dict) and "error" in binding:
            raise ValueError(f"准备填写修复时缺少有效证据：{binding['error']}")
        current, page_bytes = _snapshot(root, manifest, analysis)
        if current != binding:
            raise ValueError("填写修复的运行、失败现场或工作区与准备时不一致。")
        page = json.loads(page_bytes)
        if not isinstance(page, dict) or page.get("html") != current["html"]:
            raise ValueError("填写页面状态与失败 HTML 不匹配。")
        return page
    except (OSError, KeyError, TypeError) as exc:
        raise ValueError(f"填写修复证据无效：{exc}") from exc
