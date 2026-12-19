from __future__ import annotations

import copy
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from dev_tools.cli import parser
from dev_tools.projects.access import probe
from dev_tools.projects.config import render_toml
from dev_tools.projects.diagnostics import project_state
from dev_tools.projects.models import ProjectError
from dev_tools.projects.registry import write_json
from dev_tools.projects.worker import restart_delay
from tests import test_project_engine as fixture


class LifecycleUpdates(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, DEV_TOOLS_STATE_ROOT=str(root / "states")))
        self.enterContext(patch("dev_tools.projects.planning.shutil.which", return_value="fixture"))
        self.enterContext(patch("dev_tools.projects.monitoring.git_snapshot", return_value={}))

    def projects(self):
        for platform in ("windows", "wsl"):
            root = Path(self.enterContext(tempfile.TemporaryDirectory()))
            engine = fixture.EngineContractTests().fixture(root, platform)
            raw = copy.deepcopy(engine.spec.raw)
            raw.pop("builds")
            raw["services"]["desktop"] = {
                "command": ["fixture"],
                "required": False,
                "depends_on": ["web"],
            }
            raw["services"]["independent"] = {"command": ["fixture"]}
            self.write(engine, raw)
            yield engine, raw

    def write(self, engine, raw):
        (engine.binding.source / "dev-tools.toml").write_text(render_toml(raw), encoding="utf-8")

    def test_restart_validates_before_stopping_and_preserves_selection(self):
        for e, _ in self.projects():
            e.start(("api",))
            before = e.intent()
            e.backend.events.clear()
            e.backend.unresolved = ("blocked",)
            with self.assertRaises(ProjectError):
                e.restart()
            self.assertEqual(e.intent(), before)
            self.assertEqual(e.backend.events, [])
            e.backend.unresolved = ()
            e.restart()
            self.assertEqual(e.intent()["selected"], ["api"])
            self.assertEqual(e.backend.running.intersection(e.spec.services), {"api"})
            self.assertIn("stop:api", e.backend.events)
            self.assertTrue(e.status()["ready"])

    def test_empty_service_cannot_expand_to_whole_restart(self):
        for e, _ in self.projects():
            e.start(("api",))
            before = e.intent()
            e.backend.events.clear()
            with self.assertRaises(ProjectError):
                e.restart("")
            self.assertEqual(e.intent(), before)
            self.assertEqual(e.backend.events, [])

    def test_restart_closure_and_optional_client(self):
        self.assertEqual(
            parser().parse_args(["restart", "demo", "--service", "api"]).service, "api"
        )
        for e, _ in self.projects():
            e.start()
            e.backend.running.remove("desktop")
            e.backend.events.clear()
            e.restart("api")
            self.assertEqual(
                [v for v in e.backend.events if v.startswith("stop:")], ["stop:web", "stop:api"]
            )
            self.assertNotIn("desktop", e.backend.running)
            self.assertIsNone(e.intent()["selected"])
            e.restart()
            self.assertNotIn("desktop", e.backend.running)
            self.assertTrue(e.status()["ready"])
            self.assertIsNotNone(e.status()["last_started_at"])

    def test_restart_failure_records_evidence_and_cancellation_wins(self):
        for e, _ in self.projects():
            e.start(("api",))
            e.backend.fail_start = "api"
            with self.assertRaises(ProjectError):
                e.restart()
            self.assertIsNotNone(e.status()["last_failure_at"])
            self.assertEqual(e.status()["state"], "recovery-pending")
            failure = e.status()["last_failure_at"]
            e.stop()
            self.assertEqual(e.status()["state"], "stopped")
            self.assertEqual(e.status()["last_failure_at"], failure)
            self.assertIsNone(e.status()["summary"])

    def test_service_removal_never_breaks_status_or_resurrects_old_selection(self):
        for e, raw in self.projects():
            e.start(("web",))
            token = e.intent()["token"]
            del raw["services"]["web"], raw["services"]["desktop"]
            self.write(e, raw)
            from dev_tools.projects.config import parse_project

            e._set_spec(parse_project(raw, e.binding.environment))
            self.assertFalse(e.status()["prepared"])
            self.assertIn("web", e.intent()["selected"])
            e.maintain()
            self.assertEqual(e.intent()["selected"], ["api"])
            self.assertEqual(e.intent()["token"], token)
            self.assertTrue(e.status()["ready"])

    def test_removed_last_selection_cannot_be_ready_on_monitors_alone(self):
        for e, raw in self.projects():
            e.start(("independent",))
            del raw["services"]["independent"]
            self.write(e, raw)
            e.maintain()
            status = e.status()
            self.assertFalse(status["ready"])
            self.assertEqual(status["state"], "not-ready")
            self.assertEqual(status["diagnostics"][0]["code"], "selection.empty")
            self.assertFalse(e.backend.running.intersection(e.spec.services))

    def test_status_distinguishes_stops_monitor_loss_and_retries(self):
        for e, _ in self.projects():
            self.assertEqual(e.status()["state"], "unprepared")
            e.start()
            e.backend.running.remove("__watch")
            self.assertEqual(e.status()["state"], "monitor-down")
            e.backend.running.clear()
            self.assertEqual(e.status()["state"], "unexpected-stop")
            e.stop()
            self.assertEqual(e.status()["state"], "stopped")
        for attempt, expected in ((1, "updating"), (2, "recovering")):
            self.assertEqual(
                project_state({"recovery": {"attempt": attempt, "updated_at": time.time()}}),
                expected,
            )
        self.assertEqual(
            [restart_delay(i) for i in (1, 2, 3, 4, 5, 6, 5000)], [1, 2, 4, 8, 16, 30, 30]
        )

    def test_service_config_only_restarts_affected_chain(self):
        for e, raw in self.projects():
            e.start()
            e.backend.events.clear()
            raw["services"]["api"]["env"] = {"MODE": "test"}
            self.write(e, raw)
            e.maintain()
            stops = [v for v in e.backend.events if v.startswith("stop:")]
            self.assertEqual(stops, ["stop:desktop", "stop:web", "stop:api"])
            self.assertIn("desktop", e.backend.running)
            self.assertTrue(e.status()["ready"])

    def test_disjoint_modules_and_shared_inputs(self):
        for e, raw in self.projects():
            raw["tasks"] = {}
            raw["services"] = {}
            for name in ("frontend", "backend"):
                root = e.binding.source / name
                root.mkdir()
                (root / "package.json").write_text('{"name":"test"}')
                (root / "package-lock.json").write_text('{"lockfileVersion":3}')
                raw["tasks"][name] = {"command": ["npm", "ci"], "manager": "npm", "workdir": name}
                raw["services"][name] = {"command": ["fixture"], "workdir": name, "prepare": [name]}
            self.write(e, raw)
            e.start()
            e.backend.events.clear()
            (e.binding.source / "frontend/package.json").write_text(
                '{"name":"test","dependencies":{"x":"1"}}'
            )
            e.maintain()
            self.assertIn("task:frontend", e.backend.events)
            self.assertIn("stop:frontend", e.backend.events)
            self.assertNotIn("stop:backend", e.backend.events)
            self.assertNotIn("task:backend", e.backend.events)
            self.assertTrue(e.status()["ready"])
            e.backend.events.clear()
            (e.binding.source / "package.json").write_text('{"name":"shared"}')
            e.maintain()
            self.assertIn("stop:backend", e.backend.events)
            self.assertIn("stop:frontend", e.backend.events)

    def test_plain_tool_change_scoped_to_declared_consumers(self):
        for e, raw in self.projects():
            raw["toolchain"] = "mise"
            raw["tasks"] = {}
            raw["services"] = {}
            for name in ("node", "python"):
                (e.binding.source / name).mkdir()
                raw["tasks"][name] = {"command": ["fixture"], "tools": [name], "workdir": name}
                raw["services"][name] = {
                    "command": ["fixture"],
                    "workdir": name,
                    "prepare": [name],
                    "tools": [name],
                }
            self.write(e, raw)
            mise = e.binding.source / "mise.toml"
            mise.write_text('[tools]\nnode="22.0.0"\npython="3.14.8"')
            e.start()
            e.backend.events.clear()
            mise.write_text('[tools]\nnode="24.0.0"\npython="3.14.8"')
            e.maintain()
            self.assertIn("stop:node", e.backend.events)
            self.assertNotIn("stop:python", e.backend.events)
            self.assertNotIn("task:python", e.backend.events)
            self.assertTrue(e.status()["ready"])

            e.backend.events.clear()
            raw["services"]["node"]["env"] = {"MODE": "changed"}
            self.write(e, raw)
            mise.write_text('[tools]\nnode="24.0.0"\npython="3.14.8"\nrust="1.88.0"')
            e.maintain()
            self.assertIn("stop:python", e.backend.events)

    def test_pre_scoping_revisions_do_not_trigger_installs_on_upgrade(self):
        from dev_tools.projects.planning import preparation_revisions

        for e, raw in self.projects():
            raw["toolchain"] = "mise"
            raw["tasks"] = {"deps": {"command": ["fixture"], "tools": ["node"]}}
            raw["services"] = {"web": {"command": ["node"], "prepare": ["deps"]}}
            self.write(e, raw)
            mise = e.binding.source / "mise.toml"
            mise.write_text('[tools]\nnode="22.0.0"')
            e.start()
            declarations, installations = preparation_revisions(
                e.spec, e.binding, ("deps",), scope_tools=False
            )
            state = e.state()
            state.pop("prepared_metadata")
            state.update(dependency_revisions=declarations, task_revisions=installations)
            write_json(e.state_path, state)
            self.assertFalse(e._needs_preparation(e.plan()))
            mise.write_text('[tools]\nnode="24.0.0"')
            self.assertEqual(e.plan().pending_tasks, ("deps",))
            e.maintain()
            self.assertTrue(e.state()["prepared_metadata"])
            self.assertFalse(e._needs_preparation(e.plan()))

    def test_observation_reuse_is_only_for_live_matching_list(self):
        for e, _ in self.projects():
            if e.binding.environment != "wsl":
                continue
            e.start()
            path = e.binding.state / "source-observation.json"
            record = {
                "schema": 1,
                "observed_at": time.monotonic(),
                "intent": e.intent()["token"],
                "git": {},
                "revision": e.state()["prepared_revision"],
            }
            write_json(path, record)
            with patch("dev_tools.projects.engine.fingerprint", return_value="modified") as inspect:
                self.assertTrue(e.status(listing=True)["prepared"])
                inspect.assert_not_called()
                self.assertFalse(e.status()["prepared"])
                for changes in (
                    {"observed_at": 0},
                    {"intent": "obsolete"},
                    {"git": {"busy": True}},
                ):
                    write_json(path, record | changes)
                    self.assertFalse(e.status(listing=True)["prepared"])

    def test_list_skips_slow_family_only_after_success(self):
        with patch(
            "dev_tools.projects.access._probe_address", return_value={"reachable": True}
        ) as attempt:
            result = probe(("tcp", 1234, "/"), listing=True)
            self.assertEqual(result["skipped_families"], ["ipv6"])
            attempt.assert_called_once()
            self.assertEqual(len(probe(("tcp", 1234, "/"))["attempts"]), 2)
            attempt.return_value = {"reachable": False}
            self.assertEqual(len(probe(("tcp", 1234, "/"), listing=True)["attempts"]), 2)
