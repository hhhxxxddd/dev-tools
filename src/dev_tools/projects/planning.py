from __future__ import annotations

import hashlib
import json
import shutil
import tomllib
from dataclasses import asdict, dataclass, field
from typing import Any

from ..i18n import message
from ..inspection import Inspection, current_inspection, read_bytes
from ..scanner import scan_project
from ..schemas import CLI_SCHEMA_VERSION
from .config import CONFIG_NAME, load_project
from .detection import _find
from .drivers import maven_wrapper, spring_artifact
from .maintenance import LOCKFILES, clean_venv_task, resolution_task
from .models import ProjectBinding, ProjectError, ProjectSpec, TaskSpec, within
from .toolchain import root_runtime_versions

LOCKFILE_NAMES = frozenset(name for files in LOCKFILES.values() for name in files)


def runtime_tools(item) -> set[str]:
    tools = set(item.tools)
    executable = item.command.argv[0] if item.command.argv else ""
    manager = getattr(item, "manager", "") or executable
    if manager in {"npm", "npx", "node", "pnpm", "yarn", "bun"}:
        tools.add("node")
        if manager in {"pnpm", "yarn", "bun", "npm"}:
            tools.add(manager)
    elif manager in {"uv", "pip", "python", "python3", "{python}", "{venv_python}"}:
        tools.add("python")
        if manager == "uv":
            tools.add("uv")
    elif manager in {"mvn", "maven", "{maven}", "java"}:
        tools.update({"java", "maven"})
    elif manager in {"cargo", "rustc"}:
        tools.add("rust")
    return tools


def _tool_versions(content: bytes) -> dict | None:
    try:
        document = tomllib.loads(content.decode("utf-8-sig"))
    except ValueError:
        return None
    tools = document.get("tools")
    if (
        document.keys() == {"tools"}
        and isinstance(tools, dict)
        and all(isinstance(v, str) for v in tools.values())
    ):
        return tools
    return None


def preparation_revisions(
    spec: ProjectSpec, binding: ProjectBinding, tasks: tuple[str, ...], *, scope_tools: bool = True
) -> tuple[dict[str, str], dict[str, str]]:
    """Hash each native preparation scope, without unrelated service configuration."""
    if current_inspection(binding.source) is None:
        with Inspection(binding.source, project=spec.raw, platform=binding.environment).activate():
            return preparation_revisions(spec, binding, tasks, scope_tools=scope_tools)
    declarations, installations = {}, {}
    source = binding.source.resolve()
    for name in tasks:
        task = spec.tasks[name]
        command = task.command.argv[:1]
        manager = task.manager or (command[0] if command else "")
        if manager in {"npm", "pnpm", "yarn", "bun", "node", "npx"}:
            names = {"package.json", "pnpm-workspace.yaml", ".npmrc", ".yarnrc.yml"}
        elif manager == "cargo":
            names = {"Cargo.toml", "rust-toolchain", "rust-toolchain.toml"}
        elif manager in {"uv", "pip", "python", "python3", "{python}", "{venv_python}"}:
            names = {"pyproject.toml", "requirements.txt", "uv.toml", ".python-version"}
        else:
            names = {
                "pom.xml",
                "maven-wrapper.properties",
                ".mvn/wrapper/maven-wrapper.properties",
                "mvnw",
                "mvnw.cmd",
                "package.json",
                "pnpm-workspace.yaml",
                ".npmrc",
                ".yarnrc.yml",
                "pyproject.toml",
                "requirements.txt",
                "Cargo.toml",
                "rust-toolchain",
                "rust-toolchain.toml",
                "uv.toml",
                ".python-version",
            }
        directory = within(binding.source, task.workdir)
        paths = set(_find(directory, names))
        current = directory
        while True:
            paths.update(current / item for item in names if (current / item).is_file())
            if current == source:
                break
            current = current.parent
        paths.update(source / item for item in ("mise.toml", ".mise.toml"))
        base = hashlib.sha256(json.dumps(task.as_dict(), sort_keys=True).encode())
        for path in sorted(paths):
            if path.is_file():
                relative = path.relative_to(source).as_posix()
                within(source, relative)
                data = read_bytes(path)
                if (
                    scope_tools
                    and spec.toolchain == "mise"
                    and relative in {"mise.toml", ".mise.toml"}
                ):
                    versions = _tool_versions(data)
                    used = runtime_tools(task)
                    if versions is not None and used:
                        data = json.dumps(
                            {tool: versions.get(tool) for tool in used}, sort_keys=True
                        ).encode()
                base.update(relative.encode())
                base.update(data)
        for dependency in task.depends_on:
            base.update(declarations[dependency].encode())
        declarations[name] = base.hexdigest()
        installed = base.copy()
        lockfiles = LOCKFILES.get(manager, ())
        if manager not in LOCKFILES and manager not in {
            "pip",
            "python",
            "python3",
            "{python}",
            "{venv_python}",
            "maven",
            "mvn",
            "{maven}",
        }:
            lockfiles = LOCKFILE_NAMES
        for path in sorted(_find(directory, set(lockfiles)) if lockfiles else []):
            if path.is_file():
                relative = path.relative_to(source).as_posix()
                within(source, relative)
                installed.update(relative.encode())
                installed.update(read_bytes(path))
        for dependency in task.depends_on:
            installed.update(installations[dependency].encode())
        installations[name] = installed.hexdigest()
    return declarations, installations


def fingerprint(
    binding: ProjectBinding,
    *,
    spec: ProjectSpec | None = None,
    root=None,
    include_locks: bool = True,
    metadata: dict | None = None,
) -> str:
    source = (root or binding.source).resolve()
    if current_inspection(source) is None:
        project = spec.raw if spec is not None else None
        with Inspection(source, project=project, platform=binding.environment).activate():
            return fingerprint(
                binding, spec=spec, root=root, include_locks=include_locks, metadata=metadata
            )
    digest = hashlib.sha256()
    names = {
        CONFIG_NAME,
        "mise.toml",
        ".mise.toml",
        ".nvmrc",
        ".node-version",
        ".python-version",
        ".tool-versions",
        ".npmrc",
        ".yarnrc.yml",
        "pom.xml",
        "maven-wrapper.properties",
        "mvnw",
        "mvnw.cmd",
        "package.json",
        "pnpm-workspace.yaml",
        "pyproject.toml",
        "uv.toml",
        "uv.lock",
        "requirements.txt",
        "compose.yaml",
        "compose.yml",
        "docker-compose.yaml",
        "docker-compose.yml",
        "Cargo.toml",
        "rust-toolchain",
        "rust-toolchain.toml",
        *[name for files in LOCKFILES.values() for name in files],
    }
    if not include_locks:
        names.difference_update(LOCKFILE_NAMES)
    paths = set(_find(source, names))
    inspection = current_inspection(source)
    if (source / CONFIG_NAME).is_file():
        spec = spec or load_project(source, binding.environment)
        workdirs = dict.fromkeys(
            item.workdir for item in (*spec.tasks.values(), *spec.services.values())
        )
        for relative in workdirs:
            directory = within(source, relative)
            # Inspection already enumerated all metadata names in declared scopes.
            # Generated or invalid declarations may include additional directories.
            if directory not in inspection.scopes or inspection.diagnostics:
                paths.update(directory / name for name in names if (directory / name).is_file())
    for path in sorted(paths):
        if path.is_file():
            within(source, path.relative_to(source).as_posix())
            relative = path.relative_to(source).as_posix()
            data = read_bytes(path)
            digest.update(relative.encode())
            digest.update(data)
            if metadata is not None:
                if relative in {"mise.toml", ".mise.toml"} and _tool_versions(data) is not None:
                    metadata[relative] = "tools"
                else:
                    metadata[relative] = hashlib.sha256(data).hexdigest()
    return digest.hexdigest()


@dataclass(frozen=True)
class PreparationPlan:
    binding: ProjectBinding
    spec: ProjectSpec
    tasks: tuple[str, ...]
    required_tools: tuple[str, ...]
    runtime_versions: tuple[str, ...]
    requirements: Any
    artifacts: tuple[dict[str, str], ...]
    unresolved: tuple[str, ...]
    revision: str
    resolution_tasks: tuple[TaskSpec, ...] = ()
    discovery_baseline: dict | None = None
    configuration_update: bool = False
    pending_tasks: tuple[str, ...] = ()
    runtime_install: bool = False
    scope: dict = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    stale_builds: tuple[str, ...] = ()
    metadata: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": CLI_SCHEMA_VERSION,
            "action": "prepare",
            "name": self.binding.name,
            "environment": self.binding.environment,
            "binding": self.binding.as_dict(),
            "revision": self.revision,
            "required_tools": list(self.required_tools),
            "runtime_versions": list(self.runtime_versions),
            "platform_requirements": asdict(self.requirements),
            "tasks": [
                {
                    "name": name,
                    "cwd": str(within(self.binding.workspace, self.spec.tasks[name].workdir)),
                    **clean_venv_task(self.spec.tasks[name], self.binding.workspace).as_dict(),
                }
                for name in self.pending_tasks
            ],
            "artifacts": list(self.artifacts),
            "dependency_mode": self.spec.dependency_mode,
            "resolution_tasks": [
                task.as_dict() | {"name": task.name} for task in self.resolution_tasks
            ],
            "configuration_update": self.configuration_update,
            "stale_builds": list(self.stale_builds),
            "unresolved": list(self.unresolved),
            "ready": not self.unresolved,
            "scope": self.scope,
            "warnings": list(self.warnings),
        }


def preparation_plan(
    spec: ProjectSpec,
    binding: ProjectBinding,
    backend,
    *,
    state: dict | None = None,
    discovery_baseline: dict | None = None,
    configuration_update: bool = False,
    force: bool = False,
) -> PreparationPlan:
    if current_inspection(binding.source) is None:
        with Inspection(binding.source, project=spec.raw, platform=binding.environment).activate():
            return preparation_plan(
                spec,
                binding,
                backend,
                state=state,
                discovery_baseline=discovery_baseline,
                configuration_update=configuration_update,
                force=force,
            )
    scan = scan_project(binding.source)
    unresolved = [
        message("{location}: {detail}", location=item.source, detail=item.message)
        for item in scan.diagnostics
    ]
    unresolved.extend(
        message(
            "conflicting {tool} versions: {declarations}",
            tool=item.tool,
            declarations="; ".join(
                f"{version} ({', '.join(sources)})"
                for version, sources in sorted(item.versions.items())
            ),
        )
        for item in scan.conflicts
    )
    requirements = backend.requirements(spec)
    unresolved.extend(requirements.unresolved)
    selected = tuple(
        dict.fromkeys(
            [name for name, task in spec.tasks.items() if task.role == "prepare"]
            + [name for service in spec.services.values() for name in service.prepare]
        )
    )
    tasks = spec.task_order(selected)
    tools: set[str] = set()
    artifacts = []
    for item in [*spec.tasks.values(), *spec.services.values()]:
        tools.update(item.tools)
        standard = {
            "npm": "node",
            "npx": "node",
            "mvn": "maven",
            "{maven}": "java",
            "{python}": "python",
            "{venv_python}": "python",
            "node": "node",
            "java": "java",
            "cargo": "rust",
            "rustc": "rust",
            "uv": "uv",
            "python": "python",
            "python3": "python",
            "pnpm": "pnpm",
            "yarn": "yarn",
            "bun": "bun",
        }
        if item.command.argv and item.command.argv[0] in standard:
            tools.add(standard[item.command.argv[0]])
        if item.command.argv and item.command.argv[0] in {"uv", "pnpm", "yarn", "bun"}:
            tools.add("python" if item.command.argv[0] == "uv" else "node")
        if item.command.shell and (
            item.command.shell not in backend.native_shells
            or shutil.which(item.command.shell) is None
        ):
            unresolved.append(
                message(
                    "{name}: shell {shell} is unavailable on {environment}; use a platform override",
                    name=item.name,
                    shell=item.command.shell,
                    environment=binding.environment,
                )
            )
        if "{maven}" in item.command.argv and not maven_wrapper(
            binding.source, item.workdir, backend.wrapper_filename
        ):
            tools.add("maven")
        if item.command.argv and item.command.argv[0] in {"mvn", "{maven}"}:
            tools.add("java")
        within(binding.source, item.workdir)
        if not within(binding.source, item.workdir).is_dir():
            unresolved.append(
                message(
                    "{name}: workdir does not exist in source: {workdir}",
                    name=item.name,
                    workdir=item.workdir,
                )
            )
    resolution_tasks = []
    previous_declarations = (state or {}).get("dependency_revisions", {})
    previous_installations = (state or {}).get("task_revisions", {})
    # Compare like for like until a successful preparation saves scoped fingerprints.
    legacy = bool(previous_installations) and "prepared_metadata" not in state
    declarations, installations = preparation_revisions(
        spec, binding, tasks, scope_tools=not legacy
    )
    for name in tasks:
        task = spec.tasks[name]
        clean_venv_task(task, binding.workspace)
        files = LOCKFILES.get(task.manager, ())
        directory = within(binding.source, task.workdir)
        for filename in files:
            if (directory / filename).is_symlink():
                unresolved.append(
                    message("refusing symbolic-link update: {path}", path=directory / filename)
                )
        missing_lock = files and not any((directory / filename).is_file() for filename in files)
        resolver = resolution_task(task) if spec.dependency_mode == "auto" else None
        if resolver and (previous_declarations.get(name) != declarations[name] or missing_lock):
            resolution_tasks.append(resolver)
        if missing_lock and not resolver:
            unresolved.append(
                message(
                    "{name}: {manager} requires a lockfile in {workdir}",
                    name=name,
                    manager=task.manager,
                    workdir=task.workdir,
                )
            )
    for service in spec.services.values():
        try:
            artifact = spring_artifact(binding, backend, service)
            if artifact:
                artifacts.append(
                    {"service": service.name, "coordinate": artifact[0], "path": str(artifact[1])}
                )
        except ProjectError as exc:
            unresolved.append(exc.args[0])
        if service.driver == "compose":
            for filename in service.options.get("compose", {}).get("files", ["compose.yaml"]):
                if not within(within(binding.source, service.workdir), filename).is_file():
                    unresolved.append(
                        message(
                            "{name}: missing Compose file: {filename}",
                            name=service.name,
                            filename=filename,
                        )
                    )
    ports = [
        service.health["tcp"] for service in spec.services.values() if service.health.get("tcp")
    ]
    if len(ports) != len(set(ports)):
        unresolved.append(message("services declare duplicate TCP ports; configure separate ports"))
    runtime_versions = ()
    if spec.toolchain == "mise":
        try:
            runtime_versions = root_runtime_versions(binding.source)
        except (ProjectError, ValueError) as exc:
            unresolved.append(exc.args[0])
        if not scan.existing_config:
            unresolved.append(message("root mise configuration is missing; run dev-tools init"))
        unresolved.extend(
            message("{tool}: {reason}", tool=item.tool, reason=item.reason)
            for item in scan.unresolved
            if item.tool in tools
        )
        for name in sorted(tools - set(scan.root_tools)):
            unresolved.append(message("root mise config has no declaration for: {name}", name=name))
        if shutil.which("mise") is None:
            unresolved.append(message("mise is unavailable; run the dev-tools installer"))
    else:
        commands = {
            "java": "java",
            "node": "node",
            "python": backend.python_command,
            "maven": "mvn",
        }
        for name in sorted(tools):
            executable = (
                backend.cargo_path() if name == "rust" else shutil.which(commands.get(name, name))
            )
            if executable is None:
                unresolved.append(
                    message("system tool {name} is unavailable; declare it with mise", name=name)
                )
    metadata = {}
    return PreparationPlan(
        binding,
        spec,
        tasks,
        tuple(sorted(tools)),
        runtime_versions,
        requirements,
        tuple(artifacts),
        tuple(dict.fromkeys(unresolved)),
        fingerprint(binding, spec=spec, metadata=metadata),
        tuple(resolution_tasks),
        discovery_baseline,
        configuration_update,
        tasks
        if force
        else tuple(
            name for name in tasks if previous_installations.get(name) != installations[name]
        ),
        bool(runtime_versions)
        and (force or list(runtime_versions) != (state or {}).get("runtime_versions")),
        scan.scope,
        tuple(scan.warnings),
        metadata=metadata,
    )
