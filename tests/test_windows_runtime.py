from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


@unittest.skipUnless(os.name == "nt" and shutil.which("pwsh"), "Windows PowerShell required")
class WindowsRuntimeTests(unittest.TestCase):
    def test_listener_checks_only_local_process_health_ports(self):
        from dev_tools.projects.models import CommandSpec, ProjectSpec, ServiceSpec
        from dev_tools.runtimes.platforms.windows import WindowsBackend

        with socket.socket() as listener, socket.socket() as idle:
            listener.bind(("127.0.0.1", 0))
            idle.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            command = CommandSpec(argv=("unused",))
            services = {
                "local": ServiceSpec(
                    "local", command, health={"http": f"http://localhost:{port}/health"}
                ),
                "both": ServiceSpec(
                    "both",
                    command,
                    health={"tcp": idle.getsockname()[1], "http": f"http://127.0.0.1:{port}"},
                ),
                "remote": ServiceSpec(
                    "remote", command, health={"http": f"http://example.org:{port}"}
                ),
                "container": ServiceSpec(
                    "container", command, driver="compose", health={"tcp": port}
                ),
                "plain": ServiceSpec("plain", command),
            }
            backend = WindowsBackend(None)
            spec = ProjectSpec("test", {}, services)
            owner = (port, os.getpid())
            self.assertEqual(
                backend.port_conflicts(spec, services), {"local": owner, "both": owner}
            )
            self.assertEqual(backend.port_conflicts(spec, ("remote", "container", "plain")), {})

    def test_failed_prepare_blocks_before_dependency_cleanup_then_start_recovers(self):
        from dev_tools.projects.cli import engine_for
        from dev_tools.projects.config import render_toml
        from dev_tools.projects.diagnostics import error_diagnostics
        from dev_tools.projects.models import ProjectError
        from dev_tools.projects.registry import Registry, write_json

        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.dict(
                os.environ,
                DEV_TOOLS_REGISTRY_ROOT=str(Path(temporary) / "registry"),
                DEV_TOOLS_STATE_ROOT=str(Path(temporary) / "state"),
            ),
        ):
            root = Path(temporary) / "source"
            root.mkdir()
            marker = root / "node_modules" / "keep.node"
            marker.parent.mkdir()
            marker.write_text("untouched")
            (root / "package-lock.json").write_text('{"lockfileVersion":3}')
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                port = listener.getsockname()[1]
                raw = {
                    "schema": 1,
                    "name": "fixture-residual",
                    "toolchain": "system",
                    "dependency_mode": "locked",
                    "tasks": {
                        "install": {
                            "manager": "npm",
                            "command": [
                                sys.executable,
                                "-c",
                                "from pathlib import Path; Path('node_modules/keep.node').unlink()",
                            ],
                        }
                    },
                    "services": {
                        "web": {
                            "command": [
                                sys.executable,
                                "-m",
                                "http.server",
                                str(port),
                                "--bind",
                                "127.0.0.1",
                            ],
                            "health": {"tcp": port},
                            "prepare": ["install"],
                            "restart": "never",
                        }
                    },
                }
                (root / "dev-tools.toml").write_text(render_toml(raw), encoding="utf-8")
                binding = Registry("windows").register(root)
                engine = engine_for("windows", binding.name)
                recovery = {
                    "operation": "prepare",
                    "current_task": "install",
                    "restore_workers": ["web"],
                    "error": "prior install failure",
                }
                engine.save(recovery=recovery, last_project=raw)
                recovery = engine.state()["recovery"]
                write_json(binding.state / "workers/web.json", {"phase": "stopped"})
                write_json(binding.state / "native/web.json", {"pid": 1999999999, "start_ticks": 1})
                facts = engine.status()["services"]["web"]["diagnostics"]
                self.assertEqual(facts[0]["evidence"], {"port": port, "pid": os.getpid()})
                for operation in (engine.start, engine.restart, engine.prepare):
                    with self.assertRaises(ProjectError) as failure:
                        operation()
                    self.assertEqual(
                        error_diagnostics(failure.exception)[0]["code"], "service.port_in_use"
                    )
                    self.assertEqual(engine.state()["recovery"], recovery)
                    self.assertEqual(marker.read_text(), "untouched")
                    self.assertFalse(engine.intent())
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    pass
            # A listener can also appear after preflight, while synchronizing.
            with socket.socket() as late:
                late.bind(("127.0.0.1", port))
                with (
                    patch.object(engine.backend, "sync", side_effect=lambda spec: late.listen()),
                    self.assertRaises(ProjectError) as failure,
                ):
                    engine.prepare()
                self.assertEqual(
                    error_diagnostics(failure.exception)[0]["code"], "service.port_in_use"
                )
                self.assertEqual(marker.read_text(), "untouched")
            try:
                engine.start()
                status = engine.status()
                self.assertTrue(status["ready"], status)
                self.assertIsNone(status["recovery"])
                self.assertFalse(marker.exists())
                pid = status["services"]["web"]["pid"]
                self.assertTrue(pid)
                engine.backend.stop("__watch")
                engine.start()
                resumed = engine.status()
                self.assertTrue(resumed["ready"], resumed)
                self.assertEqual(resumed["services"]["web"]["pid"], pid)
            finally:
                engine.stop()

    def test_native_stop_checks_identity_and_accepts_an_already_terminated_process(self):
        script = Path(__file__).parents[1] / "scripts/dev-tools-native.ps1"
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", "import time; time.sleep(60)"],
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                harness = root / "stop.ps1"
                harness.write_text(
                    """param($Native, $ChildId, $RequestPath)
$ErrorActionPreference = 'Stop'
$global:FixturePid = [int]$ChildId
$candidate = Get-Process -Id $global:FixturePid
$ticks = $candidate.StartTime.ToUniversalTime().Ticks
@{pid=$global:FixturePid; start_ticks=$ticks+1} | ConvertTo-Json | Set-Content $RequestPath
function taskkill.exe { throw 'Mismatched identity must not be terminated' }
$answer = & $Native -Action stop -RequestPath $RequestPath | ConvertFrom-Json
if ($answer.active) { throw 'Wrong identity reported active' }
if (-not (Get-Process -Id $global:FixturePid)) { throw 'Unrelated process was killed' }
@{pid=$global:FixturePid; start_ticks=$ticks} | ConvertTo-Json | Set-Content $RequestPath
@{pid=$global:FixturePid; start_ticks=$ticks+1} | ConvertTo-Json | Set-Content (Join-Path (Split-Path $RequestPath) 'wrong.json')
@{command_line='ignored'} | ConvertTo-Json | Set-Content (Join-Path (Split-Path $RequestPath) 'api.launch.json')
$batch = & $Native -Action query -RequestPath (Split-Path $RequestPath) | ConvertFrom-Json -AsHashtable
if (-not $batch.identity -or $batch.wrong -or $batch.ContainsKey('api.launch')) { throw 'Batch identity query failed' }
function Get-Process {
    $fake = [PSCustomObject]@{Id=$global:FixturePid; StartTime=$candidate.StartTime; HasExited=$false; SafeHandle=$null}
    $fake | Add-Member ScriptMethod Kill { throw 'fixture denied' }
    return $fake
}
try {
    $answer = & $Native -Action stop -RequestPath $RequestPath
    throw 'Stop claimed success while the worker was still alive'
} catch {
    if (-not $_.Exception.Message.Contains('无法停止本机进程')) { throw }
}
Remove-Item Function:Get-Process
$answer = & $Native -Action stop -RequestPath $RequestPath | ConvertFrom-Json
if ($answer.active) { throw 'Terminated process reported active' }
$answer = & $Native -Action stop -RequestPath $RequestPath | ConvertFrom-Json
if ($answer.active) { throw 'Second stop reported active' }
""",
                    encoding="utf-8",
                )
                result = subprocess.run(
                    [
                        "pwsh",
                        "-NoProfile",
                        "-File",
                        str(harness),
                        str(script),
                        str(child.pid),
                        str(root / "identity.json"),
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=30,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                child.wait(timeout=5)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)

    def test_real_native_lifecycle_and_recovery(self):
        from tests.integration.lifecycle_smoke import smoke

        result = smoke()
        self.assertEqual(result["schema_version"], 3)
        self.assertFalse(result["native_workspace"])


if __name__ == "__main__":
    unittest.main()
