"""Stage native executables outside the build tree and coordinate a cooperative exit."""

from __future__ import annotations

import os
import shutil
import stat
import time
import uuid
from dataclasses import replace
from pathlib import Path

from ..i18n import message
from .models import ProjectError, within
from .registry import read_json, write_json


class RestartDeferred(ProjectError):
    """Wait for another edit or an explicit retry instead of repeating a close prompt."""


def artifact_path(binding, policy, slots):
    slot = slots.get(policy.service)
    if slot not in ("a", "b"):
        return None
    filename = Path(policy.restart_artifact).name
    relative = f"artifacts/{policy.service}/{slot}/{filename}"
    path = within(binding.state, relative)
    if path != binding.state.resolve() / relative:
        raise ProjectError(message("invalid restart artifact: {path}", path=path))
    return path


def stage_artifacts(engine, built, state):
    """Write the inactive slot only. The engine commits the pointer with the build baseline."""
    slots = dict(state.get("artifact_slots", {}))
    generations = dict(state.get("artifact_generations", {}))
    for policy in engine.spec.builds:
        if policy.service not in built or not policy.restart_artifact:
            continue
        if policy.restart_artifact.startswith("{build_dir}/"):
            root = engine.binding.build_dir
            relative = policy.restart_artifact.removeprefix("{build_dir}/")
            source = within(root, relative)
            if source != engine.binding.state.resolve() / "build" / relative:
                raise ProjectError(message("invalid restart artifact: {path}", path=source))
        else:
            source = within(engine.binding.workspace, policy.restart_artifact)
        slots[policy.service] = "b" if slots.get(policy.service) == "a" else "a"
        target = artifact_path(engine.binding, policy, slots)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(uuid.uuid4().hex + ".tmp")
        try:
            if not source.is_file():
                raise ProjectError(message("invalid restart artifact: {path}", path=source))
            with source.open("rb") as stream, temporary.open("xb") as output:
                before = os.fstat(stream.fileno())
                windows = engine.binding.environment == "windows"
                if not windows:
                    temporary.chmod(0o600)
                if (
                    not stat.S_ISREG(before.st_mode)
                    or (windows and (source.suffix.lower() != ".exe" or stream.read(2) != b"MZ"))
                    or (
                        not windows
                        and (not os.access(source, os.X_OK) or stream.read(4) != b"\x7fELF")
                    )
                ):
                    raise ProjectError(message("invalid restart artifact: {path}", path=source))
                stream.seek(0)
                shutil.copyfileobj(stream, output, 1024 * 1024)
                after = source.stat()
                if (
                    not os.path.samestat(before, after)
                    or before.st_mtime_ns != after.st_mtime_ns
                    or before.st_size != output.tell()
                ):
                    raise ProjectError(message("invalid restart artifact: {path}", path=source))
            if not windows:
                engine.backend.prepare_executable(temporary)
            temporary.replace(target)
            generations[policy.service] = uuid.uuid4().hex
        finally:
            temporary.unlink(missing_ok=True)
    return {"artifact_slots": slots, "artifact_generations": generations} if slots else {}


def launch_command(engine, service):
    policy = next((p for p in engine.spec.builds if p.service == service.name), None)
    if not policy or not policy.restart_artifact:
        return service.command, None
    path = artifact_path(engine.binding, policy, engine.state().get("artifact_slots", {}))
    if not path or not path.is_file():
        raise ProjectError(
            message("invalid restart artifact: {path}", path=policy.restart_artifact)
        )
    argv = tuple(str(path) if arg == "{artifact}" else arg for arg in service.command.argv)
    return replace(service.command, argv=argv), path


def request_path(binding, instance):
    return binding.state / "close" / f"{instance}.json"


def handle_request(backend, child, artifact, path):
    # Only the worker can identify its own job/session. Never signal a PID from a state file.
    if not path.is_file():
        return
    request = read_json(path)
    if request.get("pending") and request.get("deadline", 0) > time.monotonic():
        # Consume before delivery: even a failed acknowledgement must not cause
        # repeated WM_CLOSE/SIGTERM requests for the same edit.
        path.unlink()
        try:
            accepted = backend.request_close(child, artifact)
        except OSError:
            accepted = False
        if not accepted:
            write_json(path, {"accepted": False})


def close_for_restart(engine, name, token, timeout=15):
    phase = engine.backend.phase(name)
    instance = phase.get("instance")
    if phase.get("phase") == "running" and isinstance(instance, str) and instance.isalnum():
        path = request_path(engine.binding, instance)
        deadline = time.monotonic() + timeout
        write_json(path, {"pending": True, "deadline": deadline})
        try:
            while time.monotonic() < deadline:
                engine._check_intent(token)
                if read_json(path).get("accepted") is False:
                    break
                current = read_json(engine.binding.state / "workers" / f"{name}.json")
                if current.get("phase") == "stopped" and not engine.backend.active(name):
                    return
                if current.get("phase") == "failed":
                    break
                time.sleep(0.1)
        finally:
            path.unlink(missing_ok=True)
    raise RestartDeferred(
        message(
            "safe restart deferred for {name}; save and close the application or retry build",
            name=name,
        )
    )
