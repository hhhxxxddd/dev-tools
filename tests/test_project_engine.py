from __future__ import annotations

import copy
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dev_tools.projects.config import parse_project, render_toml
from dev_tools.projects.engine import ProjectEngine
from dev_tools.projects.models import ProjectBinding, ProjectError
from dev_tools.projects.planning import fingerprint
from dev_tools.runtimes.platforms.base import Backend, PlatformRequirements


class FakeBackend(Backend):
    def __init__(self, binding):
        super().__init__(binding)
        self.running = set()
        self.events = []
        self.unresolved = ()
        self.fail_start = ""

    def known_workers(self):
        return tuple(sorted(self.running))

    def phase(self, worker):
        return {"phase": "running" if worker in self.running else "stopped"}

    def active(self, worker):
        return worker in self.running

    def start(self, worker):
        self.events.append("start:" + worker)
        if worker == self.fail_start:
            raise ProjectError("start failure")
        self.running.add(worker)

    def stop(self, worker):
        self.events.append("stop:" + worker)
        self.running.discard(worker)

    def requirements(self, spec):
        return PlatformRequirements(unresolved=self.unresolved)

    def install_requirements(self, requirements):
        self.events.append("requirements")

    def sync(self, spec):
        self.events.append("sync")
        if self.binding.source != self.binding.workspace:
            shutil.copytree(self.binding.source, self.binding.workspace, dirs_exist_ok=True)


class FakeExecutor:
    def __init__(self, backend):
        self.backend = backend
        self.binding = backend.binding
        self.fail = ""
        self.mutate = None
        self.on_task = None

    def run(self, argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")

    def task(self, task):
        self.backend.events.append("task:" + task.name)
        if self.mutate:
            self.mutate()
        if self.on_task:
            self.on_task(task)
        if task.name == self.fail:
            raise ProjectError("task failure")


class EngineContractTests(unittest.TestCase):
    def fixture(self, root, environment):
        root = root.resolve()
        raw = {
            "schema": 1,
            "name": "demo",
            "toolchain": "system",
            "rebuild_on_branch": False,
            "tasks": {
                "install": {"command": ["fixture"]},
                "compile": {"command": ["fixture"], "role": "build"},
            },
            "services": {
                "web": {"command": ["fixture"], "depends_on": ["api"]},
                "api": {"command": ["fixture"]},
            },
            "builds": {
                "api": {
                    "watch": ["."],
                    "source_task": "compile",
                    "resource_task": "compile",
                    "structural_task": "compile",
                }
            },
        }
        source = root / "source"
        source.mkdir()
        (source / "dev-tools.toml").write_text(render_toml(raw), encoding="utf-8")
        workspace = source if environment == "windows" else root / "native"
        binding = ProjectBinding("demo", environment, source, workspace, root / "state")
        backend = FakeBackend(binding)
        executor = FakeExecutor(backend)
        return ProjectEngine(parse_project(raw, environment), binding, backend, executor=executor)

    def both(self):
        for environment in ("windows", "wsl"):
            temporary = tempfile.TemporaryDirectory(prefix=environment + "-")
            self.addCleanup(temporary.cleanup)
            yield self.fixture(Path(temporary.name), environment)

    def test_branch_rechecks_listeners_after_sync_before_install(self):
        for engine in self.both():
            backend = engine.backend

            def conflicts(spec, names, backend=backend):
                if "sync" in backend.events and "api" in names:
                    return {"api": (8080, 1234)}
                return {}

            with (
                patch.object(backend, "port_conflicts", side_effect=conflicts),
                self.assertRaisesRegex(ProjectError, "1234"),
            ):
                engine.rebuild(kind="branch")
            self.assertEqual(backend.events, ["sync"])

    def test_preparation_port_checks_follow_shared_task_ownership(self):
        from dataclasses import replace

        from dev_tools.projects.impact import preparation_services

        for engine in self.both():
            plan = engine.plan()
            spec = plan.spec
            spec.tasks["install"] = replace(spec.tasks["install"], workdir="ui")
            spec.services["web"] = replace(
                spec.services["web"], workdir="ui/client", required=False
            )
            spec.services["api"] = replace(spec.services["api"], workdir="server")
            plan = replace(plan, pending_tasks=("install",))
            self.assertEqual(preparation_services(plan), ("web",))
            self.assertEqual(preparation_services(plan, affected={"api"}), ())
            self.assertEqual(preparation_services(replace(plan, pending_tasks=())), ())

    def test_prepare_start_stop_and_status_have_one_contract(self):
        for engine in self.both():
            engine.prepare()
            self.assertEqual(
                engine.backend.events, ["requirements", "sync", "task:install", "task:compile"]
            )
            engine.backend.events.clear()
            with patch("dev_tools.projects.monitoring.git_snapshot", return_value={}):
                engine.start(("web",))
            starts = [item for item in engine.backend.events if item.startswith("start:")]
            self.assertEqual(starts[:2], ["start:api", "start:web"])
            self.assertTrue(engine.status()["ready"])
            self.assertIsNone(engine.status()["healthy"])
            engine.backend.events.clear()
            engine.stop()
            stops = [item for item in engine.backend.events if item.startswith("stop:")]
            self.assertLess(stops.index("stop:web"), stops.index("stop:api"))
            self.assertFalse(engine.status()["ready"])

    def test_failed_start_rolls_back_and_requires_recovery(self):
        for engine in self.both():
            engine.prepare()
            engine.backend.fail_start = "web"
            with (
                patch("dev_tools.projects.monitoring.git_snapshot", return_value={}),
                self.assertRaises(ProjectError),
            ):
                engine.start()
            self.assertFalse(engine.backend.running)
            self.assertEqual(engine.state()["recovery"]["operation"], "start")

    def test_stop_cancels_health_wait_before_timeout_and_rolls_back_started_workers(self):
        for engine in self.both():
            raw = copy.deepcopy(engine.spec.raw)
            raw["services"]["api"]["health"] = {"timeout": 60}
            (engine.binding.source / "dev-tools.toml").write_text(
                render_toml(raw), encoding="utf-8"
            )

            def not_ready(name, engine=engine):
                engine.set_intent(running=False)
                return {"phase": "running", "ready": False}

            with (
                patch.object(engine, "service_status", side_effect=not_ready) as probe,
                patch("dev_tools.projects.engine.time.sleep"),
                self.assertRaisesRegex(ProjectError, "stopped during maintenance"),
            ):
                engine.start(("api",))
            self.assertEqual(probe.call_count, 1)
            self.assertFalse(engine.backend.running)
            self.assertFalse(engine.intent()["running"])

    def test_interrupted_start_rolls_back_new_workers_and_retains_recovery(self):
        for engine in self.both():
            engine.prepare()
            start = engine.backend.start

            def interrupted(worker, start=start):
                start(worker)
                raise KeyboardInterrupt

            with (
                patch.object(engine.backend, "start", side_effect=interrupted),
                self.assertRaises(KeyboardInterrupt),
            ):
                engine.start(("api",))
            self.assertFalse(engine.backend.running)
            self.assertEqual(engine.state()["recovery"]["operation"], "start")

    def test_prepare_after_failed_first_start_restores_services_and_monitors(self):
        for engine in self.both():
            engine.backend.fail_start = "web"
            with self.assertRaises(ProjectError):
                engine.start()
            engine.backend.fail_start = ""
            engine.prepare()
            expected = {"api", "web", "__watch"}
            if engine.binding.environment == "wsl":
                expected.add("__sync")
            self.assertEqual(engine.backend.running, expected)
            self.assertTrue(engine.status()["ready"])

    def test_slow_initial_monitor_snapshot_does_not_roll_back_ready_services(self):
        for engine in self.both():
            clock = {"time": 0.0}
            original_phase = engine.backend.phase

            def phase(worker, clock=clock, original_phase=original_phase):
                if worker == "__watch" and clock["time"] < 45:
                    return {"phase": "starting"}
                return original_phase(worker)

            with (
                patch.object(engine.backend, "phase", side_effect=phase),
                patch(
                    "dev_tools.projects.engine.time.monotonic",
                    side_effect=lambda clock=clock: clock["time"],
                ),
                patch(
                    "dev_tools.projects.engine.time.sleep",
                    side_effect=lambda _, clock=clock: clock.update(time=clock["time"] + 10),
                ),
            ):
                engine._start(("api",), infrastructure=True)
            self.assertGreaterEqual(clock["time"], 45)
            self.assertTrue({"api", "__watch"} <= engine.backend.running)
            self.assertIsNone(engine.state().get("recovery"))

    def test_stop_cancels_a_monitor_that_is_still_initializing(self):
        for engine in self.both():
            original_phase = engine.backend.phase
            with (
                patch.object(
                    engine.backend,
                    "phase",
                    side_effect=lambda worker, original_phase=original_phase: (
                        {"phase": "starting"} if worker == "__watch" else original_phase(worker)
                    ),
                ),
                patch(
                    "dev_tools.projects.engine.time.sleep",
                    side_effect=lambda _, engine=engine: engine.set_intent(running=False),
                ),
                self.assertRaisesRegex(ProjectError, "project stopped during maintenance"),
            ):
                engine.start()
            self.assertFalse(engine.backend.running)
            self.assertFalse(engine.intent()["running"])

    def test_monitor_startup_remains_bounded_and_rolls_back_on_timeout(self):
        for engine in self.both():
            clock = {"time": 0.0}
            original_phase = engine.backend.phase

            def phase(worker, original_phase=original_phase):
                return {"phase": "starting"} if worker == "__watch" else original_phase(worker)

            with (
                patch.object(engine.backend, "phase", side_effect=phase),
                patch(
                    "dev_tools.projects.engine.time.monotonic",
                    side_effect=lambda clock=clock: clock["time"],
                ),
                patch(
                    "dev_tools.projects.engine.time.sleep",
                    side_effect=lambda _, clock=clock: clock.update(time=clock["time"] + 10),
                ),
                self.assertRaisesRegex(ProjectError, "monitor __watch failed to start"),
            ):
                engine._start(("api",), infrastructure=True)
            self.assertFalse(engine.backend.running)
            self.assertEqual(engine.state()["recovery"]["restore_workers"], ["api"])

    def test_runtime_change_cannot_be_committed_as_prepared_by_build(self):
        for engine in self.both():
            raw = copy.deepcopy(engine.spec.raw)
            raw["toolchain"] = "mise"
            self.change_configuration(engine, raw)
            mise = engine.binding.source / "mise.toml"
            mise.write_text('[tools]\nnode = "22.0.0"\n')
            with patch("dev_tools.projects.planning.shutil.which", return_value="mise"):
                engine.prepare()
                before = engine.state()["prepared_revision"]
                mise.write_text('[tools]\nnode = "24.0.0"\n')
                with self.assertRaises(ProjectError):
                    engine.rebuild()
                self.assertEqual(engine.state()["prepared_revision"], before)
                self.assertFalse(engine.status()["prepared"])
                calls = []
                engine.executor.run = lambda argv, calls=calls, **kwargs: (
                    calls.append(argv) or subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                )
                with patch("dev_tools.projects.monitoring.git_snapshot", return_value={}):
                    engine.start()
                self.assertTrue(any("node@24.0.0" in argv for argv in calls))
                self.assertTrue(engine.status()["ready"])

    def test_service_configuration_change_does_not_run_preparation_tasks(self):
        for engine in self.both():
            engine.start()
            raw = copy.deepcopy(engine.spec.raw)
            raw["services"]["api"]["command"] = ["fixture", "--log-level", "debug"]
            self.change_configuration(engine, raw)
            engine.backend.events.clear()
            engine.maintain()
            self.assertFalse(any(event.startswith("task:") for event in engine.backend.events))
            self.assertTrue(engine.status()["ready"])

    def test_status_uses_one_inventory_when_workers_are_being_created(self):
        for engine in self.both():
            engine.start()
            with patch.object(
                engine.backend, "known_workers", side_effect=[("__watch",), ("__new",)]
            ) as inventory:
                status = engine.status()
            self.assertEqual(set(status["workers"]), {"__watch"})
            inventory.assert_called_once()

    def test_unresolved_plan_does_not_stop_or_install(self):
        for engine in self.both():
            engine.backend.running.add("api")
            engine.backend.unresolved = ("missing lockfile",)
            with self.assertRaises(ProjectError):
                engine.prepare()
            self.assertEqual(engine.backend.running, {"api"})
            self.assertEqual(engine.backend.events, [])

    def test_failed_prepare_preserves_restore_set_and_retry_restores_it(self):
        for engine in self.both():
            engine.backend.running.update({"api", "web", "__watch"})
            engine.executor.fail = "install"
            with self.assertRaises(ProjectError):
                engine.prepare()
            self.assertFalse(engine.backend.running)
            self.assertEqual(
                set(engine.state()["recovery"]["restore_workers"]), {"api", "web", "__watch"}
            )
            engine.executor.fail = ""
            engine.prepare()
            self.assertTrue({"api", "web", "__watch"} <= engine.backend.running)
            self.assertIsNone(engine.state()["recovery"])

    def test_explicit_stop_cancels_pending_restore_intent(self):
        for engine in self.both():
            engine.backend.running.update({"api", "web"})
            engine.executor.fail = "install"
            with self.assertRaises(ProjectError):
                engine.prepare()
            engine.stop()
            engine.executor.fail = ""
            engine.prepare()
            self.assertFalse(engine.backend.running)

    def test_resource_build_quiesces_dependents_and_retry_restores_them(self):
        for engine in self.both():
            engine.backend.running.update({"api", "web", "__watch"})
            engine.executor.fail = "compile"
            with self.assertRaises(ProjectError):
                engine.rebuild(service="api", kind="resource")
            self.assertEqual(engine.backend.running, {"__watch"})
            self.assertEqual(engine.state()["recovery"]["restore_workers"], ["api", "web"])
            engine.executor.fail = ""
            engine.rebuild(service="api", kind="resource")
            self.assertEqual(engine.backend.running, {"api", "web", "__watch"})

    def test_source_build_keeps_services_running_and_does_not_install_runtimes(self):
        for engine in self.both():
            engine.backend.running.update({"api", "web"})
            engine.rebuild(service="api", kind="source")
            self.assertEqual(engine.backend.running, {"api", "web"})
            self.assertEqual(engine.backend.events, ["sync", "task:compile"])

    def test_build_kinds_without_service_use_matching_tasks_and_share_dependencies(self):
        for kind in ("source", "resource", "structural", "branch"):
            for engine in self.both():
                with self.subTest(kind=kind, environment=engine.binding.environment):
                    raw = copy.deepcopy(engine.spec.raw)
                    raw["tasks"] = {
                        "install": {"command": ["fixture"]},
                        "generate": {"command": ["fixture"], "role": "build"},
                    }
                    raw["builds"] = {}
                    for service in ("api", "web"):
                        raw["builds"][service] = {"watch": ["."]}
                        for task_kind in ("source", "resource", "structural"):
                            name = f"{task_kind}-{service}"
                            raw["tasks"][name] = {
                                "command": ["fixture"],
                                "role": "build",
                                "depends_on": ["generate"],
                            }
                            raw["builds"][service][f"{task_kind}_task"] = name
                    engine.spec = parse_project(raw, engine.binding.environment)
                    (engine.binding.source / "dev-tools.toml").write_text(
                        render_toml(raw), encoding="utf-8"
                    )
                    engine.backend.running.update({"api", "web", "__watch"})
                    engine.rebuild(kind=kind)
                    task_kind = "structural" if kind == "branch" else kind
                    expected = ["task:install"] if kind == "branch" else []
                    expected.extend(
                        ["task:generate", f"task:{task_kind}-api", f"task:{task_kind}-web"]
                    )
                    self.assertEqual(
                        [item for item in engine.backend.events if item.startswith("task:")],
                        expected,
                    )
                    stops = [item for item in engine.backend.events if item.startswith("stop:")]
                    self.assertEqual(stops, [] if kind == "source" else ["stop:web", "stop:api"])
                    self.assertEqual(engine.backend.running, {"api", "web", "__watch"})
                    self.assertNotIn("requirements", engine.backend.events)

    def test_source_and_resource_builds_do_not_rebuild_compose_images(self):
        for engine in self.both():
            raw = copy.deepcopy(engine.spec.raw)
            raw["services"]["stack"] = {"driver": "compose"}
            engine.spec = parse_project(raw, engine.binding.environment)
            (engine.binding.source / "dev-tools.toml").write_text(
                render_toml(raw), encoding="utf-8"
            )
            (engine.binding.source / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
            with patch("dev_tools.projects.engine.run_compose") as compose:
                for kind in ("source", "resource", "structural", "branch"):
                    engine.rebuild(kind=kind)
                self.assertEqual(
                    [call.args[2:] for call in compose.call_args_list], [("build",), ("build",)]
                )

    def test_single_service_default_build_runs_only_its_structural_task(self):
        for engine in self.both():
            engine.backend.running.update({"api", "web", "__watch"})
            engine.rebuild(service="api")
            self.assertEqual(
                [item for item in engine.backend.events if item.startswith("task:")],
                ["task:compile"],
            )
            self.assertEqual(engine.backend.running, {"api", "web", "__watch"})

    def partial_builds(self):
        for service in (None, "api"):
            for kind in ("source", "resource", "structural"):
                yield service, kind
        yield "api", "branch"

    def test_partial_builds_do_not_prepare_unprepared_projects(self):
        for service, kind in self.partial_builds():
            for engine in self.both():
                with self.subTest(
                    service=service, kind=kind, environment=engine.binding.environment
                ):
                    engine.rebuild(service=service, kind=kind)
                    self.assertFalse(engine.status()["prepared"])
                    self.assertIsNone(engine.state().get("prepared_revision"))
                    self.assertIsNone(engine.state()["recovery"])
                    engine.start()
                    self.assertIn("task:install", engine.backend.events)
                    self.assertTrue(engine.status()["ready"])
                    revision = engine.state()["prepared_revision"]
                    engine.rebuild(service=service, kind=kind)
                    self.assertEqual(engine.state()["prepared_revision"], revision)
                    self.assertTrue(engine.status()["prepared"])

    def test_partial_builds_preserve_stale_preparation_until_start(self):
        for service, kind in self.partial_builds():
            for engine in self.both():
                with self.subTest(
                    service=service, kind=kind, environment=engine.binding.environment
                ):
                    lockfile = engine.binding.source / "package-lock.json"
                    lockfile.write_text('{"lockfileVersion": 3, "packages": {}}', encoding="utf-8")
                    engine.prepare()
                    revision = engine.state()["prepared_revision"]
                    engine.backend.running.update({"api", "web", "__watch"})
                    lockfile.write_text(
                        '{"lockfileVersion": 3, "packages": {"node_modules/new": {}}}',
                        encoding="utf-8",
                    )
                    self.assertNotEqual(revision, fingerprint(engine.binding))
                    engine.backend.events.clear()
                    engine.rebuild(service=service, kind=kind)
                    self.assertEqual(engine.state()["prepared_revision"], revision)
                    self.assertFalse(engine.status()["prepared"])
                    self.assertIsNone(engine.state()["recovery"])
                    self.assertEqual(engine.backend.running, {"api", "web", "__watch"})
                    self.assertEqual(
                        [event for event in engine.backend.events if event.startswith("task:")],
                        ["task:compile"],
                    )
                    engine.start()
                    self.assertIn("task:install", engine.backend.events)
                    self.assertEqual(
                        engine.state()["prepared_revision"], fingerprint(engine.binding)
                    )
                    self.assertTrue(engine.status()["ready"])

    def test_branch_build_refreshes_preparation_after_running_prepare_tasks(self):
        for engine in self.both():
            lockfile = engine.binding.source / "package-lock.json"
            lockfile.write_text('{"lockfileVersion": 3, "packages": {}}', encoding="utf-8")
            engine.prepare()
            revision = engine.state()["prepared_revision"]
            lockfile.write_text(
                '{"lockfileVersion": 3, "packages": {"node_modules/new": {}}}', encoding="utf-8"
            )
            engine.backend.events.clear()
            engine.rebuild(kind="branch")
            self.assertEqual(
                [event for event in engine.backend.events if event.startswith("task:")],
                ["task:install", "task:compile"],
            )
            self.assertNotEqual(engine.state()["prepared_revision"], revision)
            self.assertEqual(engine.state()["prepared_revision"], fingerprint(engine.binding))
            self.assertTrue(engine.status()["prepared"])
            with patch("dev_tools.projects.monitoring.git_snapshot", return_value={}):
                engine.start()
            self.assertTrue(engine.status()["ready"])

    def add_service_dependencies(self, engine):
        raw = copy.deepcopy(engine.spec.raw)
        raw["services"].update(
            cache={"command": ["fixture"]},
            db={"command": ["fixture"], "depends_on": ["cache"]},
            idle={"command": ["fixture"]},
        )
        raw["services"]["api"]["depends_on"] = ["db"]
        engine.spec = parse_project(raw, engine.binding.environment)
        (engine.binding.source / "dev-tools.toml").write_text(render_toml(raw), encoding="utf-8")

    def test_prepare_restores_new_transitive_dependencies_before_active_services(self):
        for engine in self.both():
            engine.prepare()
            engine.backend.running.update({"api", "web", "__watch"})
            self.add_service_dependencies(engine)
            engine.backend.events.clear()
            engine.prepare()
            starts = [item for item in engine.backend.events if item.startswith("start:")]
            self.assertEqual(starts[:4], ["start:cache", "start:db", "start:api", "start:web"])
            self.assertNotIn("idle", engine.backend.running)
            self.assertTrue({"cache", "db", "api", "web", "__watch"} <= engine.backend.running)
            self.assertIsNone(engine.state()["recovery"])

    def test_failed_new_dependency_preserves_prepare_recovery_and_retry_restores_it(self):
        for engine in self.both():
            engine.prepare()
            engine.backend.running.update({"api", "web", "__watch"})
            self.add_service_dependencies(engine)
            engine.backend.fail_start = "db"
            with self.assertRaises(ProjectError):
                engine.prepare()
            self.assertFalse(engine.backend.running)
            self.assertEqual(
                set(engine.state()["recovery"]["restore_workers"]), {"api", "web", "__watch"}
            )
            engine.backend.fail_start = ""
            engine.prepare()
            self.assertTrue({"cache", "db", "api", "web", "__watch"} <= engine.backend.running)
            self.assertNotIn("idle", engine.backend.running)
            self.assertIsNone(engine.state()["recovery"])

    def test_changed_manifest_rejects_old_plan_but_start_automatically_prepares(self):
        for engine in self.both():
            engine.prepare()
            plan = engine.plan()
            (engine.binding.source / "package-lock.json").write_text("{}")
            with self.assertRaises(ProjectError):
                engine.prepare(plan)
            self.assertFalse(engine.backend.running)
            engine.start()
            self.assertTrue(engine.status()["ready"])

    def change_configuration(self, engine, raw):
        (engine.binding.source / "dev-tools.toml").write_text(render_toml(raw), encoding="utf-8")

    def test_maintenance_reloads_services_and_preserves_coordinator(self):
        for engine in self.both():
            engine.start()
            engine.backend.events.clear()
            raw = copy.deepcopy(engine.spec.raw)
            raw["services"].pop("web")
            raw["services"]["added"] = {"command": ["fixture"], "depends_on": ["api"]}
            self.change_configuration(engine, raw)
            engine.maintain()
            self.assertEqual(
                engine.backend.running,
                {"api", "added", "__watch"}
                | ({"__sync"} if engine.binding.environment == "wsl" else set()),
            )
            self.assertNotIn("stop:__watch", engine.backend.events)
            self.assertLess(
                engine.backend.events.index("start:api"), engine.backend.events.index("start:added")
            )
            self.assertTrue(engine.status()["ready"])

    def test_selected_start_does_not_activate_new_unrelated_services(self):
        for engine in self.both():
            engine.start(("api",))
            raw = copy.deepcopy(engine.spec.raw)
            raw["services"]["idle"] = {"command": ["fixture"]}
            self.change_configuration(engine, raw)
            engine.maintain()
            self.assertNotIn("web", engine.backend.running)
            self.assertNotIn("idle", engine.backend.running)
            self.assertIn("api", engine.backend.running)

    def test_failed_automatic_preparation_keeps_watch_and_restores_on_retry(self):
        for engine in self.both():
            engine.start()
            (engine.binding.source / "package-lock.json").write_text("{}")
            engine.executor.fail = "install"
            with self.assertRaises(ProjectError):
                engine.maintain()
            self.assertEqual(engine.backend.running, {"__watch"})
            engine.executor.fail = ""
            engine.maintain()
            self.assertTrue(engine.status()["ready"])

    def test_stop_intent_during_task_prevents_restore(self):
        for engine in self.both():
            engine.start()
            (engine.binding.source / "package-lock.json").write_text('{"lockfileVersion":3}')
            engine.executor.mutate = lambda engine=engine: engine.set_intent(running=False)
            with self.assertRaises(ProjectError):
                engine.maintain()
            self.assertFalse({"api", "web"}.intersection(engine.backend.running))
            engine.executor.mutate = None
            engine.stop()
            engine.maintain()
            self.assertFalse(engine.backend.running)
            engine.start(("api",))
            self.assertIn("api", engine.backend.running)

    def test_stop_during_start_planning_cannot_be_overwritten(self):
        for engine in self.both():
            plan = engine.plan()

            def stopped_plan(engine=engine, plan=plan):
                engine.set_intent(running=False)
                return plan

            with (
                patch.object(engine, "plan", side_effect=stopped_plan),
                self.assertRaises(ProjectError),
            ):
                engine.start()
            self.assertFalse(engine.intent()["running"])
            self.assertFalse(engine.backend.events)

    def test_invalid_configuration_does_not_quiesce_running_services(self):
        for engine in self.both():
            engine.start()
            (engine.binding.source / "dev-tools.toml").write_text("[broken")
            engine.backend.events.clear()
            with self.assertRaises(ValueError):
                engine.maintain()
            self.assertTrue({"api", "web", "__watch"} <= engine.backend.running)
            self.assertEqual(engine.backend.events, [])

    def test_lock_resolution_copies_back_only_validated_locks_and_follows_declarations(self):
        for engine in self.both():
            raw = copy.deepcopy(engine.spec.raw)
            raw["tasks"]["install"] = {"command": ["npm", "ci"], "manager": "npm"}
            self.change_configuration(engine, raw)
            manifest = engine.binding.source / "package.json"
            manifest.write_text('{"name":"fixture","version":"1.0.0"}')

            def resolve(task, engine=engine):
                if task.name == "resolve-install":
                    (engine.binding.workspace / "package-lock.json").write_text(
                        '{"lockfileVersion":3}'
                    )

            engine.executor.on_task = resolve
            with patch("dev_tools.projects.planning.shutil.which", return_value="npm"):
                plan = engine.plan()
                self.assertEqual([task.name for task in plan.resolution_tasks], ["resolve-install"])
                self.assertFalse((engine.binding.source / "package-lock.json").exists())
                engine.start()
                self.assertEqual(
                    (engine.binding.source / "package-lock.json").read_text(),
                    '{"lockfileVersion":3}',
                )
                self.assertFalse(engine.plan().resolution_tasks)
                (engine.binding.source / "package-lock.json").write_text(
                    '{"lockfileVersion":3,"changed":true}'
                )
                self.assertFalse(engine.plan().resolution_tasks)
                engine.maintain()
                manifest.write_text('{"name":"fixture","version":"2.0.0"}')
                self.assertTrue(engine.plan().resolution_tasks)
                engine.maintain()
                self.assertTrue(engine.status()["ready"])

    def test_resolver_rejects_manifest_mutation_before_accepting_locks(self):
        for engine in self.both():
            raw = copy.deepcopy(engine.spec.raw)
            raw["tasks"]["install"] = {"command": ["npm", "ci"], "manager": "npm"}
            self.change_configuration(engine, raw)
            (engine.binding.source / "package.json").write_text('{"name":"fixture"}')

            def mutate(task, engine=engine):
                if task.name == "resolve-install":
                    (engine.binding.workspace / "package.json").write_text('{"name":"changed"}')
                    (engine.binding.workspace / "package-lock.json").write_text("{}")

            engine.executor.on_task = mutate
            with (
                patch("dev_tools.projects.planning.shutil.which", return_value="npm"),
                self.assertRaises(ProjectError),
            ):
                engine.start()
                self.assertFalse(engine.state().get("prepared_revision"))
                if engine.binding.environment == "wsl":
                    self.assertFalse((engine.binding.source / "package-lock.json").exists())

    def test_wsl_resolution_does_not_overwrite_concurrent_source_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            engine = self.fixture(Path(temporary), "wsl")
            raw = copy.deepcopy(engine.spec.raw)
            raw["tasks"]["install"] = {"command": ["npm", "ci"], "manager": "npm"}
            self.change_configuration(engine, raw)
            source_lock = engine.binding.source / "package-lock.json"

            def concurrent_edit(task):
                if task.name == "resolve-install":
                    (engine.binding.workspace / "package-lock.json").write_text("{}")
                    source_lock.write_text('{"user":"edit"}')

            engine.executor.on_task = concurrent_edit
            with (
                patch("dev_tools.projects.planning.shutil.which", return_value="npm"),
                self.assertRaises(ProjectError),
            ):
                engine.start()
            self.assertEqual(source_lock.read_text(), '{"user":"edit"}')

    def test_task_cannot_commit_a_changed_declaration_as_prepared(self):
        for engine in self.both():
            engine.executor.mutate = lambda engine=engine: (
                engine.binding.source / "package-lock.json"
            ).write_text("{}")
            with self.assertRaises(ProjectError):
                engine.prepare()
            self.assertNotEqual(
                engine.state().get("prepared_revision"), fingerprint(engine.binding)
            )
