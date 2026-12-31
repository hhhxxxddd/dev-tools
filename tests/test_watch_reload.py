"""Watch-only adoption uses the same monitor, locks and state on both backends."""

import contextlib
import copy
import io
import os
import tempfile
import unittest
from unittest.mock import patch

from dev_tools.projects.config import load_project, render_toml
from dev_tools.projects.impact import watch_only_change
from dev_tools.projects.monitoring import watch_loop
from tests import test_hot_restart, test_project_monitoring


class WatchReloadTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("dev_tools.projects.monitoring.git_snapshot", return_value={}))
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, DEV_TOOLS_STATE_ROOT=temp))

    def projects(self):
        for platform in ("windows", "wsl"):
            engine = test_hot_restart.HotRestartTests.project(self, platform)
            root = engine.binding.source
            (root / "assets").mkdir()
            (root / "assets/icon.svg").write_text("original")
            (root / "removed.java").write_text("original")
            engine.start()
            engine.backend.events.clear()
            yield engine

    @staticmethod
    def change(engine):
        raw = copy.deepcopy(engine.spec.raw)
        raw["builds"]["api"].update(
            watch=["A.java", "assets"],
            extensions=[".java", ".svg"],
            resources=[".svg"],
            structural=["assets/*.schema"],
        )
        (engine.binding.source / "dev-tools.toml").write_text(render_toml(raw), encoding="utf-8")
        return raw

    def monitor(self, engine, on_wait=lambda n: None, iterations=14):
        clock = test_project_monitoring.NativeMonitorTests.clock_stop(self, iterations, on_wait)
        with (
            patch("dev_tools.projects.monitoring.time.monotonic", side_effect=lambda: clock.now),
            patch(
                "dev_tools.projects.engine.close_for_restart",
                test_hot_restart.HotRestartTests.close,
            ),
        ):
            watch_loop(engine, clock)

    def assert_untouched(self, engine, before):
        after = engine.state()
        for key in ("built_inputs", "artifact_slots", "artifact_generations", "last_started_at"):
            self.assertEqual(before[key], after[key])
        self.assertIsNone(after.get("maintenance_error"))
        self.assertTrue(engine.status()["ready"])
        self.assertEqual(set(engine.backend.events) - {"sync"}, set())

    def test_pending_replacement_worker_reloads_without_closing_or_certifying_a_build(self):
        for e in self.projects():
            before = e.state()
            raw = self.change(e)
            e.save(
                maintenance_error={
                    "source": "close {name} before project preparation",
                    "parameters": {"name": "api"},
                }
            )
            e._set_spec(load_project(e.binding.source, e.binding.environment))
            self.assertFalse(e.status()["prepared"])
            with patch.object(e, "plan", side_effect=AssertionError("must not prepare")):
                self.monitor(e)
                self.assertEqual(e.spec.raw, raw)
                self.assertEqual(e.state()["last_project"], raw)
                self.assertIs(e.executor.spec, e.spec)
                self.assert_untouched(e, before)
                # Restart only the monitor. No idle restart or recompile.
                self.monitor(e)
                self.assert_untouched(e, before)
            self.assertEqual(e.plan().stale_builds, ("api",))
            self.assertIn("api", e.state()["watch_inputs"])

    def test_only_new_inputs_trigger_and_merge_once(self):
        for e in self.projects():
            before = e.state()

            def edits(n, e=e, before=before):
                if n == 1:
                    self.change(e)
                    (e.binding.source / "removed.java").write_text("no longer watched")
                if n == 7:
                    self.assert_untouched(e, before)
                    (e.binding.source / "assets/icon.svg").write_text("modified")
                if n == 8:
                    (e.binding.source / "assets/new.schema").write_text("structural")
                if n in (7, 8) and e.binding.environment == "wsl":
                    e.backend.sync(e.spec)

            self.monitor(e, edits, 18)
            self.assertEqual(e.backend.events.count("task:compile"), 1)
            self.assertEqual(e.backend.events.count("close:api"), 1)
            self.assertEqual(e.plan().stale_builds, ())
            self.assertNotIn("api", e.state()["watch_inputs"])

    def test_retained_edit_and_new_file_change_during_settling_are_not_lost(self):
        for edit in ("A.java", "assets/icon.svg", "assets/added.svg"):
            for e in self.projects():

                def edits(n, e=e, edit=edit):
                    if n == 1:
                        self.change(e)
                    if n == 2:
                        (e.binding.source / edit).write_text("new input")

                self.monitor(e, edits, 16)
                self.assertEqual(e.backend.events.count("task:compile"), 1, edit)
                self.assertEqual(e.backend.events.count("close:api"), 1, edit)
                self.assertEqual(e.plan().stale_builds, ())

    def test_invalid_save_then_repair_while_paused(self):
        for e in self.projects():
            before = e.state()

            def edits(n, e=e, before=before):
                if n == 1:
                    (e.binding.source / "dev-tools.toml").write_text("[builds.")
                if n == 5:
                    self.assertEqual(before["last_project"], e.spec.raw)
                    e.pause_builds(True)
                    self.change(e)
                if n == 10:
                    self.assertEqual(before["last_project"], e.state()["last_project"])
                    e.pause_builds(False)

            with contextlib.redirect_stdout(io.StringIO()) as logs:
                self.monitor(e, edits, 19)
            self.assertTrue(logs.getvalue())
            self.assert_untouched(e, before)

    def test_configuration_formatting_does_not_trigger_a_toml_watch(self):
        for e in self.projects():
            raw = copy.deepcopy(e.spec.raw)
            raw["builds"]["api"]["extensions"] = [".toml", ".java"]
            config = e.binding.source / "dev-tools.toml"
            before = e.state()

            def edits(n, raw=raw, config=config):
                if n == 1:
                    config.write_text(render_toml(raw), encoding="utf-8")
                if n == 8:
                    config.write_text("# formatting\n" + render_toml(raw), encoding="utf-8")

            self.monitor(e, edits, 16)
            self.assert_untouched(e, before)

    def test_replacing_monitor_with_a_watched_toml_does_not_switch_app(self):
        for e in self.projects():
            raw = copy.deepcopy(e.spec.raw)
            raw["builds"]["api"]["extensions"] = [".toml", ".java"]
            config = e.binding.source / "dev-tools.toml"
            config.write_text(render_toml(raw), encoding="utf-8")
            self.monitor(e)
            before = e.state()
            config.write_text("# formatting\n" + render_toml(raw), encoding="utf-8")
            self.monitor(e)
            self.assert_untouched(e, before)

    def test_second_config_save_keeps_edits_to_newly_observed_files(self):
        for e in self.projects():

            def edits(n, e=e):
                if n == 1:
                    self.change(e)
                if n == 2:
                    (e.binding.source / "assets/icon.svg").write_text("changed during reload")
                    with (e.binding.source / "dev-tools.toml").open("a") as stream:
                        stream.write("\n# second save\n")

            self.monitor(e, edits)
            self.assertEqual(e.backend.events.count("task:compile"), 1)

    def test_expansion_and_repair_keep_pending_edit_but_ignore_other_existing_files(self):
        for e in self.projects():
            config = e.binding.source / "dev-tools.toml"
            (e.binding.source / "other.svg").write_text("existing")
            raw = self.change(e)
            raw["builds"]["api"]["watch"].append("other.svg")

            def edits(n, e=e, config=config, raw=raw):
                if n == 2:
                    config.write_text("[invalid")
                    (e.binding.source / "assets/icon.svg").write_text("during repair")
                if n == 3:
                    config.write_text(render_toml(raw), encoding="utf-8")

            with contextlib.redirect_stdout(io.StringIO()):
                self.monitor(e, edits)
            self.assertEqual(e.backend.events.count("task:compile"), 1)
            self.assertEqual(e.state()["last_project"], raw)

    def test_unrelated_maintenance_failure_cannot_be_cleared_by_watch_edits(self):
        for e in self.projects():
            error = {"source": "unresolved prerequisite"}
            e.save(maintenance_error=error)
            self.change(e)
            with (
                patch.object(e, "maintain", side_effect=ValueError("prepare required")) as maintain,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.monitor(e)
            maintain.assert_called_once()
            self.assertEqual(e.state()["maintenance_error"], error)
            self.assertFalse(e.status()["prepared"])

    def test_explicit_root_inside_a_skipped_directory_is_a_new_scope(self):
        for e in self.projects():
            before = e.state()
            hidden = e.binding.source / ".cache-fixture"
            hidden.mkdir()
            (hidden / "ignored.java").write_text("existing")
            raw = copy.deepcopy(e.spec.raw)
            raw["builds"]["api"]["watch"].append(hidden.name)
            (e.binding.source / "dev-tools.toml").write_text(render_toml(raw), encoding="utf-8")
            self.monitor(e)
            self.assert_untouched(e, before)

    def test_service_commands_tasks_and_restart_policy_cannot_bypass_preparation(self):
        for e in self.projects():
            for key in (
                "source_task",
                "resource_task",
                "structural_task",
                "restart_artifact",
                "restart_on_change",
            ):
                changed = copy.deepcopy(e.spec.raw)
                changed["builds"]["api"][key] = "other"
                self.assertFalse(watch_only_change(e.spec.raw, changed))

            def edits(n, e=e):
                if n == 1:
                    raw = self.change(e)
                    raw["services"]["api"]["env"] = {"MODE": "changed"}
                    (e.binding.source / "dev-tools.toml").write_text(
                        render_toml(raw), encoding="utf-8"
                    )

            with (
                patch.object(e, "maintain", side_effect=ValueError("prepare required")) as maintain,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.monitor(e, edits)
            maintain.assert_called_once()
            self.assertFalse(e.state().get("watch_inputs"))
            self.assertFalse(e.status()["prepared"])

    def test_simultaneous_dependency_edit_keeps_preparation_guard(self):
        for e in self.projects():

            def edits(n, e=e):
                if n == 1:
                    self.change(e)
                    (e.binding.source / "package.json").write_text("{}")

            with contextlib.redirect_stdout(io.StringIO()):
                self.monitor(e, edits)
            self.assertFalse(e.status()["prepared"])
            self.assertTrue(e.state()["maintenance_error"])
            self.assertFalse(e.backend.events)
