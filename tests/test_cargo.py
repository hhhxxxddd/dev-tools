from __future__ import annotations

import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from dev_tools.projects.config import parse_project, render_toml
from dev_tools.projects.discovery import discover_project
from dev_tools.projects.initialization import initialize
from dev_tools.projects.maintenance import discovery_plan, resolution_task, validate_cargo_lock
from dev_tools.projects.models import ProjectError
from dev_tools.projects.monitoring import change_kind, file_snapshot
from dev_tools.scanner import scan_project
from tests import test_project_engine as fixture


def write(root, path, text):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def package(root, name, source="src/main.rs", extra=""):
    write(root, "Cargo.toml", f'[package]\nname="{name}"\nversion="0.1.0"\nedition="2021"\n{extra}')
    write(root, source, "fn main() {}")


class CargoDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_init_scans_metadata_without_running_cargo_or_build_scripts(self):
        package(self.root, "hello")
        write(self.root, "build.rs", 'compile_error!("must not run");')
        write(self.root, "rust-toolchain.toml", '[toolchain]\nchannel="1.91.0"')
        with patch("subprocess.Popen", side_effect=AssertionError("executed a project command")):
            result = scan_project(self.root)
            self.assertIn("rust", result.requirements)
            self.assertFalse((self.root / "Cargo.lock").exists())
            payload, blocked = initialize(self.root, name="demo")
            self.assertFalse(blocked, payload)
            raw = tomllib.loads(payload["project_config"]["content"])
            self.assertEqual(
                raw["services"]["rust"]["command"], ["cargo", "run", "--locked", "--bin", "hello"]
            )
            self.assertEqual(
                raw["tasks"]["build-rust"]["command"],
                ["cargo", "build", "--locked", "--bin", "hello"],
            )
            self.assertEqual(raw["builds"]["rust"]["watch"], ["build.rs", "src"])
            self.assertFalse((self.root / "target").exists())
            self.assertFalse((self.root / "Cargo.lock").exists())
            for env in ("windows", "wsl"):
                self.assertTrue(parse_project(raw, env).builds[0].restart_on_change)

    def test_no_implicit_compiler_or_overwriting_an_existing_workflow(self):
        package(self.root, "app")
        _, blocked = initialize(self.root)
        self.assertTrue(blocked)
        self.assertFalse((self.root / "mise.toml").exists())
        payload, blocked = initialize(self.root, toolchain="system")
        self.assertFalse(blocked, payload)
        content = 'schema=1\nname="manual"\ntoolchain="system"\n[services.my-api]\ncommand=["cargo","run"]\n'
        config = write(self.root, "dev-tools.toml", content)
        initialize(self.root, toolchain="system")
        self.assertEqual(config.read_text(), content)
        for env in ("windows", "wsl"):
            original = parse_project(tomllib.loads(content), env)
            self.assertEqual(discovery_plan(original, self.root, {}, env), (original, None))

    def test_bin_layouts_default_run_autobins_and_feature_gates(self):
        package(self.root / "nested", "nested", "src/bin/server/main.rs")
        package(self.root / "flat", "flat", "src/bin/flat.rs")
        package(
            self.root / "manual",
            "manual",
            "cmd/run.rs",
            'autobins=false\n[[bin]]\nname="cli"\npath="cmd/run.rs"',
        )
        package(self.root / "multiple", "multiple", extra='default-run="main"')
        write(self.root / "multiple", "src/bin/main.rs", "fn main() {}")
        package(self.root / "off", "off", extra="autobins=false")
        package(self.root / "ambiguous", "ambiguous")
        write(self.root / "ambiguous", "src/bin/clean.rs", "fn main() {}")
        package(
            self.root / "gated", "gated", extra='[[bin]]\nname="gated"\nrequired-features=["gpu"]'
        )
        raw = discover_project(self.root, name="demo")
        self.assertEqual(
            {key: item["command"][-1] for key, item in raw["services"].items()},
            {
                "rust-nested": "server",
                "rust-flat": "flat",
                "rust-manual": "cli",
                "rust-multiple": "main",
            },
        )
        self.assertIn("manual/cmd/run.rs", raw["builds"]["rust-manual"]["watch"])

    def test_explicit_path_replaces_inferred_target_even_when_feature_gated(self):
        entry = '[[bin]]\nname="daemon"\npath="src/main.rs"\n'
        package(self.root, "app", extra=entry)
        command = discover_project(self.root, name="demo")["services"]["rust"]["command"]
        self.assertEqual(command[-2:], ["--bin", "daemon"])
        package(self.root, "app", extra=entry + 'required-features=["gui"]\n')
        self.assertFalse(discover_project(self.root, name="demo")["services"])
        write(self.root, "src/bin/import.rs", "fn main() {}")
        self.assertFalse(discover_project(self.root, name="demo")["services"])

    def test_excluded_package_can_still_be_a_watched_path_dependency(self):
        write(self.root, "Cargo.toml", '[workspace]\nmembers=["api"]\nexclude=["shared"]\n')
        package(self.root / "api", "api", extra='[dependencies]\nshared={path="../shared"}')
        package(self.root / "shared", "shared", "src/lib.rs")
        write(self.root / "shared", "src/main.rs", "fn main() {}")
        raw = discover_project(self.root, name="demo")
        self.assertEqual(set(raw["services"]), {"rust-api"})
        self.assertIn("shared/src", raw["builds"]["rust-api"]["watch"])

    def test_no_duplicate_services_for_libraries_tauri_or_compose(self):
        package(self.root / "lib", "lib", "src/lib.rs")
        package(self.root / "src-tauri", "desktop")
        package(self.root / "custom", "desktop", extra='[dependencies]\ntauri="2"')
        package(self.root / "desktop", "desktop")
        write(self.root / "desktop", "tauri.conf.json", "{}")
        self.assertEqual(discover_project(self.root, name="demo")["services"], {})
        package(self.root, "daemon")
        write(self.root, "compose.yml", "services: {}")
        self.assertEqual(set(discover_project(self.root, name="demo")["services"]), {"compose"})
        self.assertEqual(
            set(discover_project(self.root, name="demo", runtime="host")["services"]), {"rust"}
        )

    def test_workspace_members_and_transitive_path_dependencies(self):
        write(
            self.root,
            "Cargo.toml",
            """[workspace]
members=["apps/*","libs/*"]
exclude=["apps/skip"]
[workspace.dependencies]
core={path="libs/core"}
""",
        )
        package(self.root / "apps/api", "api", extra="[dependencies]\ncore.workspace=true")
        package(self.root / "apps/worker", "worker")
        package(self.root / "apps/skip", "skip")
        package(self.root / "not-a-member", "other")
        package(
            self.root / "libs/core",
            "core",
            "src/lib.rs",
            "[target.'cfg(unix)'.build-dependencies]\nshared={path=\"../shared\"}",
        )
        package(self.root / "libs/shared", "shared", "src/lib.rs")
        raw = discover_project(self.root, name="demo")
        self.assertEqual(set(raw["services"]), {"rust-apps-api", "rust-apps-worker"})
        self.assertEqual([k for k in raw["tasks"] if k.startswith("fetch-")], ["fetch-rust"])
        self.assertEqual(raw["tasks"]["fetch-rust"]["workdir"], ".")
        self.assertEqual(raw["services"]["rust-apps-api"]["workdir"], "apps/api")
        watch = raw["builds"]["rust-apps-api"]["watch"]
        self.assertTrue({"apps/api/src", "libs/core/src", "libs/shared/src"}.issubset(watch))
        self.assertEqual(
            raw["builds"]["rust-apps-worker"]["watch"], ["apps/worker/build.rs", "apps/worker/src"]
        )
        write(self.root, "libs/shared/target/generated.rs", "")
        write(self.root, "libs/shared/src/ignored.txt", "")
        for env in ("windows", "wsl"):
            policy = next(p for p in parse_project(raw, env).builds if p.service == "rust-apps-api")
            files = file_snapshot(self.root, policy)
            self.assertEqual(
                set(files),
                {"apps/api/src/main.rs", "libs/core/src/lib.rs", "libs/shared/src/lib.rs"},
            )

    def test_reject_paths_escaping_project_and_avoid_external_dependency_watch(self):
        package(self.root, "demo", extra='[dependencies]\nother={path="../other"}')
        self.assertEqual(
            discover_project(self.root, name="demo")["builds"]["rust"]["watch"], ["build.rs", "src"]
        )
        package(self.root, "demo", extra='autobins=false\n[[bin]]\nname="bad"\npath="../bad.rs"')
        with self.assertRaises(ProjectError):
            discover_project(self.root, name="demo")

    def test_restart_on_change_requires_a_boolean(self):
        package(self.root, "demo")
        raw = discover_project(self.root, name="demo")
        for env in ("windows", "wsl"):
            raw["builds"]["rust"].pop("restart_on_change")
            self.assertFalse(parse_project(raw, env).builds[0].restart_on_change)
            raw["builds"]["rust"]["restart_on_change"] = "false"
            with self.assertRaisesRegex(ProjectError, "restart_on_change"):
                parse_project(raw, env)


class CargoLifecycleTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, DEV_TOOLS_STATE_ROOT=str(root)))
        self.enterContext(patch("dev_tools.projects.planning.shutil.which", return_value="cargo"))
        self.enterContext(patch("dev_tools.projects.monitoring.git_snapshot", return_value={}))

    def engine(self, platform):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        engine = fixture.EngineContractTests().fixture(root, platform)
        source = engine.binding.source
        package(source, "app")
        raw = discover_project(source, name="demo", toolchain="system")
        raw["services"]["other"] = {"command": ["other"]}
        raw["services"]["downstream"] = {"command": ["client"], "depends_on": ["rust"]}
        write(source, "dev-tools.toml", render_toml(raw))

        def resolve(task):
            if task.name == "resolve-fetch-rust":
                write(
                    engine.binding.workspace,
                    "Cargo.lock",
                    'version=4\n[[package]]\nname="app"\nversion="0.1.0"\n',
                )

        engine.executor.on_task = resolve
        return engine

    def test_auto_lock_plan_readonly_and_scoped_source_restart(self):
        for platform in ("windows", "wsl"):
            with self.subTest(platform=platform):
                e = self.engine(platform)
                src = e.binding.source
                plan = e.plan()
                self.assertFalse(plan.unresolved)
                self.assertEqual(
                    [t.command.argv for t in plan.resolution_tasks], [("cargo", "fetch")]
                )
                self.assertFalse((src / "Cargo.lock").exists())
                self.assertFalse(e.backend.events)
                e.start()
                self.assertIn("task:build-rust", e.backend.events)
                self.assertTrue((src / "Cargo.lock").is_file())
                self.assertFalse(e.plan().resolution_tasks)
                policy = e.spec.builds[0]
                before = file_snapshot(src, policy)
                write(src, "src/main.rs", 'fn main() { println!("changed"); }')
                kind = change_kind(before, file_snapshot(src, policy), policy)
                self.assertEqual(kind, "source")
                e.backend.events.clear()
                e.rebuild(service="rust", kind=kind)
                self.assertEqual(
                    [event for event in e.backend.events if event != "sync"],
                    [
                        "stop:downstream",
                        "stop:rust",
                        "task:build-rust",
                        "start:rust",
                        "start:downstream",
                    ],
                )
                self.assertTrue(e.status()["ready"])
                self.assertFalse(e.plan().stale_builds)
                write(src, "build.rs", "fn main() {}")
                self.assertEqual(e.plan().stale_builds, ("rust",))

    def test_failed_build_retries_without_reviving_stopped_services(self):
        for platform in ("windows", "wsl"):
            with self.subTest(platform=platform):
                e = self.engine(platform)
                e.start(("rust",))
                e.executor.fail = "build-rust"
                write(e.binding.source, "src/main.rs", "invalid rust")
                with self.assertRaises(ProjectError):
                    e.rebuild(service="rust", kind="source")
                self.assertNotIn("rust", e.backend.running)
                self.assertEqual(e.plan().stale_builds, ("rust",))
                e.executor.fail = ""
                write(e.binding.source, "src/main.rs", "fn main() { }")
                e.rebuild(service="rust", kind="source")
                self.assertEqual(e.backend.running.intersection(e.spec.services), {"rust"})

    def test_only_cargo_declaration_changes_schedule_resolution(self):
        for platform in ("windows", "wsl"):
            with self.subTest(platform=platform):
                e = self.engine(platform)
                e.start()
                root = e.binding.source
                lock = root / "Cargo.lock"
                lock.write_text(lock.read_text() + "# lock-only change\n")
                plan = e.plan()
                self.assertFalse(plan.resolution_tasks)
                self.assertEqual(plan.pending_tasks, ("fetch-rust",))
                manifest = root / "Cargo.toml"
                manifest.write_text(manifest.read_text() + "[dependencies]\n")
                self.assertEqual(
                    [t.name for t in e.plan().resolution_tasks], ["resolve-fetch-rust"]
                )
                self.assertTrue(lock.read_text().endswith("# lock-only change\n"))

    def test_locked_mode_and_custom_fetch_do_not_regenerate_lock(self):
        e = self.engine("wsl")
        src = e.binding.source
        raw = tomllib.loads((src / "dev-tools.toml").read_text())
        raw["dependency_mode"] = "locked"
        write(src, "dev-tools.toml", render_toml(raw))
        plan = e.plan()
        self.assertFalse(plan.resolution_tasks)
        self.assertTrue(any("cargo requires a lockfile" in issue for issue in plan.unresolved))
        raw["tasks"]["fetch-rust"]["command"].extend(["--target", "example"])
        task = parse_project(raw, "wsl").tasks["fetch-rust"]
        self.assertIsNone(resolution_task(task))

    def test_invalid_native_cargo_lock_is_not_published(self):
        e = self.engine("wsl")
        e.executor.on_task = lambda _: write(e.binding.workspace, "Cargo.lock", "invalid")
        with self.assertRaisesRegex(ProjectError, "Cargo.lock"):
            e.start()
        self.assertFalse((e.binding.source / "Cargo.lock").exists())
        for value in (b"", b"version=4", b"[[package]]\nname=1", b"\xff"):
            with self.assertRaises(ProjectError):
                validate_cargo_lock(value)
