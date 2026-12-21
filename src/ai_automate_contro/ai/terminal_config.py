from __future__ import annotations

import asyncio
import os
import platform
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.request import getproxies

from langchain_openai import ChatOpenAI

from ai_automate_contro.ai.context_budget import ContextBudget
from ai_automate_contro.app.errors import UserFacingError
from ai_automate_contro.app.runtime_config import default_ai_config_dir_for_project
from ai_automate_contro.plans.config import load_plan_config


@dataclass
class AITerminalConfig:
    service_name: str
    service_config: dict[str, Any]


def load_ai_terminal_config(project_root: Path, *, service_name: str = "default") -> AITerminalConfig:
    ai_config_dir = default_ai_config_dir_for_project(project_root)
    config_path = ai_config_dir / "config.json"
    plan_config = load_plan_config(project_root, ai_config_dir)
    ai_services = plan_config.get("ai_services", {})
    if not isinstance(ai_services, dict):
        raise UserFacingError(
            "AI 服务配置格式不正确：config.ai_services 必须是 JSON object。",
            details=[f"配置文件：{config_path}"],
            fix="把 ai_services 改成对象，并在里面配置 default 服务。",
            verify=[_verify_command("self-check env")],
        )
    service_config = ai_services.get(service_name)
    if not isinstance(service_config, dict):
        raise UserFacingError(
            f"AI 终端服务未配置：{service_name}",
            details=[
                f"运行根目录：{Path(project_root).resolve()}",
                f"配置文件：{config_path}",
            ],
            fix=(
                "编辑上面的 config.json，添加 ai_services.default，例如：\n"
                "{\n"
                '  "ai_services": {\n'
                '    "default": {\n'
                '      "base_url": "https://your-openai-compatible-endpoint/v1",\n'
                '      "model": "your-model",\n'
                '      "api_key_env": "AIC_TEST_API_KEY"\n'
                "    }\n"
                "  }\n"
                "}"
            ),
            verify=[
                _verify_command("self-check env"),
                _verify_command("ai"),
            ],
        )
    if not service_config.get("model"):
        raise UserFacingError(
            f"AI 终端服务缺少 model：{service_name}",
            details=[f"配置文件：{config_path}"],
            fix=f"在 ai_services.{service_name}.model 填入模型名。",
            verify=[_verify_command("self-check env")],
        )
    resolve_ai_terminal_api_key(service_name, service_config)
    return AITerminalConfig(service_name=service_name, service_config=service_config)


def _close_async_client(client) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(client.aclose())
    else:
        loop.create_task(client.aclose())


def build_chat_model(
    service_config: dict[str, Any], *, service_name: str = "default", clients: ExitStack | None = None,
) -> ChatOpenAI:
    limits = ContextBudget.from_config(service_config)
    kwargs: dict[str, Any] = {
        "model": str(service_config["model"]),
        "api_key": resolve_ai_terminal_api_key(service_name, service_config),
        "timeout": float(service_config.get("timeout_seconds", 90)),
        "max_tokens": limits.max_output_tokens,
        "use_responses_api": False,
        "streaming": True,
    }
    if limits.reasoning_effort is not None:
        kwargs["reasoning_effort"] = limits.reasoning_effort
    if limits.reasoning_effort is None or "temperature" in service_config:
        kwargs["temperature"] = float(service_config.get("temperature", 0.2))
    kwargs["stream_usage"] = False
    if service_config.get("base_url"):
        kwargs["base_url"] = str(service_config["base_url"])
    if service_config.get("max_retries") is not None:
        kwargs["max_retries"] = int(service_config["max_retries"])
    if clients is not None and not os.environ.get("OPENAI_PROXY") and getproxies().keys() & {"http", "https", "all"}:
        # HTTPX otherwise reloads the same CA bundle for every proxy mount.
        # Preserve its trust_env and proxy routing, including NO_PROXY.
        import httpx
        from openai import DefaultAsyncHttpxClient, DefaultHttpxClient

        options = {
            "verify": httpx.create_ssl_context(),
            "base_url": kwargs.get("base_url") or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1",
            "timeout": kwargs["timeout"],
        }
        # Match LangChain's proxy-aware default: HTTPX owns the transports.
        kwargs["http_socket_options"] = ()
        kwargs["http_client"] = clients.enter_context(DefaultHttpxClient(**options))
        async_client = DefaultAsyncHttpxClient(**options)
        clients.callback(_close_async_client, async_client)
        kwargs["http_async_client"] = async_client
    return ChatOpenAI(**kwargs)


def resolve_ai_terminal_api_key(service_name: str, service_config: dict[str, Any]) -> str:
    if service_config.get("api_key"):
        return str(service_config["api_key"])
    api_key_env = service_config.get("api_key_env")
    if isinstance(api_key_env, str) and api_key_env:
        api_key = os.environ.get(api_key_env)
        if api_key:
            return api_key
    raise UserFacingError(
        f"AI 终端服务缺少 api_key 或有效的 api_key_env：{service_name}",
        fix=(
            f"在 ai_services.{service_name} 里配置 api_key，或配置 api_key_env 并在当前终端设置对应环境变量。\n"
            f"示例：{_api_key_env_example()}"
        ),
        verify=[_verify_command("self-check env")],
    )


def _verify_command(arguments: str) -> str:
    executable = ".\\aic.exe" if platform.system() == "Windows" else "./aic"
    return f"{executable} {arguments}"


def _api_key_env_example() -> str:
    if platform.system() == "Windows":
        return "$env:OPENAI_API_KEY='<your-api-key>'"
    return "export OPENAI_API_KEY='<your-api-key>'"
