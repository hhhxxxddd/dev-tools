import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from threading import Barrier, Event, Lock
from unittest.mock import Mock, patch

from dev_tools.i18n import language, language_scope
from dev_tools.report import (
    GIT_WORKERS,
    Runner,
    _on_windows_drive,
    _repository_reports,
    _windows_status_mounts,
    collect_report,
    decode_output,
    discover,
    git_report,
    render_report,
    scrub,
)
from dev_tools.report_store import collect_store_updates
from dev_tools.report_updates import (
    mise_updates,
    query_rustup_updates,
    query_updates,
    rustup_updates,
    store_packages,
)
from dev_tools.settings import SettingsError, load_settings, render_settings


class FakeRunner:
    timeout = 90

    def __init__(self, overrides=None):
        self.calls = []
        self.options = []
        self.overrides = overrides or {}

    def run(self, command, **kwargs):
        self.calls.append(command)
        self.options.append(kwargs)
        text = " ".join(command)
        for match, result in self.overrides.items():
            if match in text:
                return dict(result)
        output = "{}"
        if "rev-parse" in text:
            output = "origin/main"
        if "rev-list" in text:
            output = "0\t0\n"
        if "porcelain" in text:
            return {"status": "ok", "line_count": 0, "output": "", "exit_code": 0}
        return {"status": "ok", "output": output, "exit_code": 0}


class ParallelReportTests(unittest.TestCase):
    def test_git_workers_overlap_but_merge_in_root_order_and_isolate_failures(self):
        barrier = Barrier(GIT_WORKERS, timeout=5)
        second_done = Event()
        lock = Lock()
        active = maximum = 0

        class ParallelRunner(FakeRunner):
            def run(self, command, **options):
                nonlocal active, maximum
                if "fetch" not in command:
                    return super().run(command, **options)
                index = int(options["cwd"].name)
                with lock:
                    active += 1
                    maximum = max(maximum, active)
                if index < GIT_WORKERS:
                    barrier.wait()
                if index == 0 and not second_done.wait(5):
                    raise AssertionError("another repository must be able to finish first")
                if index == 1:
                    second_done.set()
                with lock:
                    active -= 1
                return {"status": "timeout" if index == 1 else "ok", "output": ""}

        with tempfile.TemporaryDirectory() as tmp:
            roots = [Path(tmp) / str(i) for i in range(GIT_WORKERS + 2)]
            results = _repository_reports(roots, ParallelRunner(), True)
        self.assertEqual(maximum, GIT_WORKERS)
        self.assertEqual([r["name"] for r in results], [p.name for p in roots])
        self.assertEqual([r["name"] for r in results if r["freshness"] == "cached"], ["1"])

    def test_software_and_git_overlap_with_language_and_dependency_order_preserved(self):
        barrier = Barrier(3, timeout=5)
        phases = []

        class Probes(FakeRunner):
            def run(self, command, **options):
                if (
                    "status" in command
                    or (command[0] == "mise" and "--installed" in command)
                    or "--upgradable" in command
                ):
                    phases.append(language())
                    barrier.wait()
                return super().run(command, **options)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            config = root / "config.toml"
            config.write_text(
                'language="en"\n[report]\nroots=["."]\n'
                'collectors=["git","mise","npm","wsl","apt"]\nrefresh=false\n'
            )
            runner = Probes()
            report = collect_report(config, runner=runner)
        self.assertEqual(phases, ["en"] * 3)
        self.assertEqual(report["repositories"][0]["fetch"]["status"], "skipped")
        self.assertNotRegex(render_report(report), r"[\u4e00-\u9fff]")
        self.assertFalse(any("fetch" in c or "outdated" in c for c in runner.calls))
        self.assertLess(
            runner.calls.index(["mise", "ls", "--installed", "--json"]),
            runner.calls.index(["npm", "list", "-g", "--depth=0", "--json"]),
        )

    def test_only_mounted_status_crosses_boundary_and_linked_fetch_waits(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            root = Path(tmp)
            mounted = root / "mounted"
            local = root / "mounted-other"
            linked = mounted / "linked"
            linked.mkdir(parents=True)
            (mounted / ".git").mkdir()
            (local / ".git").mkdir(parents=True)
            (linked / ".git").write_text("gitdir: ../.git/worktrees/linked")
            calls = []

            class Trace(FakeRunner):
                def run(self, command, **options):
                    calls.append((options["cwd"], command))
                    return super().run(command, **options)

            with patch("dev_tools.report._windows_status_mounts", return_value=[mounted.resolve()]):
                results = _repository_reports([linked, local, mounted], Trace(), True)
            self.assertEqual([r["name"] for r in results], ["linked", "mounted-other", "mounted"])
            self.assertEqual([p for p, c in calls if c[0] == "git.exe"], [mounted])
            self.assertTrue(all("status" in c for _, c in calls if c[0] == "git.exe"))
            self.assertEqual([p for p, c in calls if "fetch" in c][-1], linked)
            self.assertTrue(all("--no-optional-locks" in c for _, c in calls))
            os.environ["GIT_INDEX_FILE"] = "custom"
            self.assertEqual(_windows_status_mounts(), [])

    def test_nested_native_mount_or_unreadable_git_directory_uses_native_git(self):
        mount = Mock()
        mount.stat.return_value.st_dev = 1
        root = Mock()
        root.resolve.return_value = root
        root.is_relative_to.return_value = True
        root.stat.return_value.st_dev = 2
        self.assertFalse(_on_windows_drive(root, [mount]))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            self.assertFalse(_on_windows_drive(path, [path.resolve()]))

    def test_explicit_shared_git_paths_serialize_fetches_and_keep_native_status(self):
        repos = [Path("one"), Path("two")]
        for key in ("GIT_DIR", "GIT_COMMON_DIR"):
            with self.subTest(key=key), patch.dict(os.environ, {key: "shared"}):
                self.assertEqual(_windows_status_mounts(), [])
                with patch("dev_tools.report.ThreadPoolExecutor") as pool:
                    runner = FakeRunner()
                    rows = _repository_reports(repos, runner, True)
                    pool.assert_not_called()
                self.assertEqual([row["name"] for row in rows], ["one", "two"])
                self.assertEqual(sum("fetch" in c for c in runner.calls), 2)
                self.assertTrue(all(c[0] == "git" for c in runner.calls))

    def test_windows_status_fallback_obeys_original_timeout(self):
        for failure in ("missing", "failed", "timeout"):
            with self.subTest(failure=failure):
                runner = FakeRunner({"git.exe": {"status": failure, "output": ""}})
                result = git_report(Path("."), runner, False, windows_status=True)
                statuses = [c[0] for c in runner.calls if "status" in c]
                if failure == "timeout":
                    self.assertEqual(statuses, ["git.exe"])
                    self.assertEqual(result["worktree"], "error")
                else:
                    self.assertEqual(statuses, ["git.exe", "git"])
                    self.assertTrue(0 < runner.options[1]["timeout"] <= runner.timeout)
                    self.assertEqual(result["worktree"], "clean")

        runner = FakeRunner({"git.exe": {"status": "failed", "output": ""}})
        with patch("dev_tools.report.time.monotonic", side_effect=[1, 1 + runner.timeout]):
            result = git_report(Path("."), runner, False, windows_status=True)
        self.assertEqual(result["worktree"], "error")
        self.assertEqual(sum("status" in c for c in runner.calls), 1)


class ReportTests(unittest.TestCase):
    def test_configuration_can_disable_all_collectors(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text("[report]\ncollectors = []\n", encoding="utf-8")
            runner = FakeRunner()
            value = collect_report(path, runner=runner)
            self.assertEqual(runner.calls, [])
            self.assertEqual(value["collectors"], {})
            self.assertEqual(value["repositories"], [])

    def test_roots_refresh_timeout_and_language_share_configuration(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "repository/.git").mkdir(parents=True)
            path = root / "config.toml"
            path.write_text(
                render_settings(
                    {
                        "language": "en",
                        "report": {
                            "roots": ["."],
                            "collectors": ["git"],
                            "refresh": False,
                            "timeout": 7,
                        },
                    }
                ),
                encoding="utf-8",
            )
            runner = FakeRunner()
            with patch("dev_tools.report.Runner", return_value=runner) as factory:
                value = collect_report(path)
            factory.assert_called_once_with(7)
            self.assertEqual(len(value["repositories"]), 1)
            self.assertFalse(value["refresh_requested"])
            self.assertFalse(any("fetch" in command for command in runner.calls))
            self.assertNotRegex(render_report(value), r"[\u4e00-\u9fff]")
            with patch("dev_tools.report.Runner", return_value=runner) as factory:
                value = collect_report(path, refresh=True, timeout=11)
            factory.assert_called_once_with(11)
            self.assertTrue(value["refresh_requested"])
            self.assertTrue(any("fetch" in command for command in runner.calls))

    def test_windows_report_uses_shared_wsl_distribution_and_skips_disabled_modules(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(
                '[wsl]\ndistro = "TestDistro"\n[report]\ncollectors = ["mise", "wsl"]\nrefresh = false\n',
                encoding="utf-8",
            )
            settings = load_settings(path)
            runner = FakeRunner()
            with (
                patch("dev_tools.report.os.name", "nt"),
                patch.dict("os.environ", {"DEV_TOOLS_DISTRO": ""}),
            ):
                value = collect_report(settings=settings, runner=runner)
            self.assertTrue(
                any(command[:3] == ["wsl.exe", "-d", "TestDistro"] for command in runner.calls)
            )
            self.assertNotIn("apt_upgradable", value["collectors"])
            self.assertNotIn("npm_inventory", value["collectors"])
            self.assertNotIn("scoop_status", value["collectors"])

    def test_git_zero_and_failed_fetch_cache(self):
        runner = FakeRunner({"fetch": {"status": "timeout", "output": ""}})
        result = git_report(Path("."), runner, True)
        self.assertEqual((result["ahead"], result["behind"]), (0, 0))
        self.assertEqual(result["tracking"], "even")
        self.assertEqual(result["freshness"], "cached")
        self.assertEqual(result["worktree"], "clean")

    def test_git_divergence_and_no_upstream(self):
        r = FakeRunner({"rev-list": {"status": "ok", "output": "2 3"}})
        self.assertEqual(git_report(Path("."), r, False)["tracking"], "diverged")
        r = FakeRunner({"rev-parse": {"status": "failed", "output": ""}})
        result = git_report(Path("."), r, False)
        self.assertEqual(result["tracking"], "no-upstream")
        self.assertIsNone(result["ahead"])
        self.assertFalse(any("fetch" in c for c in r.calls))

    def test_git_status_counts_complete_porcelain_beyond_display_limit(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                os.environ,
                GIT_CONFIG_NOSYSTEM="1",
                GIT_CONFIG_GLOBAL=os.devnull,
                GIT_CONFIG_COUNT="0",
                XDG_CONFIG_HOME=tmp,
            ),
        ):
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            for i in range(300):
                (root / (f"changed-{i:03}-" + "x" * 76 + ".txt")).touch()
            result = git_report(root, Runner(), False)
            self.assertEqual(result["dirty_entries"], 300)
            self.assertEqual(result["worktree"], "dirty")
            self.assertEqual(result["fetch"]["status"], "skipped")

    def test_count_ignores_stderr_and_failed_status_is_not_clean(self):
        command = [
            sys.executable,
            "-c",
            "import sys; print('warning', file=sys.stderr); print('file')",
        ]
        result = Runner().run(command, count_lines=True)
        self.assertEqual((result["line_count"], result["output"]), (1, ""))
        command[-1] += "; sys.exit(1)"
        failed = Runner().run(command, count_lines=True)
        self.assertNotIn("line_count", failed)
        self.assertEqual(failed["output"].strip(), "warning")
        runner = FakeRunner({"porcelain": {"status": "failed", "output": "error"}})
        repo = git_report(Path("."), runner, False)
        self.assertEqual(repo["worktree"], "error")
        self.assertIsNone(repo["dirty_entries"])
        self.assertFalse(any("config" in call or "fetch" in call for call in runner.calls))

    def test_wsl_fetch_only_accepts_explicit_user_ssh_exe(self):
        path = Path(".")
        with patch("dev_tools.report.os.name", "posix"), patch.dict(os.environ):
            os.environ.pop("GIT_SSH_COMMAND", None)
            for value, expected in (
                ("global\0ssh.exe\0", True),
                ("global\0ssh\0", False),
                ("global\0ssh.exe -v\0", False),
                ("local\0ssh.exe\0", False),
                ("system\0ssh.exe\0", False),
            ):
                runner = FakeRunner({"core.sshCommand": {"status": "ok", "output": value}})
                git_report(path, runner, True)
                self.assertEqual(
                    runner.calls[0][-5:],
                    ["config", "--show-scope", "--null", "--get", "core.sshCommand"],
                )
                self.assertIn("fetch", runner.calls[1])
                self.assertEqual(runner.options[1]["windows_ssh"], expected)
            os.environ["GIT_SSH_COMMAND"] = "ssh"
            runner = FakeRunner()
            git_report(path, runner, True)
            self.assertIn("fetch", runner.calls[0])

    @unittest.skipUnless(os.name == "posix", "WSL OpenSSH selection")
    def test_wsl_resolves_scoped_xdg_client_with_both_user_configs(self):
        class LocalRunner(Runner):
            def run(self, command, **options):
                if "fetch" in command:
                    self.windows_ssh = options["windows_ssh"]
                    return {"status": "skipped"}
                return super().run(command, **options)

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                os.environ,
                HOME=tmp,
                XDG_CONFIG_HOME=tmp,
                GIT_CONFIG_NOSYSTEM="1",
                GIT_CONFIG_COUNT="0",
            ),
        ):
            os.environ.pop("GIT_CONFIG_GLOBAL", None)
            os.environ.pop("GIT_SSH_COMMAND", None)
            home = Path(tmp)
            repo = home / "shared"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (home / ".gitconfig").touch()
            (home / "git").mkdir()
            (home / "git/config").write_text(
                '[includeIf "gitdir:shared/.git"]\n path = ./client.inc\n'
            )
            (home / "git/client.inc").write_text("[core]\n sshCommand = ssh.exe\n")
            runner = LocalRunner()
            git_report(repo, runner, True)
            self.assertTrue(runner.windows_ssh)
            subprocess.run(
                ["git", "config", "--local", "core.sshCommand", "ssh.exe"], cwd=repo, check=True
            )
            git_report(repo, runner, True)
            self.assertFalse(runner.windows_ssh)

    def test_windows_ssh_preserves_noninteractive_strict_host_checking(self):
        with patch.dict(os.environ):
            os.environ.pop("GIT_SSH_COMMAND", None)
            command = [sys.executable, "-c", "import os; print(os.environ['GIT_SSH_COMMAND'])"]
            for windows, client in ((True, "ssh.exe"), (False, "ssh")):
                result = Runner().run(command, windows_ssh=windows)
                self.assertEqual(
                    result["output"].strip(),
                    f"{client} -oBatchMode=yes -oStrictHostKeyChecking=yes",
                )

    def test_discovery_bounded_and_skips_dependencies(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "one/.git").mkdir(parents=True)
            (root / "node_modules/hidden/.git").mkdir(parents=True)
            (root / "deep/deeper/repo/.git").mkdir(parents=True)
            repos, issues = discover([temp, str(root / "missing")], 2)
            self.assertEqual([p.name for p in repos], ["one"])
            self.assertEqual(issues[0]["status"], "invalid-path")

    def test_bad_config_and_missing_are_safe(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.toml"
            self.assertEqual(load_settings(path).state, "missing")
            for value in (
                "[report]\nroots = 1",
                "[report]\nmax_depth = 99",
                "[report]\nroots = [1]",
                "[report]\nrefresh = 1",
            ):
                path.write_text(value, encoding="utf-8")
                with self.assertRaises(SettingsError):
                    collect_report(path, runner=FakeRunner())

    def test_missing_tool_and_real_timeout(self):
        with patch("dev_tools.report.shutil.which", return_value=None):
            self.assertEqual(Runner().run(["unavailable"])["status"], "missing")
        result = Runner(1).run([sys.executable, "-c", "import time; time.sleep(10)"])
        self.assertEqual(result["status"], "timeout")

    def test_multiple_tools_fail_isolated_and_no_refresh(self):
        runner = FakeRunner(
            {
                "mise ls": {"status": "missing", "output": ""},
                "apt list": {"status": "failed", "output": "permission denied"},
            }
        )
        result = collect_report("/nonexistent/report.json", refresh=False, runner=runner)
        self.assertEqual(result["config_state"], "missing")
        self.assertEqual(result["collectors"]["apt_upgradable"]["status"], "failed")
        self.assertEqual(result["collectors"]["npm_outdated"]["status"], "skipped")
        self.assertFalse(any("fetch" in c or "update" in c or "upgrade" in c for c in runner.calls))

    def test_apt_permission_failure_marks_cached(self):
        runner = FakeRunner(
            {"apt-get update": {"status": "failed", "output": "sudo: a password is required"}}
        )
        result = collect_report("/nonexistent/report.json", runner=runner)
        self.assertEqual(result["collectors"]["apt_upgradable"]["freshness"], "cached")
        self.assertEqual(result["collectors"]["apt_refresh"]["status"], "failed")
        self.assertFalse(
            any("--accept-source-agreements" in c or "pull" in c for c in runner.calls)
        )

    def test_only_extra_npm_packages_queried(self):
        runner = FakeRunner(
            {
                "mise ls": {"status": "ok", "output": '{"npm:managed":[]}'},
                "npm list": {
                    "status": "ok",
                    "output": '{"dependencies":{"managed":{},"extra":{},"npm":{}}}',
                },
            }
        )
        collect_report("/nonexistent/report.json", runner=runner)
        command = next(c for c in runner.calls if "outdated" in c and "npm" in c)
        self.assertEqual(command[-1], "extra")
        self.assertNotIn("managed", command)

    def test_disabled_refresh_never_queries_extra_npm_updates(self):
        runner = FakeRunner(
            {
                "mise ls": {"status": "ok", "output": '{"npm:managed":[]}'},
                "npm list": {
                    "status": "ok",
                    "output": '{"dependencies":{"managed":{},"extra":{}}}',
                },
            }
        )
        result = collect_report("/nonexistent/config.toml", refresh=False, runner=runner)
        self.assertEqual(result["collectors"]["npm_outdated"]["status"], "skipped")
        self.assertFalse(any("outdated" in command for command in runner.calls))
        self.assertIn(["npm", "list", "-g", "--depth=0", "--json"], runner.calls)

    def test_report_does_not_invoke_removed_cli_management(self):
        runner = FakeRunner()
        value = collect_report("/nonexistent/report.json", refresh=False, runner=runner)
        self.assertNotIn("cli_outdated", value["collectors"])
        self.assertNotIn("dev_tools_status", value["collectors"])
        self.assertIn(["mise", "--version"], runner.calls)
        self.assertFalse(
            any(
                "status" in command and any("dev-tools" in part for part in command)
                for command in runner.calls
            )
        )
        self.assertFalse(
            any("cli" in command and "outdated" in command for command in runner.calls)
        )

    def test_apt_partial_index_refresh_and_versions(self):
        runner = FakeRunner(
            {
                "apt-get update": {
                    "status": "ok",
                    "output": "W: Some index files failed to download",
                },
                "apt list": {
                    "status": "ok",
                    "output": "mise/stable 2026.9.18 amd64 [upgradable from: 2026.9.17]",
                },
            }
        )
        value = collect_report("/nonexistent/report.json", runner=runner)
        apt = value["collectors"]["apt_upgradable"]
        self.assertEqual(apt["freshness"], "cached")
        self.assertEqual(apt["updates"][0]["available"], "2026.9.18")
        self.assertEqual(apt["updates"][0]["installed"], "2026.9.17")

    def test_inventory_removes_runtime_paths(self):
        runner = FakeRunner(
            {
                "mise ls": {
                    "status": "ok",
                    "output": '{"python":[{"version":"3.11","install_path":"private-runtime"}]}',
                }
            }
        )
        value = collect_report("/nonexistent/report.json", refresh=False, runner=runner)
        mise = value["collectors"]["mise_installed"]
        self.assertNotIn("private-runtime", str(mise))
        self.assertEqual(mise["versions"][0]["version"], "3.11")

    def test_mise_queries_configured_versions_without_bumping_or_historical_installs(self):
        runner = FakeRunner(
            {
                "mise outdated": {
                    "status": "ok",
                    "output": '{"npm:@openai/codex":{"requested":"latest",'
                    '"current":"0.160.0","latest":"0.161.0","source":{"path":"private"}}}',
                }
            }
        )
        value = collect_report("/nonexistent/report.json", runner=runner)
        mise = value["collectors"]["mise_outdated"]
        self.assertEqual(mise["status"], "updates")
        self.assertEqual(mise["updates"][0]["installed"], "0.160.0")
        self.assertEqual(mise["updates"][0]["available"], "0.161.0")
        self.assertNotIn("source", mise["updates"][0])
        self.assertIn(["mise", "outdated", "--json"], runner.calls)
        self.assertFalse(any("--bump" in c or "--inactive" in c for c in runner.calls))

    def test_new_queries_skip_network_when_refresh_is_disabled(self):
        runner = FakeRunner()
        value = collect_report("/nonexistent/report.json", refresh=False, runner=runner)
        for name in ("mise_outdated", "snap_updates", "rustup_updates"):
            self.assertEqual(value["collectors"][name]["status"], "skipped")
        self.assertFalse(
            any("check" in c or "--list" in c or "outdated" in c for c in runner.calls)
        )

    def test_store_declines_installation_and_keeps_target_unknown(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('[report]\ncollectors = ["store"]\n', encoding="utf-8")
            settings = load_settings(path)
            runner = FakeRunner(
                {
                    "store updates": {
                        "status": "ok",
                        "output": "Updates available (1 found)\n"
                        "│ Name │ Publisher │ Version │ Date │\n"
                        "├──────┼───────────┼─────────┼──────┤\n"
                        "│ Windows Web Experience │ Microsoft │ 1.2.3 │ today │\n"
                        "│ Pack │ │ │ │\n",
                    },
                    "store update Windows Web Experience Pack": {
                        "status": "ok",
                        "output": "🔄 Update available for 'Windows Web Experience Pack'\n",
                    },
                }
            )
            with patch("dev_tools.report.os.name", "nt"):
                value = collect_report(settings=settings, runner=runner)
            self.assertEqual(
                runner.calls,
                [["store", "updates"], ["store", "update", "Windows Web Experience Pack"]],
            )
            self.assertTrue(all(options["input"] == "n\n" for options in runner.options))
            self.assertGreater(runner.options[1]["timeout"], 0)
            self.assertLessEqual(runner.options[1]["timeout"], 90)
            self.assertFalse(any("--apply" in command for command in runner.calls))
            result = value["collectors"]["store_updates"]
            self.assertEqual(result["status"], "updates")
            self.assertEqual(result["updates"][0]["name"], "Windows Web Experience Pack")
            self.assertEqual(result["updates"][0]["installed"], "1.2.3")
            self.assertIsNone(result["updates"][0]["available"])

    def test_store_missing_does_not_claim_all_apps_are_current(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('[report]\ncollectors = ["store"]\n', encoding="utf-8")
            settings = load_settings(path)
            runner = FakeRunner({"store updates": {"status": "missing", "output": "missing"}})
            with patch("dev_tools.report.os.name", "nt"):
                value = collect_report(settings=settings, runner=runner)
            self.assertEqual(value["collectors"]["store_updates"]["status"], "missing")
            self.assertNotIn("updates", value["collectors"]["store_updates"])

    def test_store_incomplete_table_retains_partial_results(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('[report]\ncollectors = ["store"]\n', encoding="utf-8")
            settings = load_settings(path)
            runner = FakeRunner(
                {
                    "store updates": {
                        "status": "ok",
                        "output": "Updates available (2 found)\n│ Name │ Publisher │ Version │\n"
                        "│ Example │ Microsoft │ 1.2.3 │\n",
                    },
                    "store update Example": {
                        "status": "ok",
                        "output": "🔄 Update available for 'Example'\n",
                    },
                }
            )
            with patch("dev_tools.report.os.name", "nt"):
                value = collect_report(settings=settings, runner=runner)
            result = value["collectors"]["store_updates"]
            self.assertEqual(result["status"], "partial")
            self.assertEqual(result["updates"][0]["installed"], "1.2.3")

    def test_store_confirmation_failure_does_not_hide_valid_query_results(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('[report]\ncollectors = ["store"]\n', encoding="utf-8")
            settings = load_settings(path)
            runner = FakeRunner(
                {
                    "store updates": {
                        "status": "ok",
                        "exit_code": 0,
                        "output": "Updates available (1 found)\n│ Name │ Publisher │ Version │\n"
                        "│ Example │ Microsoft │ 1.2.3 │\n"
                        "Failed to read input in non-interactive mode.",
                    },
                    "store update Example": {
                        "status": "ok",
                        "output": "🔄 Update available for 'Example'\n",
                    },
                }
            )
            with patch("dev_tools.report.os.name", "nt"):
                value = collect_report(settings=settings, runner=runner)
            result = value["collectors"]["store_updates"]
            self.assertEqual(result["status"], "partial")
            self.assertEqual(len(result["updates"]), 1)

    def test_store_bulk_false_positives_are_removed_from_json_and_text(self):
        candidates = (
            "Updates available (2 found)\n│ Name │ Publisher │ Version │\n"
            "│ AVC 编码器视频扩展 │ Microsoft │ 1.1.23.0 │\n"
            "│ 移动设备 │ Microsoft │ 1.26082.68.0 │\n"
            "Failed to read input in non-interactive mode."
        )
        runner = FakeRunner(
            {
                "store updates": {"status": "ok", "exit_code": 0, "output": candidates},
                "store update AVC 编码器视频扩展": {
                    "status": "ok",
                    "output": "✅ 'AVC 编码器视频扩展' is already up to date\n",
                },
                "store update 移动设备": {
                    "status": "ok",
                    "output": "✅ '移动设备' is already up to date\n",
                },
            }
        )
        result = collect_store_updates(runner, 90)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["updates"], [])
        self.assertEqual(result["unverified"], [])
        self.assertEqual([check["update_available"] for check in result["checks"]], [False, False])
        self.assertEqual(result["discovery"]["output"], candidates)
        self.assertNotIn("Updates available (2 found)", result["output"])
        self.assertIn("AVC 编码器视频扩展：未发现更新", result["output"])
        self.assertIn("移动设备：未发现更新", result["output"])

    def test_store_unconfirmed_candidates_are_not_updates_or_current(self):
        for response, status in (
            ({"status": "ok", "exit_code": 0, "output": "Error: missing metadata"}, "failed"),
            ({"status": "ok", "output": "Unexpected response"}, "parse-error"),
            ({"status": "ok", "output": "🔄 Update available for 'Other'"}, "parse-error"),
            ({"status": "ok", "output": "✅ 'Other' is already up to date"}, "parse-error"),
            ({"status": "missing", "output": "not found"}, "missing"),
            ({"status": "timeout", "output": "Checking updates…"}, "timeout"),
            (
                {"status": "failed", "exit_code": 1, "output": "'Example' is already up to date"},
                "failed",
            ),
            (
                {
                    "status": "ok",
                    "output": "'Example' is already up to date\nUpdate available for 'Example'",
                },
                "parse-error",
            ),
        ):
            with self.subTest(response=response):
                runner = FakeRunner(
                    {
                        "store updates": {
                            "status": "ok",
                            "output": "Updates available (1 found)\n"
                            "│ Name │ Publisher │ Version │\n│ Example │ Microsoft │ 1.2.3 │\n",
                        },
                        "store update Example": response,
                    }
                )
                result = collect_store_updates(runner, 90)
                self.assertEqual(result["status"], "partial")
                self.assertEqual(result["updates"], [])
                self.assertEqual(result["unverified"][0]["status"], status)
                self.assertIsNone(result["checks"][0]["update_available"])

    def test_store_keeps_only_confirmed_updates_in_mixed_results(self):
        runner = FakeRunner(
            {
                "store updates": {
                    "status": "ok",
                    "output": "Updates available (3 found)\n│ Name │ Publisher │ Version │\n"
                    "│ Current │ Microsoft │ 1 │\n│ Outdated │ Microsoft │ 2 │\n"
                    "│ Unknown │ Microsoft │ 3 │\n",
                },
                "store update Current": {
                    "status": "ok",
                    "output": "✅ 'Current' is already up to date",
                },
                "store update Outdated": {
                    "status": "ok",
                    "output": "🔄 Update available for 'Outdated'",
                },
                "store update Unknown": {"status": "ok", "output": "Error: missing metadata"},
            }
        )
        result = collect_store_updates(runner, 90)
        self.assertEqual(result["status"], "partial")
        self.assertEqual([item["name"] for item in result["updates"]], ["Outdated"])
        self.assertIsNone(result["updates"][0]["available"])
        self.assertEqual([item["name"] for item in result["unverified"]], ["Unknown"])

    def test_store_single_confirmation_failure_keeps_explicit_update_fact(self):
        runner = FakeRunner(
            {
                "store updates": {
                    "status": "ok",
                    "output": "│ Name │ Publisher │ Version │\n│ Example │ Microsoft │ 1 │\n",
                },
                "store update Example": {
                    "status": "failed",
                    "exit_code": 1,
                    "output": "🔄 Update available for 'Example'\n"
                    "Failed to read input in non-interactive mode.",
                },
            }
        )
        result = collect_store_updates(runner, 90)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["checks"][0]["status"], "partial")
        self.assertEqual(result["updates"][0]["name"], "Example")
        self.assertEqual(result["unverified"], [])

    def test_store_verification_stops_at_shared_timeout_and_keeps_valid_results(self):
        runner = FakeRunner(
            {
                "store updates": {
                    "status": "ok",
                    "output": "│ Name │ Publisher │ Version │\n"
                    "│ First │ Microsoft │ 1 │\n│ Second │ Microsoft │ 2 │\n",
                },
                "store update First": {"status": "ok", "output": "Update available for 'First'"},
            }
        )
        with patch("dev_tools.report_store.time.monotonic", side_effect=[0, 0.75, 2, 2, 2]):
            result = collect_store_updates(runner, 1)
        self.assertEqual(runner.calls, [["store", "updates"], ["store", "update", "First"]])
        self.assertEqual(runner.options[1]["timeout"], 0.25)
        self.assertEqual(result["updates"][0]["name"], "First")
        self.assertEqual(result["unverified"][0]["status"], "timeout")
        self.assertEqual(result["status"], "partial")

    def test_store_rejects_option_names_and_ambiguous_display_names(self):
        for rows in (
            "│ --apply │ Microsoft │ 1 │\n",
            "│ Example │ One │ 1 │\n│ Example │ Two │ 2 │\n",
        ):
            with self.subTest(rows=rows):
                runner = FakeRunner(
                    {
                        "store updates": {
                            "status": "ok",
                            "output": "│ Name │ Publisher │ Version │\n" + rows,
                        }
                    }
                )
                result = collect_store_updates(runner, 90)
                self.assertEqual(runner.calls, [["store", "updates"]])
                self.assertEqual(result["updates"], [])
                self.assertTrue(result["unverified"])

    def test_store_no_candidates_does_not_start_single_queries(self):
        runner = FakeRunner(
            {"store updates": {"status": "ok", "output": "All apps are up to date"}}
        )
        result = collect_store_updates(runner, 90)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["updates"], [])
        self.assertEqual(runner.calls, [["store", "updates"]])

    def test_store_confirmation_summary_uses_selected_language(self):
        runner = FakeRunner(
            {
                "store updates": {
                    "status": "ok",
                    "output": "│ Name │ Publisher │ Version │\n│ Example │ Microsoft │ 1 │\n",
                },
                "store update Example": {
                    "status": "ok",
                    "output": "Update available for 'Example'",
                },
            }
        )
        with language_scope("en"):
            result = collect_store_updates(runner, 90)
        self.assertNotRegex(result["output"] + result["coverage_note"], r"[\u4e00-\u9fff]")
        self.assertIn("Example: 1 → Unknown", result["output"])

    def test_store_disabled_refresh_does_not_query_or_verify(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('[report]\ncollectors = ["store"]\n', encoding="utf-8")
            settings = load_settings(path)
            runner = FakeRunner()
            with patch("dev_tools.report.os.name", "nt"):
                value = collect_report(settings=settings, refresh=False, runner=runner)
            self.assertEqual(value["collectors"]["store_updates"]["status"], "skipped")
            self.assertEqual(runner.calls, [])

    def test_runner_honors_shorter_query_timeout(self):
        result = Runner(10).run([sys.executable, "-c", "import time; time.sleep(2)"], timeout=0.1)
        self.assertEqual(result["status"], "timeout")

    def test_missing_snap_inside_wsl_is_reported_as_missing(self):
        runner = FakeRunner({"snap": {"status": "failed", "exit_code": 127, "output": "not found"}})
        value = collect_report("/nonexistent/report.json", runner=runner)
        for name in ("snap_inventory", "snap_updates"):
            self.assertEqual(value["collectors"][name]["status"], "missing")
            self.assertNotIn("updates", value["collectors"][name])

    def test_snap_revision_updates_preserve_installed_and_available_versions(self):
        runner = FakeRunner(
            {
                "snap list": {
                    "status": "ok",
                    "output": "Name Version Rev Tracking\ncore22 20260824 2900 latest/stable\n",
                },
                "snap refresh --list": {
                    "status": "ok",
                    "output": "Name Version Rev Size\ncore22 20260824 2955 70MB\n",
                },
            }
        )
        value = collect_report("/nonexistent/report.json", runner=runner)
        snaps = value["collectors"]["snap_updates"]
        self.assertEqual(snaps["status"], "updates")
        item = snaps["updates"][0]
        self.assertEqual(item["installed"], item["available"])
        self.assertEqual((item["installed_revision"], item["available_revision"]), ("2900", "2955"))
        self.assertTrue(any(c[-3:] == ["snap", "refresh", "--list"] for c in runner.calls))

    def test_snap_inventory_failure_retains_partial_update_result(self):
        runner = FakeRunner(
            {
                "snap list": {"status": "timeout", "output": ""},
                "snap refresh --list": {
                    "status": "ok",
                    "output": "Name Version Rev Size\ncore22 20260824 2955 70MB\n",
                },
            }
        )
        value = collect_report("/nonexistent/report.json", runner=runner)
        snaps = value["collectors"]["snap_updates"]
        self.assertEqual(snaps["status"], "partial")
        self.assertIsNone(snaps["updates"][0]["installed"])
        self.assertEqual(snaps["updates"][0]["available"], "20260824")

    def test_only_successful_empty_rustup_check_means_no_updates(self):
        for output in ("", " \r\n"):
            result = {"status": "ok", "exit_code": 0, "output": output}
            query_rustup_updates(result)
            self.assertEqual((result["status"], result["updates"]), ("ok", []))
        for code in (1, 100):
            result = {"status": "failed", "exit_code": code, "output": ""}
            query_rustup_updates(result)
            self.assertEqual(result["status"], "failed")
            self.assertNotIn("updates", result)
        result = {"status": "ok", "exit_code": 0, "output": "unrecognized"}
        query_rustup_updates(result)
        self.assertEqual(result["status"], "parse-error")

    def test_rustup_update_exit_code_and_mixed_failed_results(self):
        result = {"status": "failed", "exit_code": 100, "output": "rustup - up to date : 1.29.1\n"}
        query_rustup_updates(result)
        self.assertEqual(result["status"], "parse-error")
        self.assertNotIn("updates", result)
        output = (
            "stable-x86_64-unknown-linux-gnu - update available: "
            "1.98.1 (old 2026-09-01) -> 1.99.0 (new 2026-09-28)\n"
            "rustup - up to date : 1.29.1\n"
        )
        result = {"status": "failed", "exit_code": 100, "output": output}
        query_rustup_updates(result)
        self.assertEqual(result["status"], "updates")
        self.assertEqual(result["updates"][0]["available"], "1.99.0")
        result = {"status": "failed", "exit_code": 1, "output": output + "error: unavailable"}
        query_rustup_updates(result)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(result["updates"]), 1)

    def test_windows_and_wsl_update_queries_are_isolated(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(
                '[wsl]\ndistro = "TestDistro"\n[report]\n'
                'collectors = ["mise", "snap", "rustup", "wsl"]\n',
                encoding="utf-8",
            )
            settings = load_settings(path)
            runner = FakeRunner()
            with (
                patch("dev_tools.report.os.name", "nt"),
                patch.dict("os.environ", {"DEV_TOOLS_DISTRO": ""}),
            ):
                value = collect_report(settings=settings, runner=runner)
            self.assertIn(
                ["wsl.exe", "-d", "TestDistro", "--exec", "mise", "outdated", "--json"],
                runner.calls,
            )
            self.assertIn("wsl_rustup_updates", value["collectors"])
            snap = next(c for c in runner.calls if "snap" in c and "--list" in c)
            self.assertEqual(snap[:4], ["wsl.exe", "-d", "TestDistro", "--exec"])
            self.assertNotIn("store_updates", value["collectors"])

    def test_unknown_update_responses_are_not_reported_as_current(self):
        for parser, output in (
            (mise_updates, "[]"),
            (mise_updates, '{"node":{"current":"1"}}'),
            (store_packages, "Service unavailable"),
            (rustup_updates, "Unexpected response"),
        ):
            result = {"status": "ok", "exit_code": 0, "output": output}
            query_updates(result, parser)
            self.assertEqual(result["status"], "parse-error")
            self.assertNotIn("updates", result)

    def test_runner_only_supplies_explicit_noninteractive_input(self):
        result = Runner(5).run(
            [sys.executable, "-c", "import sys; print(repr(sys.stdin.read()))"], input="n\n"
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["output"].strip(), "'n\\n'")

    def test_utf8_output(self):
        self.assertEqual(decode_output("软件检查".encode()), "软件检查")

    def test_redaction(self):
        self.assertNotIn("mysecret", scrub("password=mysecret https://user:pass@example.com/repo"))
        self.assertNotIn("example.com", scrub("git@example.com:repo"))


if __name__ == "__main__":
    unittest.main()
