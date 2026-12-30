from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..i18n import message
from ..inspection import InspectionError, ScanPolicy, read_toml
from ..schemas import PROJECT_CONFIG_SCHEMA_VERSION
from .models import (
    BuildSpec,
    CommandSpec,
    ProjectError,
    ProjectSpec,
    ServiceSpec,
    TaskSpec,
    relative_path,
    validate_name,
)

CONFIG_NAME = "dev-tools.toml"


def _table(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProjectError(message("{label} must be a table", label=label))
    return value


def _strings(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise ProjectError(message("{label} must be an array of nonempty strings", label=label))
    return tuple(value)


def _env(value: Any, label: str) -> dict[str, str]:
    result = _table(value, label)
    if any(not isinstance(item, str) or "\x00" in item for item in result.values()):
        raise ProjectError(message("{label} values must be strings", label=label))
    if any(not key or "=" in key or "\x00" in key for key in result):
        raise ProjectError(message("invalid environment variable in {label}", label=label))
    return result


def _options(item: dict[str, Any]) -> dict[str, Any]:
    result = {}
    for key in ("java", "python", "compose"):
        if key in item:
            result[key] = _table(item[key], key)
    java = result.get("java", {})
    _keys(java, {"maven", "spring"}, "java")
    maven = _table(java.get("maven", {}), "java.maven")
    if maven.get("repository", "user") not in {"user", "project"}:
        raise ProjectError(message("java.maven.repository must be user or project"))
    if set(maven) - {"repository"}:
        raise ProjectError(message("unknown java.maven option"))
    spring = _table(java.get("spring", {}), "java.spring")
    _keys(
        spring, {"devtools", "unresolved", "classpath_modules", "classpath_entries"}, "java.spring"
    )
    for path in _strings(spring.get("classpath_modules", []), "classpath modules"):
        relative_path(path)
    for entry in _strings(spring.get("classpath_entries", []), "classpath entries"):
        if entry in {".", ".."} or "/" in entry or "\\" in entry:
            raise ProjectError(message("classpath entries must name immediate directories"))
    for key in ("devtools", "unresolved"):
        if key in spring and not isinstance(spring[key], str):
            raise ProjectError(message("java.spring.{key} must be a string", key=key))
    _keys(result.get("python", {}), {"root"}, "python")
    relative_path(str(result.get("python", {}).get("root", ".")))
    compose = result.get("compose", {})
    _keys(compose, {"files", "profiles", "build", "pull"}, "compose")
    for path in _strings(compose.get("files", ["compose.yaml"]), "compose files"):
        relative_path(path)
    _strings(compose.get("profiles", []), "compose profiles")
    if any(type(compose[key]) is not bool for key in ("build", "pull") if key in compose):
        raise ProjectError(message("Compose build and pull must be boolean"))
    return result


def _keys(item: dict[str, Any], allowed: set[str], label: str) -> None:
    unknown = set(item) - allowed
    if unknown:
        raise ProjectError(
            message(
                "{label}: unknown fields: {value}", label=label, value=", ".join(sorted(unknown))
            )
        )


def command_spec(raw: dict[str, Any], label: str) -> CommandSpec:
    value = raw.get("command", [])
    shell = raw.get("shell", "")
    if isinstance(value, list):
        if shell:
            raise ProjectError(message("{label}: argv commands must not set shell", label=label))
        return CommandSpec(argv=_strings(value, f"{label}.command"))
    if isinstance(value, str) and value.strip() and shell in {"bash", "pwsh"}:
        return CommandSpec(script=value, shell=shell)
    raise ProjectError(
        message("{label}: use an argv array or a script with explicit shell=bash|pwsh", label=label)
    )


def _overlay(raw: dict[str, Any], platform: str) -> dict[str, Any]:
    result = {key: value for key, value in raw.items() if key != "platforms"}
    platforms = _table(raw.get("platforms", {}), "platforms")
    if set(platforms) - {"windows", "wsl"}:
        raise ProjectError(message("platform overrides support windows and wsl"))
    for key, value in _table(platforms.get(platform, {}), f"platforms.{platform}").items():
        if key == "env":
            result[key] = {**_table(result.get(key, {}), "env"), **_table(value, "env")}
        else:
            result[key] = value
    return result


def parse_project(raw: dict[str, Any], platform: str) -> ProjectSpec:
    if platform not in {"windows", "wsl"}:
        raise ProjectError(message("platform must be windows or wsl"))
    _keys(
        raw,
        {
            "schema",
            "name",
            "toolchain",
            "rebuild_on_branch",
            "sync_exclude",
            "tasks",
            "services",
            "builds",
            "sync_include",
            "dependency_mode",
            "discovery",
            "scan",
        },
        "project",
    )
    if type(raw.get("schema")) is not int or raw.get("schema") != PROJECT_CONFIG_SCHEMA_VERSION:
        raise ProjectError(message("dev-tools.toml requires schema = 1"))
    name = validate_name(str(raw.get("name", "")))
    try:
        ScanPolicy.parse(raw.get("scan", {}))
    except InspectionError as exc:
        raise ProjectError(*exc.args) from exc
    toolchain = raw.get("toolchain", "mise")
    if toolchain not in {"mise", "system"}:
        raise ProjectError(message("toolchain must be mise or system"))
    tasks: dict[str, TaskSpec] = {}
    for key, definition in _table(raw.get("tasks", {}), "tasks").items():
        validate_name(key)
        item = _overlay(_table(definition, f"tasks.{key}"), platform)
        _keys(
            item,
            {
                "command",
                "shell",
                "workdir",
                "depends_on",
                "manager",
                "tools",
                "env",
                "java",
                "python",
                "compose",
                "role",
            },
            f"tasks.{key}",
        )
        role = item.get("role", "prepare")
        if role not in {"prepare", "build"}:
            raise ProjectError(message("task {key}: role must be prepare or build", key=key))
        tasks[key] = TaskSpec(
            key,
            command_spec(item, f"tasks.{key}"),
            relative_path(str(item.get("workdir", "."))),
            _strings(item.get("depends_on", []), "task dependencies"),
            str(item.get("manager", "")),
            _strings(item.get("tools", []), "task tools"),
            _env(item.get("env", {}), "task env"),
            _options(item),
            role,
        )
        if not tasks[key].command.argv and not tasks[key].command.script:
            raise ProjectError(message("task {key} needs a command", key=key))
    services: dict[str, ServiceSpec] = {}
    for key, definition in _table(raw.get("services", {}), "services").items():
        validate_name(key)
        item = _overlay(_table(definition, f"services.{key}"), platform)
        _keys(
            item,
            {
                "command",
                "shell",
                "workdir",
                "driver",
                "prepare",
                "depends_on",
                "tools",
                "env",
                "health",
                "restart",
                "required",
                "java",
                "python",
                "compose",
            },
            f"services.{key}",
        )
        driver = item.get("driver", "process")
        restart = item.get("restart", "on-failure")
        required = item.get("required", True)
        if type(required) is not bool:
            raise ProjectError(message("service {key}: required must be boolean", key=key))
        if driver not in {"process", "compose"} or restart not in {"never", "on-failure", "always"}:
            raise ProjectError(message("service {key}: invalid driver or restart policy", key=key))
        command = command_spec(item, f"services.{key}")
        if driver == "process" and not command.argv and not command.script:
            raise ProjectError(message("service {key} needs a command", key=key))
        health = _table(item.get("health", {}), "health")
        if set(health) - {"tcp", "http", "timeout", "json", "details", "ready_file"}:
            raise ProjectError(message("service {key}: unknown health check", key=key))
        if "ready_file" in health and (
            driver != "process" or type(health["ready_file"]) is not bool
        ):
            raise ProjectError(
                message("service {key}: ready_file requires a process and a boolean", key=key)
            )
        port = health.get("tcp")
        if port is not None and (type(port) is not int or not 1 <= port <= 65535):
            raise ProjectError(message("service {key}: invalid TCP health port", key=key))
        timeout = health.get("timeout", 15)
        if (
            not isinstance(timeout, int | float)
            or isinstance(timeout, bool)
            or not 0 < timeout <= 300
        ):
            raise ProjectError(message("service {key}: invalid health timeout", key=key))
        if "http" in health and (
            not isinstance(health["http"], str)
            or not health["http"].startswith(("http://", "https://"))
        ):
            raise ProjectError(
                message("service {key}: HTTP health check must be an HTTP(S) URL", key=key)
            )
        if "json" in health:
            expected = health["json"]
            if not health.get("http") or not isinstance(expected, dict) or not expected:
                raise ProjectError(
                    message(
                        "service {key}: health.json requires HTTP and a nonempty table", key=key
                    )
                )
        if "details" in health:
            paths = health["details"]
            if (
                not health.get("http")
                or not isinstance(paths, list)
                or len(paths) > 16
                or any(
                    not isinstance(path, str)
                    or not path.startswith("/")
                    or not 1 < len(path) <= 128
                    or len(path.split("/")) > 9
                    or any(
                        char
                        not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-/~.@+"
                        for char in path
                    )
                    for path in paths
                )
            ):
                raise ProjectError(
                    message(
                        "service {key}: health.details requires HTTP and up to 16 JSON pointers",
                        key=key,
                    )
                )
        if "json" in health:
            try:
                json.dumps(expected, allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise ProjectError(
                    message("service {key}: health.json must contain JSON values", key=key)
                ) from exc
        services[key] = ServiceSpec(
            key,
            command,
            relative_path(str(item.get("workdir", "."))),
            driver,
            _strings(item.get("prepare", []), "service prepare tasks"),
            _strings(item.get("depends_on", []), "service dependencies"),
            _strings(item.get("tools", []), "service tools"),
            _env(item.get("env", {}), "service env"),
            health,
            restart,
            _options(item),
            required,
        )
        for task in services[key].prepare:
            if task not in tasks:
                raise ProjectError(
                    message(
                        "service {key} requires unknown preparation task {task}", key=key, task=task
                    )
                )
        compose = services[key].options.get("compose", {})
        if driver == "compose":
            for filename in _strings(
                _table(compose, "compose").get("files", ["compose.yaml"]), "compose files"
            ):
                relative_path(filename)
    builds = []
    for service, value in _table(raw.get("builds", {}), "builds").items():
        if service not in services:
            raise ProjectError(
                message("build policy references unknown service: {service}", service=service)
            )
        item = _table(value, f"builds.{service}")
        _keys(
            item,
            {
                "watch",
                "source_task",
                "resource_task",
                "structural_task",
                "extensions",
                "resources",
                "structural",
                "restart_on_change",
                "restart_artifact",
            },
            f"builds.{service}",
        )
        watched = tuple(
            relative_path(path) for path in _strings(item.get("watch", []), "watch roots")
        )
        if not watched:
            raise ProjectError(message("builds.{service}.watch must not be empty", service=service))
        names = [
            str(item.get(key, "")) for key in ("source_task", "resource_task", "structural_task")
        ]
        for task in names:
            if task not in tasks:
                raise ProjectError(
                    message(
                        "builds.{service} references unknown task: {task}",
                        service=service,
                        task=task,
                    )
                )
        artifact = item.get("restart_artifact", "")
        restart = item.get("restart_on_change", "restart_artifact" in item)
        if type(restart) is not bool:
            raise ProjectError(
                message("builds.{service}.restart_on_change must be boolean", service=service)
            )
        if "restart_artifact" in item:
            target = services[service]
            if (
                not isinstance(artifact, str)
                or not artifact.strip()
                or ":" in artifact
                or "\0" in artifact
                or artifact.endswith(("/", "\\"))
                or not restart
                or target.driver != "process"
                or target.restart != "never"
                or target.command.argv.count("{artifact}") != 1
            ):
                raise ProjectError(
                    message(
                        "invalid restart_artifact for {service}: use a relative file, process, restart=never and one {{artifact}} argument",
                        service=service,
                    )
                )
            artifact = relative_path(
                artifact.replace("{exe}", ".exe" if platform == "windows" else "")
            )
            if artifact in {".", "{build_dir}"} or (
                "{build_dir}" in artifact
                and (not artifact.startswith("{build_dir}/") or artifact.count("{build_dir}") != 1)
            ):
                raise ProjectError(message("invalid restart artifact: {path}", path=artifact))
        builds.append(
            BuildSpec(
                service,
                watched,
                *names,
                _strings(
                    item.get(
                        "extensions", list(BuildSpec.__dataclass_fields__["extensions"].default)
                    ),
                    "extensions",
                ),
                _strings(
                    item.get(
                        "resources", list(BuildSpec.__dataclass_fields__["resources"].default)
                    ),
                    "resources",
                ),
                _strings(
                    item.get(
                        "structural", list(BuildSpec.__dataclass_fields__["structural"].default)
                    ),
                    "structural patterns",
                ),
                restart_on_change=restart,
                restart_artifact=artifact,
            )
        )
    for target in services.values():
        if "{artifact}" in target.command.argv and not any(
            b.service == target.name and b.restart_artifact for b in builds
        ):
            raise ProjectError(
                message("service {name} requires restart_artifact", name=target.name)
            )
    branch = raw.get("rebuild_on_branch", True)
    if not isinstance(branch, bool):
        raise ProjectError(message("rebuild_on_branch must be boolean"))
    dependency_mode = raw.get("dependency_mode", "auto")
    discovery = raw.get("discovery", "manual")
    if not isinstance(dependency_mode, str) or dependency_mode not in {"auto", "locked"}:
        raise ProjectError(message("dependency_mode must be auto or locked"))
    if not isinstance(discovery, str) or discovery not in {"auto", "manual"}:
        raise ProjectError(message("discovery must be auto or manual"))
    spec = ProjectSpec(
        name,
        tasks,
        services,
        tuple(builds),
        toolchain,
        branch,
        _strings(raw.get("sync_exclude", []), "sync exclusions"),
        raw,
        _strings(raw.get("sync_include", []), "sync inclusions"),
        dependency_mode,
        discovery,
    )
    spec.service_order()
    spec.task_order()
    return spec


def load_project(source: Path, platform: str) -> ProjectSpec:
    path = source / CONFIG_NAME
    if path.is_symlink() or path.is_junction():
        raise ProjectError(message("unsafe metadata path: {path}", path=CONFIG_NAME))
    return parse_project(read_toml(path), platform)


def render_toml(raw: dict[str, Any]) -> str:
    """Serialize the declaration subset without an extra runtime dependency."""
    lines: list[str] = []

    def scalar(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, str):
            return json.dumps(value, ensure_ascii=False)
        if isinstance(value, int | float):
            return str(value)
        if isinstance(value, list | tuple):
            return "[" + ", ".join(scalar(item) for item in value) + "]"
        raise ProjectError(
            message("cannot serialize configuration value: {value}", value=repr(value))
        )

    def table(value: dict[str, Any], path: tuple[str, ...]) -> None:
        if path:
            lines.extend(["", "[" + ".".join(json.dumps(part) for part in path) + "]"])
        for key, item in value.items():
            if not isinstance(item, dict):
                lines.append(f"{json.dumps(key)} = {scalar(item)}")
        for key, item in value.items():
            if isinstance(item, dict):
                table(item, (*path, key))

    table(raw, ())
    return "\n".join(lines) + "\n"
