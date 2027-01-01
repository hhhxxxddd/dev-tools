"""Conservative service impact for automatic preparation, using declared ownership."""

from __future__ import annotations

from pathlib import PurePosixPath

from .config import CONFIG_NAME, parse_project
from .lifecycle import dependents
from .maintenance import LOCKFILES
from .planning import PreparationPlan, runtime_tools
from .toolchain import root_runtime_versions

PACKAGE_FILES = {
    "package.json",
    "pnpm-workspace.yaml",
    ".npmrc",
    ".yarnrc.yml",
    "pyproject.toml",
    "uv.toml",
    "requirements.txt",
    ".python-version",
    "Cargo.toml",
    "pom.xml",
    "mvnw",
    "mvnw.cmd",
    "maven-wrapper.properties",
    *(name for group in LOCKFILES.values() for name in group),
}


def watch_only_change(previous: dict, declared: dict) -> bool:
    """Only filters on existing policies are safe to swap in an active watcher."""

    def fixed(raw):
        filters = {"watch", "extensions", "resources", "structural"}
        return {
            **raw,
            "builds": {
                service: {k: v for k, v in policy.items() if k not in filters}
                for service, policy in raw.get("builds", {}).items()
            },
        }

    return bool(previous) and fixed(previous) == fixed(declared)


def unchanged_dependencies(binding, state, metadata):
    before = state.get("prepared_metadata") or {}
    if CONFIG_NAME not in before or CONFIG_NAME not in metadata:
        return False
    if any(
        before.get(k) != metadata.get(k)
        for k in before.keys() | metadata.keys()
        if k != CONFIG_NAME
    ):
        return False
    # For simple root mise declarations fingerprint() records a marker rather
    # than a hash, so compare the actual selections as well.
    if "tools" in metadata.values():
        return list(root_runtime_versions(binding.source)) == state.get("runtime_versions")
    return True


def _task_owners(spec, task):
    directory = PurePosixPath(spec.tasks[task].workdir)
    owners = set()
    for name, service in spec.services.items():
        workdir = PurePosixPath(service.workdir)
        if (
            task in spec.task_order(service.prepare)
            or workdir.is_relative_to(directory)
            or directory.is_relative_to(workdir)
        ):
            owners.add(name)
    return owners


def preparation_services(plan: PreparationPlan, *, structural=False, affected=None):
    """Check services sharing a pending task, including optional consumers."""
    spec = plan.spec
    pending = set(plan.tasks if structural else plan.pending_tasks)
    pending.update(task.name.removeprefix("resolve-") for task in plan.resolution_tasks)
    owners = set()
    for task in pending:
        services = _task_owners(spec, task)
        if not services:
            # An unclaimed task can affect the entire workspace.
            owners.update(spec.services)
            break
        owners.update(services)
    if affected is not None:
        owners.intersection_update(affected)
    return tuple(name for name in spec.services if name in owners)


def maintenance_services(plan: PreparationPlan, state: dict) -> set[str] | None:
    """None means full preparation. Never narrow when a changed input is unaccounted for."""
    spec = plan.spec
    before = state.get("prepared_metadata")
    previous = state.get("last_project")
    req = plan.requirements
    if (
        not previous
        or not before
        or not plan.metadata
        or state.get("recovery")
        or plan.configuration_update
        or plan.stale_builds
        or req.packages
        or req.enable_docker
        or req.docker_group
        or any(service.driver == "compose" for service in spec.services.values())
    ):
        return None
    old = parse_project(previous, plan.binding.environment)
    if (
        old.services.keys() != spec.services.keys()
        or any(
            old.services[name].workdir != service.workdir
            or old.services[name].driver != service.driver
            for name, service in spec.services.items()
        )
        or any(
            previous.get(key) != spec.raw.get(key)
            for key in previous.keys() | spec.raw.keys()
            if key != "services"
        )
    ):
        return None
    changed = {name for name, service in spec.services.items() if old.services[name] != service}
    pending = set(plan.pending_tasks)
    pending.update(task.name.removeprefix("resolve-") for task in plan.resolution_tasks)
    for path in before.keys() | plan.metadata.keys():
        if before.get(path) == plan.metadata.get(path) or path == CONFIG_NAME:
            continue
        file = PurePosixPath(path)
        if file.name not in PACKAGE_FILES or not any(
            file.is_relative_to(spec.tasks[name].workdir) for name in pending
        ):
            return None

    versions = set(state.get("runtime_versions", ())) ^ set(plan.runtime_versions)
    if versions:
        tools = {entry.rsplit("@", 1)[0] for entry in versions}
        unclaimed = tools.copy()
        for task in pending:
            unclaimed.difference_update(runtime_tools(spec.tasks[task]))
        for name, service in spec.services.items():
            used = runtime_tools(service)
            if not used:
                return None
            if used & tools:
                changed.add(name)
                unclaimed.difference_update(used)
        if unclaimed:
            return None
    for task in pending:
        owners = _task_owners(spec, task)
        if not owners:
            return None
        changed.update(owners)
    affected = dependents(spec, changed)
    # A project-wide update must quiesce sync as well, including on task failure.
    return affected if affected and affected != spec.services.keys() else None
