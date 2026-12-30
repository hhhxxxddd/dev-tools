from __future__ import annotations

import copy
import json
import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from dev_tools.projects.config import parse_project, render_toml
from dev_tools.projects.execution import Executor
from dev_tools.projects.health import ready_path
from dev_tools.projects.hot_restart import (
    RestartDeferred,
    close_for_restart,
    handle_request,
    launch_command,
    request_path,
)
from dev_tools.projects.models import CommandSpec, ProjectError
from dev_tools.projects.monitoring import watch_loop
from dev_tools.projects.registry import write_json
from tests import test_project_engine as fixture
from tests import test_project_monitoring as monitoring


class HotRestartTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("dev_tools.projects.monitoring.git_snapshot", return_value={}))
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, DEV_TOOLS_STATE_ROOT=root))

    def project(self, platform):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        engine = fixture.EngineContractTests().fixture(root, platform)
        raw = copy.deepcopy(engine.spec.raw)
        raw["services"]["api"].update(command=["{artifact}", "--dev"], restart="never")
        raw["builds"]["api"].update(restart_artifact="target/app{exe}")
        (engine.binding.source / "dev-tools.toml").write_text(render_toml(raw), encoding="utf-8")
        (engine.binding.source / "A.java").write_text("first")
        engine._set_spec(parse_project(raw, platform))
        output = engine.binding.workspace / engine.spec.builds[0].restart_artifact

        def build(task):
            if task.name == "compile":
                output.parent.mkdir(exist_ok=True)
                header = b"MZ" if platform == "windows" else b"\x7fELF"
                output.write_bytes(header + (engine.binding.workspace / "A.java").read_bytes())
                output.chmod(0o755)

        engine.executor.on_task = build
        return engine

    def both(self):
        for platform in ("windows", "wsl"):
            with self.subTest(platform=platform):
                engine = self.project(platform)
                engine.start()
                engine.backend.events.clear()
                yield engine

    @staticmethod
    def close(engine, name, token):
        engine.backend.events.append("close:" + name)
        engine.backend.running.remove(name)

    @staticmethod
    def image(engine):
        command, path = launch_command(engine, engine.spec.services["api"])
        assert command.argv == (str(path), "--dev")
        return path

    def test_policy_is_explicit_and_validated(self):
        for platform in ("windows", "wsl"):
            engine = self.project(platform)
            policy = engine.spec.builds[0]
            self.assertTrue(policy.restart_on_change)
            self.assertEqual(
                policy.restart_artifact, "target/app.exe" if platform == "windows" else "target/app"
            )
            for key, value in (
                ("restart_artifact", "../app"),
                ("restart_artifact", "/app"),
                ("restart_artifact", True),
                ("restart_artifact", ""),
                ("restart_on_change", False),
                ("restart", "always"),
                ("command", ["cargo", "run"]),
                ("driver", "compose"),
            ):
                raw = copy.deepcopy(engine.spec.raw)
                raw["builds" if key.startswith("restart_") else "services"]["api"][key] = value
                with self.assertRaises(ProjectError):
                    parse_project(raw, platform)
            raw = copy.deepcopy(engine.spec.raw)
            del raw["builds"]["api"]["restart_artifact"]
            with self.assertRaises(ProjectError):
                parse_project(raw, platform)

    def test_bilingual_examples_parse_on_both_platforms(self):
        root = Path(__file__).resolve().parents[1] / "docs"
        examples = []
        for name in ("project-config.md", "project-config.en.md"):
            content = (root / name).read_text(encoding="utf-8")
            example = next(
                block.split("```")[0]
                for block in content.split("```toml")[1:]
                if "restart_artifact =" in block.split("```")[0]
            )
            examples.append(tomllib.loads(example))
            for platform in ("windows", "wsl"):
                self.assertTrue(parse_project(examples[-1], platform).builds[0].restart_on_change)
        self.assertEqual(*examples)

    def test_stopped_project_restages_a_missing_copy(self):
        for e in self.both():
            e.stop()
            self.image(e).unlink()
            self.assertEqual(e.plan().stale_builds, ("api",))
            e.start()
            self.assertTrue(self.image(e).is_file())

    def test_external_build_root_and_native_environment(self):
        for platform in ("windows", "wsl"):
            e = self.project(platform)
            raw = copy.deepcopy(e.spec.raw)
            raw["builds"]["api"]["restart_artifact"] = "{build_dir}/out/app{exe}"
            (e.binding.source / "dev-tools.toml").write_text(render_toml(raw))
            e._set_spec(parse_project(raw, platform))
            binding = e.binding
            self.assertFalse(e.plan().unresolved)
            self.assertFalse(binding.build_dir.exists())
            executor = Executor(e.spec, binding, e.backend)
            argv, _, env = executor.resolve(
                CommandSpec(
                    argv=("compiler", "{build_dir}", "{state_dir}", "{project_id}", "app{exe}")
                ),
                additions={"OUTPUT": "{build_dir}/out", "DEV_TOOLS_STATE_DIR": "spoofed"},
            )
            self.assertEqual(
                argv[1:],
                [
                    str(binding.build_dir),
                    str(binding.app_dir),
                    binding.project_id,
                    "app.exe" if platform == "windows" else "app",
                ],
            )
            self.assertEqual(Path(env["OUTPUT"]), binding.build_dir / "out")
            self.assertEqual(env["DEV_TOOLS_STATE_DIR"], str(binding.app_dir))
            self.assertEqual(env["DEV_TOOLS_PROJECT_ID"], binding.state.name)
            self.assertEqual(env["DEV_TOOLS_BUILD_DIR"], str(binding.build_dir))
            self.assertFalse(binding.build_dir.is_relative_to(binding.workspace))

            def compile_app(task, binding=binding, platform=platform):
                if task.name == "compile":
                    (binding.build_dir / "out").mkdir(exist_ok=True)
                    win = platform == "windows"
                    output = binding.build_dir / "out" / ("app.exe" if win else "app")
                    output.write_bytes(b"MZexe" if win else b"\x7fELFexe")
                    output.chmod(0o755)

            e.executor.on_task = compile_app
            e.start()
            self.assertTrue(self.image(e).read_bytes().endswith(b"exe"))
            self.assertTrue(binding.app_dir.is_dir())
            for path in ("{build_dir}", "{build_dir}/../evil", "x/{build_dir}/file"):
                raw["builds"]["api"]["restart_artifact"] = path
                with self.assertRaises(ProjectError):
                    parse_project(raw, platform)

    def test_readiness_requires_current_instance_and_generation(self):
        for platform in ("windows", "wsl"):
            e = self.project(platform)
            raw = copy.deepcopy(e.spec.raw)
            raw["services"]["api"]["health"] = {"ready_file": True}
            e._set_spec(parse_project(raw, platform))
            path = ready_path(e.binding, "api")
            worker = {"phase": "running", "instance": "new", "generation": "two"}
            self.assertFalse(e.service_status("api", worker=worker)["ready"])
            self.assertFalse(path.parent.exists())
            path.parent.mkdir(parents=True)
            for text in (
                "{",
                "{}",
                "x" * 4100,
                json.dumps({**worker, "instance": "old"}),
                json.dumps({**worker, "generation": "one"}),
            ):
                path.write_text(text)
                self.assertFalse(e.service_status("api", worker=worker)["ready"])
            path.write_text(json.dumps(worker))
            result = e.service_status("api", worker=worker)
            self.assertTrue(result["ready"])
            self.assertEqual(result["generation"], "two")
            self.assertEqual(result["instance"], "new")
            raw["services"]["api"]["health"]["ready_file"] = "yes"
            with self.assertRaisesRegex(ProjectError, "ready_file"):
                parse_project(raw, platform)

    def test_pause_coalesces_edits_and_keeps_manual_builds_fresh(self):
        for manual in (True, False):
            for e in self.both():

                def tick(iteration, e=e, manual=manual):
                    if iteration == 1:
                        e.pause_builds(True)
                        self.assertTrue(e.status()["build_paused"])
                        with self.assertRaisesRegex(ProjectError, "paused"):
                            e.rebuild(service="api", lock_timeout=0)
                        with self.assertRaisesRegex(ProjectError, "paused"):
                            e.maintain()
                    if 2 <= iteration <= 5:
                        for root in {e.binding.source, e.binding.workspace}:
                            (root / "A.java").write_text("v" + str(iteration))
                    if iteration == 10:
                        self.assertNotIn("task:compile", e.backend.events)
                        if manual:
                            e.rebuild(service="api")
                        e.pause_builds(False)
                        e.pause_builds(False)

                clock = monitoring.NativeMonitorTests().clock_stop(30, tick)
                with (
                    patch("dev_tools.projects.engine.close_for_restart", self.close),
                    patch(
                        "dev_tools.projects.monitoring.time.monotonic",
                        side_effect=lambda clock=clock: clock.now,
                    ),
                ):
                    watch_loop(e, clock)
                self.assertEqual(e.backend.events.count("task:compile"), 1)
                self.assertTrue(self.image(e).read_bytes().endswith(b"v5"))
                self.assertFalse(e.status()["build_paused"])
                e.pause_builds(True)
                e.stop()
                self.assertFalse(e.status()["build_paused"])
                with self.assertRaisesRegex(ProjectError, "start the project"):
                    e.pause_builds(False)

    def test_failed_dependent_cannot_force_stop_a_live_replacement(self):
        for e in self.both():
            e.backend.fail_start = "web"
            (e.binding.source / "A.java").write_text("second")
            with (
                patch("dev_tools.projects.engine.close_for_restart", self.close),
                self.assertRaisesRegex(ProjectError, "start failure"),
            ):
                e.rebuild(service="api", kind="source")
            self.assertIn("api", e.backend.running)
            self.assertNotIn("stop:api", e.backend.events)
            self.assertTrue(e.state()["recovery"]["deferred_inputs"])

    def test_user_close_during_build_does_not_reopen_a_standalone_app(self):
        for e in self.both():
            e.backend.running.discard("web")
            e.executor.mutate = lambda e=e: e.backend.running.discard("api")
            (e.binding.source / "A.java").write_text("second")
            e.rebuild(service="api", kind="source")
            self.assertNotIn("api", e.backend.running)
            self.assertNotIn("stop:api", e.backend.events)

    def test_two_slots_and_dependents_switch_only_after_build(self):
        for e in self.both():
            initial = self.image(e)
            self.assertTrue(initial.is_relative_to(e.binding.state))
            for kind in ("source", "resource", "structural", "branch"):
                old = self.image(e)
                old_bytes = old.read_bytes()
                e.backend.events.clear()
                if kind != "resource":
                    (e.binding.source / "A.java").write_text(kind)
                with patch("dev_tools.projects.engine.close_for_restart", self.close):
                    e.rebuild(service=None if kind == "branch" else "api", kind=kind)
                events = e.backend.events
                self.assertLess(events.index("task:compile"), events.index("close:api"))
                self.assertLess(events.index("close:api"), events.index("stop:web"))
                self.assertNotIn("stop:api", events)
                self.assertLess(events.index("start:api"), events.index("start:web"))
                self.assertNotEqual(old, self.image(e))
                self.assertEqual(old.read_bytes(), old_bytes)
                self.assertTrue(e.status()["ready"])
            self.assertEqual(self.image(e), initial)

    def test_failures_preserve_running_image_and_baseline(self):
        for e in self.both():
            baseline = e.state()["built_inputs"]
            old = self.image(e)
            (e.binding.source / "A.java").write_text("v2")
            build = e.executor.on_task
            for failure in ("compile", "missing", "corrupt", "race", "cancel"):

                def task(item, failure=failure, engine=e, build=build):
                    build(item)
                    path = engine.binding.workspace / engine.spec.builds[0].restart_artifact
                    if failure == "missing":
                        path.unlink()
                    elif failure == "corrupt":
                        path.write_bytes(b"bad")
                    elif failure == "race":
                        (engine.binding.source / "A.java").write_text("v3")
                    elif failure == "cancel":
                        engine.set_intent(running=False)

                e.executor.fail = failure
                e.executor.on_task = task
                with (
                    patch("dev_tools.projects.engine.close_for_restart") as close,
                    self.assertRaises(ProjectError),
                ):
                    e.rebuild(service="api", kind="source")
                close.assert_not_called()
                self.assertEqual(e.state()["built_inputs"], baseline)
                self.assertEqual(old, self.image(e))
                self.assertTrue(old.read_bytes().endswith(b"first"))
                self.assertFalse(any(v.startswith("stop:") for v in e.backend.events))
                self.assertEqual(e.state()["recovery"]["restore_workers"], [])

    def test_refusal_does_not_repeat_until_an_edit(self):
        for e in self.both():
            old = self.image(e)
            (e.binding.source / "A.java").write_text("second")
            with patch(
                "dev_tools.projects.engine.close_for_restart",
                side_effect=RestartDeferred("declined"),
            ) as close:
                with self.assertRaises(RestartDeferred):
                    e.rebuild(service="api", kind="source")
                clock = monitoring.NativeMonitorTests().clock_stop(50)
                with patch(
                    "dev_tools.projects.monitoring.time.monotonic",
                    side_effect=lambda clock=clock: clock.now,
                ):
                    watch_loop(e, clock)
                close.assert_called_once()
            self.assertEqual(old, self.image(e))
            self.assertIn("api", e.backend.running)
            self.assertIn("web", e.backend.running)
            (e.binding.source / "A.java").write_text("third")
            with patch("dev_tools.projects.engine.close_for_restart", self.close):
                e.rebuild(service="api", kind="source")
            self.assertTrue(self.image(e).read_bytes().endswith(b"third"))

    def test_launch_failure_returns_to_previous_image(self):
        for e in self.both():
            old = self.image(e)
            generation = e.state()["artifact_generations"]["api"]
            start = e.backend.start

            def launch(name, engine=e, old=old, start=start):
                if name == "api" and self.image(engine) != old:
                    raise ProjectError("candidate failed")
                start(name)

            (e.binding.source / "A.java").write_text("second")
            with (
                patch.object(e.backend, "start", launch),
                patch("dev_tools.projects.engine.close_for_restart", self.close),
                self.assertRaisesRegex(ProjectError, "candidate failed"),
            ):
                e.rebuild(service="api", kind="source")
            self.assertEqual(old, self.image(e))
            self.assertIn("api", e.backend.running)
            self.assertIn("web", e.backend.running)
            self.assertEqual(e.plan().stale_builds, ("api",))
            rollback = e.status()["recovery"]["rollback"]["api"]
            self.assertEqual(rollback["restored_generation"], generation)
            self.assertNotEqual(rollback["failed_generation"], generation)

    def test_manual_retry_consumes_the_pending_edit_only_once(self):
        for e in self.both():

            def save_or_retry(iteration, engine=e):
                if iteration == 1:
                    for root in {engine.binding.source, engine.binding.workspace}:
                        (root / "A.java").write_text("edited")
                if iteration == 12:
                    self.assertIn("deferred_inputs", engine.state()["recovery"])
                    engine.rebuild(service="api", kind="structural")

            calls = []

            def request(engine, name, token, calls=calls):
                calls.append(name)
                if len(calls) == 1:
                    raise RestartDeferred("declined")
                self.close(engine, name, token)

            clock = monitoring.NativeMonitorTests().clock_stop(50, save_or_retry)
            with (
                patch("dev_tools.projects.engine.close_for_restart", request),
                patch(
                    "dev_tools.projects.monitoring.time.monotonic",
                    side_effect=lambda clock=clock: clock.now,
                ),
                patch("builtins.print"),
            ):
                watch_loop(e, clock)
            self.assertEqual(calls, ["api", "api"])
            self.assertIsNone(e.state()["recovery"])

    def test_policy_removal_cannot_bypass_protection(self):
        for e in self.both():
            raw = copy.deepcopy(e.spec.raw)
            raw["services"]["api"]["command"] = ["ordinary"]
            del raw["builds"]["api"]["restart_artifact"]
            (e.binding.source / "dev-tools.toml").write_text(render_toml(raw))
            with self.assertRaisesRegex(ProjectError, "close api"):
                e.maintain()
            self.assertIn("api", e.backend.running)
            self.assertNotIn("stop:api", e.backend.events)
            e.stop()
            self.assertFalse(e.backend.running)

    def test_rejected_second_close_restores_first_window_on_original_generation(self):
        for platform in ("windows", "wsl"):
            e = self.project(platform)
            raw = copy.deepcopy(e.spec.raw)
            raw["services"]["web"].update(command=["{artifact}"], restart="never")
            raw["builds"]["web"] = dict(raw["builds"]["api"])
            (e.binding.source / "dev-tools.toml").write_text(render_toml(raw))
            e.start()
            before = e.state()
            e.backend.events.clear()

            def request(engine, name, token):
                if name == "api":
                    raise RestartDeferred("declined")
                self.close(engine, name, token)

            with (
                patch("dev_tools.projects.engine.close_for_restart", request),
                self.assertRaises(RestartDeferred),
            ):
                e.rebuild()
            self.assertIn("start:web", e.backend.events)
            self.assertNotIn("stop:api", e.backend.events)
            self.assertTrue({"api", "web"}.issubset(e.backend.running))
            self.assertEqual(e.state()["artifact_generations"], before["artifact_generations"])
            self.assertEqual(e.state()["recovery"]["restore_workers"], [])

    def test_stale_running_intent_without_monitor_cannot_acknowledge_pause(self):
        for e in self.both():
            e.backend.running.discard("__watch")
            with self.assertRaisesRegex(ProjectError, "start the project"):
                e.pause_builds(True)
            self.assertFalse(e.intent().get("build_paused"))

    def test_refusal_does_not_block_independent_changes_or_repeat_prompt(self):
        for platform in ("windows", "wsl"):
            e = self.project(platform)
            raw = copy.deepcopy(e.spec.raw)
            raw["services"]["web"].pop("depends_on")
            raw["tasks"]["other"] = {"command": ["fixture"], "role": "build"}
            raw["builds"]["api"]["watch"] = ["A.java"]
            raw["builds"]["web"] = {
                "watch": ["B.java"],
                "source_task": "other",
                "structural_task": "other",
                "resource_task": "other",
            }
            (e.binding.source / "dev-tools.toml").write_text(render_toml(raw))
            (e.binding.source / "B.java").write_text("first")
            e.start()
            e.backend.events.clear()

            def edit(iteration, engine=e):
                if iteration in (1, 12):
                    path = "A.java" if iteration == 1 else "B.java"
                    for root in {engine.binding.source, engine.binding.workspace}:
                        (root / path).write_text("second")

            clock = monitoring.NativeMonitorTests().clock_stop(60, edit)
            with (
                patch(
                    "dev_tools.projects.engine.close_for_restart",
                    side_effect=RestartDeferred("declined"),
                ) as close,
                patch(
                    "dev_tools.projects.monitoring.time.monotonic",
                    side_effect=lambda clock=clock: clock.now,
                ),
                patch("builtins.print"),
            ):
                watch_loop(e, clock)
            close.assert_called_once()
            self.assertEqual(e.backend.events.count("task:other"), 1)
            self.assertEqual(e.state()["recovery"]["service"], "api")

    def test_explicit_build_consumes_an_edit_before_the_monitor_fires(self):
        for e in self.both():
            (e.binding.source / "A.java").write_text("second")
            with patch("dev_tools.projects.engine.close_for_restart", self.close):
                e.rebuild(service="api")
                e.rebuild(service="api", kind="source", lock_timeout=0)
            self.assertEqual(e.backend.events.count("close:api"), 1)

    def test_expired_request_and_timeout_never_force_stop(self):
        for e in self.both():
            path = request_path(e.binding, "abc")
            write_json(path, {"pending": True, "deadline": 0})
            backend = Mock()
            handle_request(backend, Mock(), self.image(e), path)
            backend.request_close.assert_not_called()
            with (
                patch.object(
                    e.backend, "phase", return_value={"phase": "running", "instance": "abc"}
                ),
                self.assertRaises(RestartDeferred),
            ):
                close_for_restart(e, "api", e.intent()["token"], timeout=0)
            self.assertFalse(path.exists())
            self.assertIn("api", e.backend.running)
