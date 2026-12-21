from __future__ import annotations

from pathlib import Path
from typing import Any, Callable
from datetime import datetime
from contextlib import nullcontext

from playwright.sync_api import sync_playwright

from ai_automate_contro.engine.actions import ActionExecutor
from ai_automate_contro.engine.fill_evidence import FillRun
from ai_automate_contro.plans.config import load_plan_config
from ai_automate_contro.plans.validator import validate_plan_file
from ai_automate_contro.support.logger import RunLogger
from ai_automate_contro.plans.results import PlanResult, write_report_markdown, write_result_json
from ai_automate_contro.engine.runtime import RuntimeState
from ai_automate_contro.engine.state import RunStateWriter
from ai_automate_contro.engine.desktop.run_protection import desktop_run_mutex_context
from ai_automate_contro.support.paths import is_absolute_path_text, path_from_text
from ai_automate_contro.support.utils import ensure_directory, make_timestamp, sanitize_name


def execute_plan(
    plan: dict[str, Any],
    project_root: str | Path,
    plan_path: str | Path | None = None,
    run_name: str | None = None,
    output_dir: str | Path | None = None,
    variable_overrides: dict[str, Any] | None = None,
    manual_confirmation_handler: Callable[[str], bool] | None = None,
    inspection_confirmation_handler: Callable[[str], bool] | None = None,
    run_context_handler: Callable[[Path, RunLogger], None] | None = None,
    interrupt_checker: Callable[[], bool] | None = None,
    run_event_handler: Callable[[dict[str, Any]], None] | None = None,
    log_echo: bool = True,
    browser_observation_handler: Callable[[RuntimeState], None] | None = None,
    desktop_observation_handler: Callable[[RuntimeState], None] | None = None,
) -> PlanResult:
    root_path = Path(project_root).resolve()
    resolved_plan_path = path_from_text(plan_path).resolve() if plan_path else None
    if resolved_plan_path is not None and resolved_plan_path.is_dir():
        resolved_plan_path = resolved_plan_path / "plan.json"
    if resolved_plan_path is not None and resolved_plan_path.name != "plan.json":
        raise ValueError(
            "只能直接执行名为 plan.json 的包入口计划。"
            "子计划 sub-plans/*-plan.json 请通过包入口 plan 内的 run_sub_plan 调用。"
        )
    if resolved_plan_path is not None:
        validation = validate_plan_file(resolved_plan_path, root_path)
        if not validation.ok:
            first_error = validation.errors[0].format() if validation.errors else str(resolved_plan_path)
            raise ValueError(f"plan 校验失败，拒绝运行：{first_error}")
    plan_dir = resolved_plan_path.parent if resolved_plan_path else root_path
    resolved_run_name = run_name or plan.get("name") or (resolved_plan_path.stem if resolved_plan_path else "plan-run")
    resolved_output_dir = (
        _resolve_run_output_dir(output_dir, plan_dir)
        if output_dir
        else ensure_directory(plan_dir / "output" / f"{make_timestamp()}-{sanitize_name(resolved_run_name)}")
    )
    package_output_dir = (plan_dir / "output").resolve()
    if not _is_relative_to(resolved_output_dir, package_output_dir):
        raise ValueError(f"运行输出目录必须位于当前 plan 包 output 目录内：{package_output_dir}")
    ensure_directory(resolved_output_dir)
    logger = RunLogger(resolved_output_dir, echo=log_echo, event_callback=run_event_handler)
    if run_context_handler is not None:
        run_context_handler(resolved_output_dir, logger)
    state_writer = RunStateWriter(
        resolved_output_dir,
        run_name=resolved_run_name,
        plan_path=str(resolved_plan_path) if resolved_plan_path else None,
    )
    plan_config = load_plan_config(root_path, plan_dir)
    variables = _build_builtin_variables(
        project_root=root_path,
        plan_dir=plan_dir,
        output_dir=resolved_output_dir,
        plan_config=plan_config,
        plan_variables=dict(plan.get("variables", {})),
        variable_overrides=variable_overrides or {},
    )
    automation_type = str(plan.get("automation_type") or "")
    if automation_type not in {"browser", "desktop"}:
        raise ValueError("plan.automation_type 必须是 browser 或 desktop。")

    started_at = datetime.now().isoformat(timespec="milliseconds")
    error_message: str | None = None
    status = "passed"

    result: PlanResult | None = None
    caught_error: BaseException | None = None

    playwright_context = nullcontext(None) if automation_type == "desktop" else sync_playwright()
    with playwright_context as playwright:
        state = RuntimeState(
            project_root=root_path,
            playwright=playwright,
            run_name=resolved_run_name,
            output_dir=resolved_output_dir,
            logger=logger,
            state_writer=state_writer,
            automation_type=automation_type,
            plan_path=resolved_plan_path,
            package_dir=plan_dir,
            variables=variables,
            manual_confirmation_handler=manual_confirmation_handler,
            interrupt_checker=interrupt_checker,
        )
        if automation_type == "browser":
            try:
                state.fill_run = FillRun.from_plan(plan, started_at)
            except Exception as error:
                logger.log("warning", "fill repair plan capture failed", error=str(error))
        state.state_writer.mark_started()
        state.logger.log("info", "plan started", run_name=resolved_run_name, plan_path=str(resolved_plan_path) if resolved_plan_path else None)
        executor = ActionExecutor(state)
        desktop_mutex_context = (
            desktop_run_mutex_context(
                project_root=root_path,
                plan_dir=plan_dir,
                output_dir=resolved_output_dir,
                run_name=resolved_run_name,
                plan_config=plan_config,
                logger=logger,
            )
            if automation_type == "desktop"
            else nullcontext(None)
        )
        try:
            with desktop_mutex_context:
                executor.run(plan.get("steps", []))
                if automation_type == "desktop" and desktop_observation_handler is not None:
                    desktop_observation_handler(state)
        except KeyboardInterrupt as error:
            status = "stopped"
            error_message = str(error) or "用户中断。"
            caught_error = None
        except BaseException as error:
            status = "failed"
            error_message = str(error)
            caught_error = error
        finally:
            try:
                if status == "passed" and state.sessions and _should_wait_for_inspection(plan_config):
                    if inspection_confirmation_handler is not None:
                        prompt = _inspection_prompt(plan_config)
                        state.logger.log("info", "waiting for post-run inspection confirmation", prompt=prompt)
                        state.state_writer.mark_waiting(prompt=prompt, wait_type="post_run_inspection")
                        try:
                            accepted = inspection_confirmation_handler(prompt)
                        except BaseException as error:
                            status = "failed"
                            error_message = str(error) or type(error).__name__
                            caught_error = error
                        else:
                            if not accepted:
                                status = "failed"
                                error_message = "运行后检查未确认通过。"
                                caught_error = RuntimeError(error_message)
                        finally:
                            state.state_writer.mark_resumed()
                    else:
                        state.logger.log(
                            "warning",
                            "post-run inspection wait requested but no confirmation handler is available",
                        )
                if status == "passed" and automation_type == "browser" and browser_observation_handler is not None:
                    browser_observation_handler(state)
            finally:
                state.close_all()
            state.logger.log("info", "plan finished", run_name=resolved_run_name)
            finished_at = datetime.now().isoformat(timespec="milliseconds")
            result = PlanResult(
                run_name=resolved_run_name,
                status=status,
                plan_path=str(resolved_plan_path) if resolved_plan_path else None,
                output_dir=str(resolved_output_dir),
                started_at=started_at,
                finished_at=finished_at,
                error=error_message,
                failure_screenshots=list(state.failure_screenshots),
                failure_htmls=list(state.failure_htmls),
                failure_page_states=list(state.failure_page_states),
                failure_variables=list(state.failure_variables),
                failure_desktop_screenshots=list(state.failure_desktop_screenshots),
                failure_desktop_states=list(state.failure_desktop_states),
                tags=list(plan.get("tags", [])),
                metadata={
                    "automation_type": automation_type,
                    "downloads": list(state.downloads),
                    "last_dialog_message": state.last_dialog_message,
                },
            )
            write_result_json(result, resolved_output_dir)
            write_report_markdown(result, resolved_output_dir)
            state.state_writer.mark_finished(status=status, error=error_message)

        if caught_error is not None:
            raise caught_error

    if result is None:
        raise RuntimeError("未创建 plan 运行结果。")
    return result


def _build_builtin_variables(
    project_root: Path,
    plan_dir: Path,
    output_dir: Path,
    plan_config: dict[str, Any],
    plan_variables: dict[str, Any],
    variable_overrides: dict[str, Any],
) -> dict[str, Any]:
    variables = {
        "project_root": str(project_root),
        "plan_dir": str(plan_dir),
        "plan_dir_file_url": _file_url(plan_dir),
        "resources_dir": str(plan_dir / "resources"),
        "resources_file_url": _file_url(plan_dir / "resources"),
        "output_dir": str(plan_dir / "output"),
        "output_dir_file_url": _file_url(plan_dir / "output"),
        "run_output_dir": str(output_dir),
        "run_output_dir_file_url": _file_url(output_dir),
        "config": plan_config,
    }
    variables.update(plan_variables)
    variables.update(variable_overrides)
    return variables


def _file_url(path: Path) -> str:
    return path.resolve().as_uri()


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _resolve_run_output_dir(output_dir: str | Path, plan_dir: Path) -> Path:
    path = path_from_text(output_dir)
    if is_absolute_path_text(output_dir):
        return path.resolve()
    if path.parts and path.parts[0] == "output":
        return (plan_dir / path).resolve()
    return path.resolve()


def _should_wait_for_inspection(plan_config: dict[str, Any]) -> bool:
    config = plan_config.get("post_run_inspection", {})
    if not isinstance(config, dict):
        return False
    return bool(config.get("enabled", False))


def _inspection_prompt(plan_config: dict[str, Any]) -> str:
    default_prompt = "plan 步骤已通过。请检查浏览器，然后确认关闭浏览器并结束："
    config = plan_config.get("post_run_inspection", {})
    if not isinstance(config, dict):
        return default_prompt
    prompt = config.get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        return prompt
    return default_prompt
