"""Isolated, real native supervision smoke test; never uses existing registrations."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from dev_tools.projects.config import render_toml


def free_port() -> int:
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        return server.getsockname()[1]


def smoke() -> dict:
    repository = Path(__file__).resolve().parents[2]
    environment_name = "windows" if os.name == "nt" else "wsl"
    with (
        tempfile.TemporaryDirectory(prefix="dev-tools-native-") as temporary,
        contextlib.ExitStack() as resources,
    ):
        root = Path(temporary).resolve()
        controller = repository
        if environment_name == "windows":
            controller = root / "controller"
            shutil.copytree(repository / "scripts", controller / "scripts")
            shutil.copytree(repository / "src/dev_tools", controller / "src/dev_tools")
            (controller / ".host-python.win").write_text(
                str(Path(sys.executable).resolve()) + "\n", encoding="utf-8"
            )
        source_root = root
        if base := os.environ.get("DEV_TOOLS_TEST_SOURCE_ROOT"):
            source_root = Path(
                resources.enter_context(
                    tempfile.TemporaryDirectory(prefix="dev-tools-source-", dir=base)
                )
            )
        source = source_root / "项目 & spaces"
        source.mkdir()
        (source / "source").mkdir()
        (source / "source/Fixture.java").write_text("class Fixture {}", encoding="utf-8")
        (source / "source/config.yaml").write_text("initial", encoding="utf-8")
        prepare = 'from pathlib import Path; import sys; sys.exit(7) if Path("fail.flag").exists() else Path("prepared.txt").write_text("ready")'
        build = 'from pathlib import Path; import time; Path("build.txt").write_text(str(time.time_ns()))'
        ports = [free_port(), free_port()]
        raw = {
            "schema": 1,
            "name": "fixture-" + root.name[-12:].lower(),
            "toolchain": "system",
            "rebuild_on_branch": True,
            "sync_exclude": ["prepared.txt", "build.txt"],
            "tasks": {
                "install": {"command": [sys.executable, "-I", "-c", prepare]},
                "build": {"command": [sys.executable, "-I", "-c", build], "role": "build"},
            },
            "services": {
                "api": {
                    "command": [
                        sys.executable,
                        "-I",
                        "-m",
                        "http.server",
                        str(ports[0]),
                        "--bind",
                        "127.0.0.1",
                    ],
                    "health": {"tcp": ports[0], "timeout": 30},
                    "restart": "never",
                },
                "web": {
                    "command": [
                        sys.executable,
                        "-I",
                        "-m",
                        "http.server",
                        str(ports[1]),
                        "--bind",
                        "127.0.0.1",
                    ],
                    "health": {"http": f"http://127.0.0.1:{ports[1]}/", "timeout": 30},
                    "depends_on": ["api"],
                    "restart": "never",
                },
            },
            "builds": {
                "api": {
                    "watch": ["source"],
                    "source_task": "build",
                    "resource_task": "build",
                    "structural_task": "build",
                }
            },
        }
        (source / "dev-tools.toml").write_text(render_toml(raw), encoding="utf-8")
        environment = os.environ.copy()
        environment.update(
            PYTHONPATH=str(controller / "src"),
            PYTHONUTF8="1",
            DEV_TOOLS_REGISTRY_ROOT=str(root / "registry"),
            DEV_TOOLS_STATE_ROOT=str(root / "state"),
            DEV_TOOLS_CACHE_ROOT=str(root / "cache"),
        )
        if environment_name == "wsl":
            environment["DEV_TOOLS_TEST_TRANSIENT"] = "1"
        name = raw["name"]

        entry = (
            [
                "pwsh",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(controller / "scripts/dev-tools.ps1"),
            ]
            if environment_name == "windows"
            else ["bash", str(repository / "scripts/dev-tools")]
        )

        def invoke(*arguments, expected=0, cwd=source):
            result = subprocess.run(
                [*entry, "--env", "win" if os.name == "nt" else "wsl", *arguments],
                env=environment,
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=90,
                check=False,
            )
            if result.returncode != expected:
                raise AssertionError(
                    f"{arguments}: {result.returncode}\n{result.stdout}\n{result.stderr}"
                )
            return result

        def status():
            return json.loads(invoke("status", "--json", cwd=source / "source").stdout)

        def await_file(path, previous=None):
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                if path.is_file() and path.read_text() != previous:
                    return path.read_text()
                time.sleep(0.5)
            logs = {
                log.name: log.read_text(encoding="utf-8", errors="replace")[-2000:]
                for log in (Path(binding["state"]) / "logs").glob("*.log")
            }
            raise AssertionError(f"monitor did not rebuild: {path}; status={status()}; logs={logs}")

        binding = json.loads(invoke("register", "--json").stdout)["binding"]
        try:
            listing = json.loads(invoke("list", "--json").stdout)
            if [item["name"] for item in listing["projects"]] != [name]:
                raise AssertionError(listing)
            plan = json.loads(invoke("check", "--json").stdout)
            if not plan["ready"] or (source / "prepared.txt").exists():
                raise AssertionError(plan)
            binding = plan["binding"]
            workspace = Path(binding["workspace"])
            invoke("start", name)
            if not (workspace / "prepared.txt").is_file():
                raise AssertionError("preparation task did not execute in native workspace")
            invoke("start")
            first = status()
            if not first["ready"] or first["healthy"] is not True:
                raise AssertionError(first)
            invoke("restart", name, "--service", "web")
            scoped = status()
            if (
                not scoped["ready"]
                or scoped["services"]["api"]["pid"] != first["services"]["api"]["pid"]
                or scoped["services"]["web"]["pid"] == first["services"]["web"]["pid"]
            ):
                raise AssertionError(scoped)
            # The automatic prepare path should also leave the upstream server running.
            raw["services"]["web"]["env"] = {"FIXTURE_MODE": "reloaded"}
            (source / "dev-tools.toml").write_text(render_toml(raw), encoding="utf-8")
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                updated = status()
                if (
                    updated["ready"]
                    and updated["services"]["web"]["pid"] != scoped["services"]["web"]["pid"]
                ):
                    break
                time.sleep(0.5)
            else:
                raise AssertionError(updated)
            if updated["services"]["api"]["pid"] != scoped["services"]["api"]["pid"]:
                raise AssertionError("changing web settings restarted the upstream API")
            invoke("build", "--service", "api")
            manual_build = (workspace / "build.txt").read_text()
            first = status()
            # Each supervisor launched the same worker and watches the same declaration.
            time.sleep(8)  # Reach the maximum idle backoff before editing.
            if environment_name == "wsl":
                observation = Path(binding["state"]) / "source-observation.json"
                previous = json.loads(observation.read_text())["observed_at"]
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    current = json.loads(observation.read_text())["observed_at"]
                    if current != previous:
                        if current - previous < 2.8:
                            raise AssertionError("idle rsync never reached its backoff interval")
                        break
                    time.sleep(0.2)
                else:
                    raise AssertionError("idle source polling stopped entirely")
            idle = status()
            if any(
                idle["services"][service]["pid"] != first["services"][service]["pid"]
                for service in first["services"]
            ):
                raise AssertionError("idle monitoring restarted an application")
            (source / "source/Fixture.java").write_text(
                "class Fixture { int value; }", encoding="utf-8"
            )
            stamp = await_file(workspace / "build.txt", manual_build)
            hot = status()
            if hot["services"]["api"]["pid"] != first["services"]["api"]["pid"]:
                raise AssertionError("source build restarted the process")
            (source / "source/config.yaml").write_text("updated", encoding="utf-8")
            await_file(workspace / "build.txt", stamp)
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                rebuilt = status()
                if rebuilt["ready"]:
                    break
                time.sleep(0.5)
            if (
                not rebuilt["ready"]
                or rebuilt["services"]["api"]["pid"] == first["services"]["api"]["pid"]
            ):
                raise AssertionError(rebuilt)
            # A running project reconciles changed declarations without a prepare command.
            raw["services"]["added"] = {
                "command": [sys.executable, "-I", "-c", "import time; time.sleep(300)"],
                "restart": "never",
            }
            (source / "dev-tools.toml").write_text(render_toml(raw), encoding="utf-8")
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                updated = status()
                if updated["ready"] and updated["services"].get("added", {}).get("ready"):
                    break
                time.sleep(0.5)
            else:
                raise AssertionError(updated)
            raw["services"].pop("added")
            (source / "dev-tools.toml").write_text(render_toml(raw), encoding="utf-8")
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                updated = status()
                if (
                    updated["ready"]
                    and "added" not in updated["services"]
                    and "added"
                    not in {
                        path.stem
                        for path in (Path(binding["state"]) / "workers").glob("*.json")
                        if json.loads(path.read_text()).get("phase") == "running"
                    }
                ):
                    break
                time.sleep(0.5)
            else:
                raise AssertionError(updated)
            # A failed prepare leaves services stopped and remembers the active set.
            (source / "fail.flag").write_text("fail")
            failure = invoke("prepare", name, expected=1)
            failed = status()
            if not failed["recovery"] or any(item["ready"] for item in failed["services"].values()):
                raise AssertionError(f"{failed}; prepare={failure.stdout} {failure.stderr}")
            (source / "fail.flag").unlink()
            invoke("prepare", name)
            if not status()["ready"]:
                raise AssertionError(status())
            invoke("restart", name)
            renamed = name + "-renamed"
            invoke("rename", renamed)
            name = renamed
            if not status()["ready"]:
                raise AssertionError(status())
            invoke("stop", name)
            if status()["ready"]:
                raise AssertionError("stop did not stop services")
            previous_build = (workspace / "build.txt").read_text()
            (source / "source/Fixture.java").write_text(
                "class Fixture { int editedWhileStopped; }", encoding="utf-8"
            )
            invoke("start", name)
            if (workspace / "build.txt").read_text() == previous_build or not status()["ready"]:
                raise AssertionError("restart did not rebuild edits made while stopped")
            invoke("stop", name)
            return {
                "environment": environment_name,
                "schema_version": plan["schema_version"],
                "services": list(first["services"]),
                "prepare_recovery": True,
                "automatic_prepare": True,
                "automatic_reconfiguration": True,
                "hot_build": True,
                "idle_wakeup": True,
                "idle_backoff_observed": environment_name == "wsl",
                "resource_restart": True,
                "scoped_restart": True,
                "scoped_maintenance": True,
                "stopped_source_rebuild": True,
                "rename": True,
                "implicit_name": True,
                "list": True,
                "build": True,
                "native_workspace": workspace != source,
            }
        finally:
            invoke("unregister")
            if json.loads(invoke("list", "--json").stdout)["projects"]:
                raise AssertionError("unregister left the native registration")
            if not source.is_dir() or not (Path(binding["state"]) / "project.json").is_file():
                raise AssertionError("default unregister deleted source or state")
            for port in ports:
                with socket.socket() as probe:
                    probe.settimeout(1)
                    if probe.connect_ex(("127.0.0.1", port)) == 0:
                        raise AssertionError(f"native worker leaked its HTTP process: {port}")


if __name__ == "__main__":
    print(json.dumps(smoke(), ensure_ascii=False, indent=2))
