from __future__ import annotations

import base64
import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from ...i18n import language, message
from ...projects.models import ProjectError, ProjectSpec
from ...projects.process_errors import run_process
from ...projects.registry import read_json, write_json
from .base import Backend, PlatformRequirements

REPOSITORY = Path(__file__).resolve().parents[4]


class WindowsBackend(Backend):
    def child_options(self) -> dict:
        # A hidden controller must not pass its show state to a GUI client.
        # CREATE_NO_WINDOW independently keeps console applications hidden.
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 1  # SW_SHOWNORMAL; GUI applications remain visible.
        return {"creationflags": subprocess.CREATE_NO_WINDOW, "startupinfo": startup}

    def task_options(self) -> dict:
        return self.child_options()

    def guard_worker(self) -> None:
        from .windows_job import guard_worker

        guard_worker()

    def port_conflicts(self, spec, names):
        from ...projects.access import LOOPBACK
        from ...toolbox.platforms.windows_sockets import socket_table

        ports = {}
        for name in names:
            service = spec.services[name]
            if service.driver != "process":
                continue
            if port := service.health.get("tcp"):
                ports.setdefault(port, []).append(name)
            if service.health.get("http"):
                url = urlsplit(service.health["http"])
                if url.hostname in LOOPBACK and url.port and url.port != service.health.get("tcp"):
                    ports.setdefault(url.port, []).append(name)
        if not ports:
            return {}
        api = ctypes.WinDLL("iphlpapi", use_last_error=True)
        conflicts = {}
        for family in (socket.AF_INET, socket.AF_INET6):
            for row in socket_table(api, "tcp", family, None):
                if row["address"] not in LOOPBACK and row["address"] not in {"0.0.0.0", "::"}:
                    continue
                for name in ports.get(row["port"], ()):
                    conflicts.setdefault(name, (row["port"], row["pid"]))
        return conflicts

    def request_close(self, child: subprocess.Popen, artifact: Path) -> bool:
        from .windows_job import close_window

        return child.poll() is None and close_window(artifact)

    def _native(self, action: str, path: Path) -> dict:
        result = run_process(
            [
                "pwsh",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(REPOSITORY / "scripts/dev-tools-native.ps1"),
                "-Action",
                action,
                "-RequestPath",
                str(path),
                "-Language",
                language(),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30,
        )
        if result.returncode:
            raise ProjectError(result.stderr.strip() or f"Windows native {action} failed")
        return json.loads(result.stdout)

    def _identity_path(self, worker: str) -> Path:
        return self.binding.state / "native" / (worker + ".json")

    def requirements(self, spec: ProjectSpec) -> PlatformRequirements:
        unresolved = []
        if not shutil.which("pwsh"):
            unresolved.append(message("Windows process control requires PowerShell 7"))
        if any(
            service.driver == "compose" for service in spec.services.values()
        ) and not shutil.which("docker"):
            unresolved.append(
                message("Docker is unavailable; configure a native Windows Docker engine")
            )
        elif any(service.driver == "compose" for service in spec.services.values()):
            for arguments in (["docker", "compose", "version"], ["docker", "info"]):
                try:
                    result = run_process(
                        arguments,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        check=False,
                        timeout=15,
                    )
                except ProjectError as exc:
                    unresolved.append(exc.args[0])
                    break
                if result.returncode:
                    unresolved.append(
                        message(
                            "native Windows Docker/Compose engine is unavailable: {value}",
                            value=result.stderr.strip(),
                        )
                    )
                    break
        if spec.rebuild_on_branch and not shutil.which("git"):
            unresolved.append(message("Git is unavailable for branch monitoring"))
        return PlatformRequirements(unresolved=tuple(unresolved))

    def install_requirements(self, requirements: PlatformRequirements) -> None:
        if requirements.unresolved:
            raise ProjectError("; ".join(requirements.unresolved))

    def command(self, argv: list[str]) -> list[str]:
        executable = shutil.which(argv[0]) or argv[0]
        if Path(executable).suffix.lower() not in {".cmd", ".bat"} and argv[0] not in {
            "npm",
            "npx",
            "mvn",
            "pnpm",
            "yarn",
        }:
            return argv
        payload = base64.b64encode(json.dumps(argv).encode()).decode()
        script = f"$items = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{payload}')) | ConvertFrom-Json; & $items[0] @($items | Select-Object -Skip 1); exit $LASTEXITCODE"
        encoded = base64.b64encode(script.encode("utf-16-le")).decode()
        return ["pwsh", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]

    def terminate_child(self, child: subprocess.Popen) -> None:
        from .windows_job import drain_worker_job

        super().terminate_child(child)
        drain_worker_job()

    def start(self, worker: str) -> None:
        if self.active(worker):
            return
        request = self.binding.state / "native" / (worker + ".launch.json")
        environment = os.environ.copy()
        environment.update(PYTHONPATH=str(REPOSITORY / "src"), PYTHONUTF8="1")
        # Detached native workers can run outside the caller's Windows filesystem
        # context (for example an MSIX host). Keep their registry and state roots.
        from .layout import storage

        registry_root, state_root = storage("windows")
        environment.update(
            DEV_TOOLS_REGISTRY_ROOT=str(registry_root),
            DEV_TOOLS_STATE_ROOT=str(state_root),
        )
        command = [
            sys.executable,
            "-P",
            "-m",
            "dev_tools",
            "--env",
            "win",
            "_worker",
            f"{self.binding.name}:{worker}",
        ]
        write_json(self.binding.state / "workers" / (worker + ".json"), {"phase": "starting"})
        write_json(
            request,
            {
                "command_line": subprocess.list2cmdline(command),
                "cwd": str(REPOSITORY),
                "environment": environment,
            },
        )
        try:
            identity = self._native("launch", request)
            write_json(self._identity_path(worker), identity)
        finally:
            request.unlink(missing_ok=True)

    def active(self, worker: str) -> bool:
        path = self._identity_path(worker)
        return bool(read_json(path)) and bool(self._native("query", path)["active"])

    def phases(self, workers: tuple[str, ...]) -> dict[str, dict]:
        directory = self.binding.state / "native"
        activity = {}
        if directory.is_dir():
            from .windows_job import worker_activity

            identities = {name: read_json(self._identity_path(name)) for name in workers}
            try:
                activity = worker_activity(identities)
            except OSError:
                activity = self._native("query", directory)
        return {
            worker: self._phase(worker, active=bool(activity.get(worker))) for worker in workers
        }

    def stop(self, worker: str) -> None:
        path = self._identity_path(worker)
        if read_json(path):
            self._native("stop", path)
        write_json(self.binding.state / "workers" / (worker + ".json"), {"phase": "stopped"})
