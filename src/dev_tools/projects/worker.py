"""The same service and monitor worker runs behind both native supervisors."""

from __future__ import annotations

import os
import signal
import subprocess
import time
import uuid
from threading import Event

from ..i18n import error_detail, message
from .drivers import compose_command, spring_classpath
from .health import ready_path
from .hot_restart import handle_request, launch_command, request_path
from .lifecycle import require_free_ports
from .logfiles import failure_codes, rotate_log
from .models import ProjectError
from .monitoring import sync_loop, watch_loop
from .process_errors import process_error
from .registry import write_json


def restart_delay(consecutive: int) -> int:
    return min(30, 2 ** min(5, max(0, consecutive - 1)))


def run_worker(engine, name: str) -> int:
    stop = Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    phase_path = engine.binding.state / "workers" / f"{name}.json"
    log_path = engine.binding.state / "logs" / f"{name}.log"

    def phase(value: str, **details) -> None:
        write_json(phase_path, {"phase": value, "updated_at": time.time(), **details})

    try:
        engine.backend.guard_worker()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        rotate_log(log_path)
        log_stream = log_path.open("a", encoding="utf-8", buffering=1)
    except (ProjectError, OSError) as exc:
        phase("failed", error=str(exc), error_detail=error_detail(exc), exit_code=1)
        return 1

    with log_stream as log:
        if name in {"__sync", "__watch"}:
            import contextlib

            try:
                with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
                    (sync_loop if name == "__sync" else watch_loop)(
                        engine, stop, lambda: phase("running")
                    )
                phase("stopped")
                return 0
            except (ProjectError, OSError, subprocess.SubprocessError) as exc:
                if isinstance(exc, subprocess.SubprocessError):
                    exc = process_error(exc)
                log.write(f"{exc}\n")
                phase("failed", error=str(exc), error_detail=error_detail(exc), exit_code=1)
                return 1
        if name not in engine.spec.services:
            raise ProjectError(message("unknown service: {service}", service=name))
        service = engine.spec.services[name]
        last_failure = None
        restart_count = consecutive = 0
        while not stop.is_set():
            child = None
            try:
                # A different listener may have appeared during retry backoff.
                require_free_ports(engine.backend, engine.spec, (name,))
                command, artifact = launch_command(engine, service)
                if service.driver == "compose":
                    command = compose_command(
                        engine.binding, service, "up", "--no-build", "--remove-orphans"
                    )
                classpath = spring_classpath(engine.binding, engine.backend, service)
                identity = {}
                additions = dict(service.env)
                if artifact or service.health.get("ready_file"):
                    instance = uuid.uuid4().hex
                    generation = (
                        engine.state().get("artifact_generations", {}).get(name)
                        if artifact
                        else None
                    )
                    identity = {"instance": instance, "generation": generation or instance}
                    additions.update(
                        DEV_TOOLS_INSTANCE_ID=instance, DEV_TOOLS_GENERATION=identity["generation"]
                    )
                    if service.health.get("ready_file"):
                        additions["DEV_TOOLS_READY_FILE"] = str(ready_path(engine.binding, name))
                argv, cwd, environment = engine.executor.resolve(
                    command,
                    workdir=service.workdir,
                    options=service.options,
                    additions=additions,
                    spring_classpath=classpath,
                )
                log.flush()
                log_start = os.fstat(log.fileno()).st_size
                child = subprocess.Popen(
                    argv,
                    cwd=cwd,
                    env=environment,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    **engine.backend.child_options(),
                )
                started = time.monotonic()
                request = request_path(engine.binding, identity["instance"]) if artifact else None
                phase(
                    "running",
                    pid=child.pid,
                    log_start=log_start,
                    last_failure=last_failure,
                    restart_count=restart_count,
                    **identity,
                )
                while child.poll() is None and not stop.wait(0.2):
                    if request:
                        try:
                            handle_request(engine.backend, child, artifact, request)
                        except (OSError, ValueError) as exc:
                            # Failure to deliver a close request must never kill the application.
                            log.write(f"{exc}\n")
                if stop.is_set():
                    engine.backend.terminate_child(child)
                    phase("stopped")
                    return 0
                code = child.wait()
                engine.backend.terminate_child(child)
                restart = (
                    service.restart == "always" or service.restart == "on-failure" and code != 0
                )
                if code:
                    codes = failure_codes(log_path, log_start)
                    last_failure = {
                        "exit_code": code,
                        "at": time.time(),
                        "log_codes": codes,
                        "log_start": log_start,
                        "log_end": os.fstat(log.fileno()).st_size,
                    }
                if restart:
                    restart_count += 1
                    consecutive = 1 if time.monotonic() - started >= 60 else consecutive + 1
                phase(
                    "restarting" if restart else "failed" if code else "stopped",
                    exit_code=code,
                    error=f"command exited with code {code}" if code else "",
                    error_detail=message("command exited with code {code}", code=code).as_dict()
                    if code
                    else None,
                    last_failure=last_failure,
                    restart_count=restart_count,
                )
                if not restart:
                    return code
                stop.wait(restart_delay(consecutive))
            except (ProjectError, OSError, subprocess.SubprocessError) as exc:
                if isinstance(exc, subprocess.SubprocessError):
                    exc = process_error(exc)
                cleanup_error = ""
                if child:
                    try:
                        engine.backend.terminate_child(child)
                    except (ProjectError, OSError, subprocess.SubprocessError) as cleanup:
                        if isinstance(cleanup, subprocess.SubprocessError):
                            cleanup = process_error(cleanup)
                        cleanup_error = str(cleanup)
                log.write(f"{exc}\n")
                phase(
                    "failed",
                    error=str(exc),
                    error_detail=error_detail(exc),
                    cleanup_error=cleanup_error,
                    exit_code=1,
                )
                return 1
        phase("stopped")
    return 0
