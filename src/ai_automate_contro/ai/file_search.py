from __future__ import annotations

import json
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Any

from ai_automate_contro.app.errors import UserFacingError
from ai_automate_contro.support.paths import path_from_text


MAX_GREP_MATCHES = 100
MAX_GREP_CONTEXT_LINES = 5
MAX_GREP_LINE_CHARS = 1_000
MAX_FILE_SLICE_LINES = 200
MAX_FILE_SLICE_BYTES = 64_000


def ripgrep_install_hint() -> str:
    system = platform.system()
    if system == "Darwin":
        return "brew install ripgrep"
    if system == "Linux":
        return "使用系统包管理器安装 ripgrep，例如 sudo apt install ripgrep 或 sudo dnf install ripgrep"
    return "winget install --id BurntSushi.ripgrep.MSVC -e"


RIPGREP_INSTALL_MESSAGE = (
    "AI 终端文本搜索必须安装 ripgrep (rg)。"
    "本项目不使用系统内置搜索兜底。"
    f"安装建议：{ripgrep_install_hint()}。"
    "安装后执行 rg --version 验证。"
    "如果希望助手帮你全局安装，请先明确确认。"
)


def grep_project_text_tool(
    project_root: str | Path,
    *,
    pattern: str,
    root_path: str | Path = ".",
    literal: bool = True,
    include_output: bool = False,
    file_glob: str = "",
    context_lines: int = 0,
    max_matches: int = 50,
) -> dict[str, Any]:
    if not pattern:
        raise ValueError("grep_project_text 需要非空 pattern。")
    assert_ripgrep_available()
    project_root_path = Path(project_root).resolve()
    search_root = resolve_project_path(project_root_path, root_path)
    resolved_context_lines = clamp_int(context_lines, minimum=0, maximum=MAX_GREP_CONTEXT_LINES)
    resolved_max_matches = clamp_int(max_matches, minimum=1, maximum=MAX_GREP_MATCHES)
    if not search_root.exists():
        return _missing_search_root_result(
            project_root_path,
            search_root,
            pattern=pattern,
            literal=literal,
            include_output=include_output,
            file_glob=file_glob,
            context_lines=resolved_context_lines,
            requested_max_matches=max_matches,
        )

    args = [
        "rg",
        "--json",
        "--color",
        "never",
        "--max-filesize",
        "1M",
        "--max-count",
        # Inspect one extra hit, and keep matches inside the last context window
        # classified as matches even when rg reaches its per-file limit.
        str(resolved_max_matches + max(1, resolved_context_lines)),
    ]
    if literal:
        args.append("-F")
    if resolved_context_lines:
        args.extend(["--context", str(resolved_context_lines)])
    for glob in default_excluded_globs(include_output=include_output):
        args.extend(["--glob", glob])
    if file_glob:
        args.extend(["--glob", file_glob])
    args.extend(["--", pattern, str(search_root)])

    try:
        completed = subprocess.run(
            args,
            cwd=str(project_root_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except FileNotFoundError as error:
        raise RuntimeError(RIPGREP_INSTALL_MESSAGE) from error
    if completed.returncode not in {0, 1}:
        raise RuntimeError(completed.stderr.strip() or "rg 执行失败。")

    matches: list[dict[str, Any]] = []
    match_count = 0
    truncated = False
    last_match = None
    for raw_line in completed.stdout.split("\n"):
        if not raw_line:
            continue
        event = json.loads(raw_line)
        event_type = event.get("type")
        if event_type not in {"match", "context"}:
            continue
        data = event.get("data", {})
        if last_match is not None:
            if event_type == "match":
                truncated = True
            if (data["path"] != last_match["path"]
                    or data["line_number"] > last_match["line_number"] + resolved_context_lines):
                if truncated:
                    break
                continue
            if event_type == "match":
                continue
        path_text = str(data.get("path", {}).get("text", ""))
        path = path_from_text(path_text).resolve()
        line_text = str(data.get("lines", {}).get("text", "")).rstrip("\r\n")
        entry = {
            "type": event_type,
            "path": str(path),
            "relative_path": relative_to_project(project_root_path, path),
            "line": data.get("line_number"),
            "text": truncate_line(line_text),
        }
        if event_type == "match":
            match_count += 1
            if match_count == resolved_max_matches:
                last_match = data
            entry["submatches"] = data.get("submatches", [])
        matches.append(entry)

    return {
        "ok": True,
        "tool": "rg",
        "root": str(search_root),
        "pattern": pattern,
        "literal": literal,
        "include_output": include_output,
        "file_glob": file_glob,
        "context_lines": resolved_context_lines,
        "requested_max_matches": max_matches,
        "max_matches": MAX_GREP_MATCHES,
        "match_count": match_count,
        "truncated": truncated,
        "matches": matches,
    }


def _missing_search_root_result(
    project_root: Path,
    search_root: Path,
    *,
    pattern: str,
    literal: bool,
    include_output: bool,
    file_glob: str,
    context_lines: int,
    requested_max_matches: int,
) -> dict[str, Any]:
    relative_root = relative_to_project(project_root, search_root)
    suggestions = _suggest_existing_project_paths(project_root, search_root)
    return {
        "ok": False,
        "tool": "rg",
        "root": str(search_root),
        "relative_root": relative_root,
        "pattern": pattern,
        "literal": literal,
        "include_output": include_output,
        "file_glob": file_glob,
        "context_lines": context_lines,
        "requested_max_matches": requested_max_matches,
        "max_matches": MAX_GREP_MATCHES,
        "match_count": 0,
        "truncated": False,
        "matches": [],
        "error": f"搜索路径不存在：{relative_root}",
        "hint": (
            "先搜索上级目录或 handbook/README.md 确认真实路径；"
            "handbook/actions 是分类目录，不要猜 handbook/actions/<action>；"
            "按执行线查 handbook/actions/browser、handbook/actions/desktop 或 handbook/actions/common。"
        ),
        "suggested_paths": suggestions,
    }


def _suggest_existing_project_paths(project_root: Path, missing_path: Path, *, limit: int = 8) -> list[str]:
    suggestions: list[Path] = []
    target_name = missing_path.stem or missing_path.name
    handbook_actions = project_root / "handbook" / "actions"
    if target_name and handbook_actions.exists():
        suggestions.extend(sorted(handbook_actions.rglob(f"{target_name}.md")))
        if not suggestions:
            suggestions.extend(
                sorted(
                    path
                    for path in handbook_actions.rglob("*.md")
                    if target_name.lower() in path.stem.lower()
                )
            )

    parent = _nearest_existing_parent(project_root, missing_path)
    if parent is not None and parent.exists():
        try:
            siblings = sorted(parent.iterdir(), key=lambda path: path.name)
        except OSError:
            siblings = []
        suggestions.extend(path for path in siblings if path.is_file() or path.is_dir())

    unique: list[str] = []
    seen: set[str] = set()
    for path in suggestions:
        if not is_relative_to(path.resolve(), project_root):
            continue
        relative_path = relative_to_project(project_root, path)
        if relative_path in seen:
            continue
        seen.add(relative_path)
        unique.append(relative_path)
        if len(unique) >= limit:
            break
    return unique


def _nearest_existing_parent(project_root: Path, path: Path) -> Path | None:
    current = path
    while is_relative_to(current, project_root):
        if current.exists():
            return current
        if current == project_root:
            return current
        parent = current.parent
        if parent == current:
            return None
        current = parent
    return None


def assert_ripgrep_available() -> None:
    if shutil.which("rg") is None:
        raise UserFacingError(
            "缺少 ripgrep：AI 终端文本搜索需要 rg。",
            fix=(
                "本项目不使用系统内置搜索兜底。\n"
                f"安装建议：{ripgrep_install_hint()}\n"
                "安装后重新打开终端，再执行：rg --version"
            ),
            verify=["rg --version"],
        )


def read_action_handbook_tool(
    project_root: str | Path, *, automation_type: str, actions: list[str],
) -> dict[str, Any]:
    """Look up short, line-addressable previews without accepting model-supplied paths."""
    from ai_automate_contro.plans.validation_rules import ACTIONS_BY_AUTOMATION_TYPE, COMMON_ACTIONS

    root = Path(project_root).resolve()
    base = root / "handbook" / "actions"
    eligible = ACTIONS_BY_AUTOMATION_TYPE[automation_type]
    matches: dict[str, list[Path]] = {name: [] for name in actions}
    for group in ("common", automation_type):
        directory = base / group
        if directory.resolve() != directory:
            raise ValueError(f"动作手册目录不能通过链接重定向：{directory}")
        for path in directory.rglob("*.md"):
            name = path.stem
            if name not in matches or name not in eligible or (name in COMMON_ACTIONS) != (group == "common"):
                continue
            if path.resolve() != path:
                raise ValueError(f"动作手册不能通过链接重定向：{path}")
            if path.is_file():
                matches[name].append(path)

    pages = []
    for name, paths in matches.items():
        if not paths:
            message = "此执行线没有该动作" if name not in eligible else "未找到动作手册"
            pages.append(dict(action=name, ok=False, error=message))
        elif len(paths) > 1:
            pages.append(dict(action=name, ok=False, error="动作手册路径不唯一",
                              candidates=sorted(p.relative_to(root).as_posix() for p in paths)))
        else:
            page = read_project_file_slice_tool(root, path=paths[0], line_count=61, max_bytes=4096)
            rows = page["lines"]
            # A byte-limited row must be reread from its start, including a partial 61st row.
            resume = 61 if len(rows) > 60 else (len(rows) if page["truncated"] else None)
            pages.append(dict(action=name, ok=True, path=paths[0].relative_to(root).as_posix(),
                              lines=[row["text"] for row in rows[:60]],
                              truncated=resume is not None, next_line=resume))
    return dict(ok=all(page["ok"] for page in pages), automation_type=automation_type, pages=pages)


def read_project_file_slice_tool(
    project_root: str | Path,
    *,
    path: str | Path,
    start_line: int = 1,
    line_count: int = 80,
    max_bytes: int = MAX_FILE_SLICE_BYTES,
) -> dict[str, Any]:
    project_root_path = Path(project_root).resolve()
    file_path = resolve_project_path(project_root_path, path)
    if not file_path.exists() or not file_path.is_file():
        raise FileNotFoundError(f"文件不存在：{file_path}")

    resolved_start_line = max(1, int(start_line))
    resolved_line_count = clamp_int(line_count, minimum=1, maximum=MAX_FILE_SLICE_LINES)
    resolved_max_bytes = clamp_int(max_bytes, minimum=1, maximum=MAX_FILE_SLICE_BYTES)
    end_line = resolved_start_line + resolved_line_count - 1

    lines: list[dict[str, Any]] = []
    used_bytes = 0
    truncated = False
    with file_path.open("r", encoding="utf-8", errors="replace") as file:
        for line_number, raw_line in enumerate(file, start=1):
            if line_number < resolved_start_line:
                continue
            if line_number > end_line:
                break
            text = raw_line.rstrip("\r\n")
            encoded = text.encode("utf-8")
            if used_bytes + len(encoded) > resolved_max_bytes:
                remaining = max(0, resolved_max_bytes - used_bytes)
                text = encoded[:remaining].decode("utf-8", errors="ignore")
                truncated = True
            lines.append({"line": line_number, "text": text})
            used_bytes += len(text.encode("utf-8"))
            if truncated:
                break

    return {
        "ok": True,
        "path": str(file_path),
        "relative_path": relative_to_project(project_root_path, file_path),
        "start_line": resolved_start_line,
        "requested_line_count": line_count,
        "line_count": len(lines),
        "max_lines": MAX_FILE_SLICE_LINES,
        "requested_max_bytes": max_bytes,
        "max_bytes": MAX_FILE_SLICE_BYTES,
        "truncated": truncated,
        "lines": lines,
    }


def resolve_project_path(project_root: Path, raw_path: str | Path) -> Path:
    candidate = path_from_text(raw_path)
    if not candidate.is_absolute():
        candidate = project_root / candidate
    resolved = candidate.resolve()
    if not is_relative_to(resolved, project_root):
        raise ValueError("路径必须位于项目根目录内。")
    if is_forbidden_read_path(resolved.relative_to(project_root)):
        raise ValueError("拒绝读取或搜索浏览器 profiles/browser 状态、缓存、checkpoint、git、pyc 或 egg-info 路径。")
    return resolved


def default_excluded_globs(*, include_output: bool) -> list[str]:
    globs = [
        "!**/.git/**",
        "!**/.keygen/**",
        "!**/profiles/browser/**",
        "!**/__pycache__/**",
        "!**/.pytest_cache/**",
        "!**/.mypy_cache/**",
        "!**/.ruff_cache/**",
        "!**/*.pyc",
        "!**/*.pyo",
        "!**/*.egg-info/**",
    ]
    if not include_output:
        globs.append("!**/output/**")
    return globs


def is_forbidden_read_path(path: Path) -> bool:
    forbidden_parts = {
        ".git",
        ".keygen",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
    if any(part in forbidden_parts for part in path.parts):
        return True
    if _contains_browser_profile_parts(path.parts):
        return True
    return path.name.endswith(".pyc") or path.name.endswith(".pyo") or ".egg-info" in path.parts


def _contains_browser_profile_parts(parts: tuple[str, ...]) -> bool:
    return any(
        part == "profiles" and index + 1 < len(parts) and parts[index + 1] == "browser"
        for index, part in enumerate(parts)
    )


def relative_to_project(project_root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(project_root).as_posix()
    except ValueError:
        return str(path)


def truncate_line(text: str) -> str:
    if len(text) <= MAX_GREP_LINE_CHARS:
        return text
    return text[:MAX_GREP_LINE_CHARS] + "..."


def clamp_int(value: int, *, minimum: int, maximum: int) -> int:
    return max(minimum, min(int(value), maximum))


def is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False
