"""Static Cargo entry points and local dependency scopes. Never invoke Cargo here."""

from __future__ import annotations

import posixpath
import re
from pathlib import Path, PurePosixPath

from ..inspection import Inspection, current_inspection, read_toml
from .config import _strings, _table
from .models import relative_path


def _workspace(package: Path, manifests: dict) -> Path | None:
    for directory in (package, *package.parents):
        manifest = manifests.get(directory, {})
        if "workspace" not in manifest:
            continue
        workspace = _table(manifest["workspace"], "Cargo workspace")
        relative = package.relative_to(directory)
        if relative.parts and any(
            PurePosixPath(relative).full_match(pattern, case_sensitive=True)
            for pattern in _strings(workspace.get("exclude", []), "Cargo.workspace.exclude")
        ):
            return None
        return directory
    return package


def _member(directory: Path, workspace: Path, manifests: dict) -> bool:
    if directory == workspace:
        return True
    patterns = manifests[workspace]["workspace"].get("members", [])
    relative = PurePosixPath(directory.relative_to(workspace))
    return any(
        relative.full_match(pattern, case_sensitive=True)
        for pattern in _strings(patterns, "Cargo.workspace.members")
    )


def _dependencies(directory: Path, manifest: dict, workspace: Path, shared: dict):
    for table in (manifest, *_table(manifest.get("target", {}), "Cargo target").values()):
        for key in ("dependencies", "build-dependencies"):
            for name, dependency in _table(_table(table, "Cargo target").get(key, {}), key).items():
                if not isinstance(dependency, dict):
                    continue
                base = directory
                if dependency.get("workspace") is True:
                    base = workspace
                    dependency = shared.get(name)
                if isinstance(dependency, dict) and isinstance(path := dependency.get("path"), str):
                    # Resolve ../ only against the in-scope manifest map, never the filesystem.
                    yield posixpath.normpath(
                        posixpath.join(base.as_posix(), path.replace("\\", "/"))
                    )


def _binary(directory: Path, manifest: dict, inspection: Inspection) -> tuple[str, Path] | None:
    package = _table(manifest.get("package", {}), "Cargo package")
    name = package.get("name")
    if not isinstance(name, str) or not name:
        return None

    def source(path: Path) -> bool:
        return inspection.safe(path) and path.is_file()

    binaries = {}
    entries = manifest.get("bin", [])
    if not isinstance(entries, list):
        return None
    auto = not entries or package.get("edition", "2015") != "2015"
    if package.get("autobins", auto):
        main = directory / "src/main.rs"
        if source(main):
            binaries[name] = main
        folder = directory / "src/bin"
        if inspection.safe(folder) and folder.is_dir():
            for item in sorted(folder.iterdir()):
                if item.suffix == ".rs" and source(item):
                    binaries[item.stem] = item
                elif inspection.safe(item) and item.is_dir() and source(item / "main.rs"):
                    binaries[item.name] = item / "main.rs"
    declared = {}
    explicit_paths = set()
    for entry in entries:
        entry = _table(entry, "Cargo [[bin]]")
        target = entry.get("name")
        if not isinstance(target, str) or not re.fullmatch(r"[\w][\w-]*", target):
            continue
        if "path" in entry:
            if not isinstance(entry["path"], str):
                continue
            candidates = [directory / relative_path(entry["path"])]
        else:
            candidates = [directory / "src/main.rs"] if target == name else []
            candidates.extend(
                [directory / f"src/bin/{target}.rs", directory / "src/bin" / target / "main.rs"]
            )
        path = next((path for path in candidates if source(path)), None)
        if path is not None:
            explicit_paths.add(path)
        # A gated target still counts when deciding whether a default is unambiguous.
        declared[target] = None if entry.get("required-features") else path
    binaries = {name: path for name, path in binaries.items() if path not in explicit_paths}
    binaries.update(declared)
    # Do not launch every auxiliary CLI in src/bin, such as an import or cleanup job.
    default = package.get("default-run")
    if default is None and len(binaries) == 1:
        default = next(iter(binaries))
    if isinstance(default, str) and re.fullmatch(r"[\w][\w-]*", default) and binaries.get(default):
        return default, binaries[default]
    return None


def _sources(directory: Path, manifest: dict):
    yield directory / "src"
    build = manifest["package"].get("build", True)
    if build is not False:
        yield directory / (relative_path(build) if isinstance(build, str) else "build.rs")
    library = _table(manifest.get("lib", {}), "Cargo lib")
    if isinstance(library.get("path"), str):
        yield directory / relative_path(library["path"])


def discover_cargo(root: Path, paths: list[Path], raw: dict, identifier) -> None:
    if not paths:
        return
    inspection = current_inspection(root)
    manifests = {path.parent: read_toml(path) for path in paths}
    indexed = {path.as_posix(): path for path in manifests}
    workspaces = {directory: _workspace(directory, manifests) for directory in manifests}
    dependencies = {}
    for directory, manifest in manifests.items():
        # Workspace exclusions suppress automatic services, not an explicit path edge.
        workspace = workspaces[directory] or directory
        shared = _table(
            manifests[workspace].get("workspace", {}).get("dependencies", {}),
            "Cargo workspace.dependencies",
        )
        dependencies[directory] = [
            indexed[name]
            for name in _dependencies(directory, manifest, workspace, shared)
            if name in indexed
        ]

    for directory, manifest in manifests.items():
        workspace = workspaces[directory]
        if (
            workspace is None
            or not _member(directory, workspace, manifests)
            or "src-tauri" in directory.relative_to(root).parts
            or directory.name == "src-tauri"
            or "tauri" in _table(manifest.get("dependencies", {}), "Cargo dependencies")
            or any(
                (directory / name).is_file()
                for name in ("tauri.conf.json", "tauri.conf.json5", "Tauri.toml")
            )
        ):
            continue
        binary = _binary(directory, manifest, inspection)
        if not binary:
            continue
        target, entry = binary
        watched = {entry}
        pending, seen = [directory], set()
        while pending:
            member = pending.pop()
            if member in seen:
                continue
            seen.add(member)
            if "package" in manifests[member]:
                watched.update(_sources(member, manifests[member]))
            pending.extend(dependencies[member])
        if not all(inspection.safe(path) for path in watched):
            continue
        # src already includes main.rs, lib.rs and conventional bin targets.
        roots = sorted(
            path.relative_to(root).as_posix()
            for path in watched
            if not any(parent in watched for parent in path.parents)
        )
        key = identifier("rust", directory)
        fetch = identifier("fetch-rust", workspace)
        compile_task = identifier("build-rust", directory)
        raw["tasks"].setdefault(
            fetch,
            {
                "command": ["cargo", "fetch", "--locked"],
                "manager": "cargo",
                "workdir": workspace.relative_to(root).as_posix(),
                "tools": ["rust"],
            },
        )
        common = {"workdir": directory.relative_to(root).as_posix(), "tools": ["rust"]}
        args = ["--locked", "--bin", target]
        raw["tasks"][compile_task] = {
            **common,
            "command": ["cargo", "build", *args],
            "role": "build",
        }
        raw["services"][key] = {
            **common,
            "command": ["cargo", "run", *args],
            "prepare": [fetch],
        }
        raw["builds"][key] = {
            "watch": roots,
            "extensions": [".rs"],
            "structural": [],
            "resources": [],
            "source_task": compile_task,
            "resource_task": compile_task,
            "structural_task": compile_task,
            "restart_on_change": True,
        }
