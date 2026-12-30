from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ..i18n import message
from ..workflows import mise_environment
from .diagnostic_evidence import failure_log
from .diagnostics import diagnostic
from .logfiles import rotate_log
from .models import CommandSpec, ProjectBinding, ProjectError, ProjectSpec, within
from .process_errors import run_process
from .toolchain import root_runtime_versions


class Executor:
    def __init__(self, spec: ProjectSpec, binding: ProjectBinding, backend):
        self.spec, self.binding, self.backend = spec, binding, backend

    def user_environment(self, additions: dict[str, str] | None = None) -> dict[str, str]:
        environment = self.backend.environment()
        if additions:
            environment.update(additions)
        environment.update(
            DEV_TOOLS_SOURCE_ROOT=str(self.binding.source),
            DEV_TOOLS_PROJECT_ROOT=str(self.binding.workspace),
            DEV_TOOLS_PROJECT_ID=self.binding.project_id,
            DEV_TOOLS_STATE_DIR=str(self.binding.app_dir),
            DEV_TOOLS_BUILD_DIR=str(self.binding.build_dir),
        )
        if self.spec.toolchain == "mise":
            protected = mise_environment(self.binding.source, self.binding.workspace)
            for key in (
                "MISE_GLOBAL_CONFIG_FILE",
                "MISE_AUTO_INSTALL",
                "MISE_EXEC_AUTO_INSTALL",
                "MISE_NOT_FOUND_AUTO_INSTALL",
                "MISE_NOT_FOUND_SYSTEM_FALLBACK",
                "MISE_TRUSTED_CONFIG_PATHS",
            ):
                environment[key] = protected[key]
        return environment

    def identity(
        self, argv: list[str], environment: dict[str, str]
    ) -> tuple[list[str], dict[str, str]]:
        return self.backend.identity(argv, environment)

    def resolve(
        self,
        command: CommandSpec,
        *,
        workdir: str = ".",
        options: dict[str, Any] | None = None,
        additions: dict[str, str] | None = None,
        source: bool = False,
        spring_classpath: str = "",
    ) -> tuple[list[str], Path, dict[str, str]]:
        root = self.binding.source if source else self.binding.workspace
        cwd = within(root, workdir)
        options = options or {}
        replacements = {"{python}": self.backend.python_command}
        paths = {
            "{exe}": ".exe" if self.binding.environment == "windows" else "",
            "{build_dir}": str(self.binding.build_dir),
            "{state_dir}": str(self.binding.app_dir),
            "{project_id}": self.binding.project_id,
        }
        replacements.update(paths)
        python_root = within(root, str(options.get("python", {}).get("root", workdir)))
        replacements["{venv_python}"] = str(self.backend.venv_python(python_root))
        from .drivers import maven_runtime

        maven, maven_env = maven_runtime(
            self.binding, self.backend, workdir, options, source=source
        )
        replacements["{maven}"] = maven
        replacements["{spring_classpath}"] = spring_classpath
        if command.argv:
            argv = []
            for item in command.argv:
                for key, value in replacements.items():
                    item = item.replace(key, value)
                argv.append(item)
        else:
            argv = (
                ["pwsh", "-NoProfile", "-NonInteractive", "-Command", command.script]
                if command.shell == "pwsh"
                else ["bash", "-c", command.script]
            )
        declared = dict(additions or {})
        for key, value in declared.items():
            for placeholder, replacement in paths.items():
                value = value.replace(placeholder, replacement)
            declared[key] = value
        environment = self.user_environment({**maven_env, **declared})
        if (
            self.spec.toolchain == "system"
            and argv[0] in {"cargo", "rustc"}
            and not shutil.which(argv[0], path=environment.get("PATH"))
            and (cargo := self.backend.cargo_path())
        ):
            directory = str(Path(cargo).parent)
            environment["PATH"] = directory + os.pathsep + environment.get("PATH", "")
            argv[0] = shutil.which(argv[0], path=directory) or argv[0]
        argv = self.backend.command(argv)
        if self.spec.toolchain == "mise":
            if shutil.which("mise") is None:
                raise ProjectError(message("mise is unavailable; run the dev-tools installer"))
            argv = ["mise", "exec", *root_runtime_versions(self.binding.source), "--", *argv]
        argv, environment = self.identity(argv, environment)
        return argv, cwd, environment

    def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str] | None = None,
        project: bool = True,
        capture: bool = False,
        check: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        environment = self.user_environment(env)
        if project:
            argv, environment = self.identity(argv, environment)
        result = run_process(
            argv,
            cwd=cwd,
            env=environment,
            capture_output=capture,
            **({} if capture else {"stdout": sys.stderr, "stderr": sys.stderr}),
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
        if check and result.returncode:
            raise ProjectError(
                message(
                    "command failed ({returncode}): {value}",
                    returncode=result.returncode,
                    value=argv[0],
                )
            )
        return result

    def task(self, task) -> None:
        argv, cwd, environment = self.resolve(
            task.command, workdir=task.workdir, options=task.options, additions=task.env
        )
        if not cwd.is_dir():
            raise ProjectError(message("task workdir does not exist: {cwd}", cwd=cwd))
        log_path = self.binding.state / "logs/tasks" / f"{task.name}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        rotate_log(log_path)
        with log_path.open("ab") as log:
            log_start = os.fstat(log.fileno()).st_size
            result = run_process(
                argv,
                cwd=cwd,
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
                check=False,
                **self.backend.task_options(),
            )
        if result.returncode:
            error = ProjectError(
                message(
                    "task {name} failed ({returncode}); log: {log_path}",
                    name=task.name,
                    returncode=result.returncode,
                    log_path=log_path,
                )
            )
            error.diagnostics = [
                diagnostic(
                    "task.failed",
                    stage="build",
                    evidence={"task": task.name, "exit_code": result.returncode},
                )
            ]
            error.diagnostics.extend(
                diagnostic("log.message", severity="info", evidence={"message": value})
                for value in failure_log(
                    log_path, {"phase": "failed", "updated_at": time.time()}, start=log_start
                )
            )
            raise error
