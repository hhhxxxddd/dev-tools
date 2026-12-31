"""Native C executable, no framework or package manager. Pass the compiler argv if needed."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from dev_tools.projects.config import render_toml

APP = r"""
#include <stdio.h>
#include <stdlib.h>
#ifdef _WIN32
#include <windows.h>
#else
#include <signal.h>
#include <unistd.h>
static void quit(int sig) { _exit(0); }
#endif
int main(void) {
#ifdef FAIL
    return 9;
#endif
#ifdef _WIN32
    HWND window = CreateWindowExA(WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW, "STATIC", "test",
        WS_POPUP | WS_VISIBLE, -9000,-9000,1,1,NULL,NULL,NULL,NULL);
    if (!window) return 2;
#else
    signal(SIGTERM, quit);
#endif
    FILE *file = fopen(getenv("DEV_TOOLS_READY_FILE"), "w");
    if (!file) return 3;
    fprintf(file, "{\"instance\":\"%s\",\"generation\":\"%s\"}",
        getenv("DEV_TOOLS_INSTANCE_ID"), getenv("DEV_TOOLS_GENERATION"));
    fclose(file);
#ifdef _WIN32
    MSG msg;
    GetMessageA(&msg, window, WM_CLOSE, WM_CLOSE);
#else
    for (;;) pause();
#endif
    return 0;
}
"""


def smoke(compiler):
    platform = "win" if os.name == "nt" else "wsl"
    with tempfile.TemporaryDirectory(prefix="native-test-") as directory:
        root = Path(directory)
        source = root / "input"
        source.mkdir()
        env = dict(
            os.environ,
            PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"),
            DEV_TOOLS_REGISTRY_ROOT=str(root / "registry"),
            DEV_TOOLS_STATE_ROOT=str(root / "state"),
            DEV_TOOLS_CACHE_ROOT=str(root / "cache"),
            DEV_TOOLS_TEST_TRANSIENT="1",
        )
        (source / "app.c").write_text(APP, encoding="utf-8")
        for output, flags in (("good.bin", []), ("bad.bin", ["-DFAIL"])):
            subprocess.run(
                [*compiler, "app.c", *flags, "-o", output], cwd=source, check=True, timeout=60
            )
        # Materialize a selected fixture in the external build directory.
        selection = source / "version.txt"
        selection.write_text("good")
        build = """import os, shutil, sys
from pathlib import Path
target = Path(sys.argv[1])
assert target == Path(os.environ["DEV_TOOLS_BUILD_DIR"])
assert Path(os.environ["DEV_TOOLS_STATE_DIR"]).parent.name == os.environ["DEV_TOOLS_PROJECT_ID"]
shutil.copy("bad.bin" if Path("version.txt").read_text() == "bad" else "good.bin", target / ("app.exe" if os.name == "nt" else "app"))
"""
        raw = {
            "schema": 1,
            "name": root.name.lower().replace("_", "-"),
            "toolchain": "system",
            "tasks": {
                "compile": {
                    "role": "build",
                    "command": [sys.executable, "-c", build, "{build_dir}"],
                }
            },
            "services": {
                "app": {
                    "command": ["{artifact}"],
                    "restart": "never",
                    "health": {"ready_file": True},
                }
            },
            "builds": {
                "app": {
                    "watch": ["version.txt"],
                    "extensions": [".txt"],
                    "source_task": "compile",
                    "resource_task": "compile",
                    "structural_task": "compile",
                    "restart_artifact": "{build_dir}/app{exe}",
                }
            },
        }
        (source / "dev-tools.toml").write_text(render_toml(raw), encoding="utf-8")

        def invoke(*args):
            result = subprocess.run(
                [sys.executable, "-m", "dev_tools", "-e", platform, *args, "--json"],
                check=False,
                cwd=source,
                env=env,
                text=True,
                capture_output=True,
                encoding="utf-8",
                timeout=100,
            )
            if result.returncode:
                raise AssertionError((args, result.stdout, result.stderr))
            return json.loads(result.stdout)

        def wait_for(condition):
            deadline = time.monotonic() + 60
            while True:
                status = invoke("status")
                if condition(status):
                    return status
                if time.monotonic() >= deadline:
                    raise AssertionError(status)
                time.sleep(0.4)

        invoke("register", ".")
        try:
            invoke("start")
            first = invoke("status")["services"]["app"]
            assert first["ready"]
            # Expand the scope while paused. Existing files and the first
            # native sync must not replace the running application.
            assert invoke("build", "--pause")["build_paused"]
            asset = source / "icon.svg"
            asset.write_text("initial")
            raw["builds"]["app"].update(
                watch=["version.txt", "icon.svg"], extensions=[".txt", ".svg"]
            )
            (source / "dev-tools.toml").write_text(render_toml(raw), encoding="utf-8")
            wait_for(lambda s: s["build_paused"] and not s["prepared"])
            assert not invoke("build", "--resume")["build_paused"]
            adopted = wait_for(lambda s: s["ready"] and s["prepared"])
            assert not adopted["maintenance_error"]
            for key in ("pid", "instance", "generation"):
                assert adopted["services"]["app"][key] == first[key]
            asset.write_text("edited asset")
            switched = wait_for(
                lambda s: s["ready"] and s["services"]["app"]["generation"] != first["generation"]
            )
            first = switched["services"]["app"]
            print(platform, "watch filters reloaded in place; new asset edit switched the app")
            assert invoke("build", "--pause")["build_paused"]
            for version in ("edit1", "edit2", "bad"):
                selection.write_text(version)
            time.sleep(4)
            paused = invoke("status")
            assert (
                paused["build_paused"]
                and paused["services"]["app"]["instance"] == first["instance"]
            )
            assert not invoke("build", "--resume")["build_paused"]
            result = wait_for(lambda s: (s.get("recovery") or {}).get("rollback"))
            restored = result["services"]["app"]
            rollback = result["recovery"]["rollback"]["app"]
            assert restored["ready"] and restored["instance"] != first["instance"]
            assert restored["generation"] == first["generation"] == rollback["restored_generation"]
            assert rollback["failed_generation"] != restored["generation"]
            selection.write_text("fixed")
            final = wait_for(
                lambda s: s["ready"] and s["services"]["app"]["generation"] != first["generation"]
            )
            assert final["services"]["app"]["health"] == "healthy"
            print(platform, "C application: pause/resume, readiness, rollback and recovery passed")
        finally:
            invoke("stop")
            invoke("unregister")


if __name__ == "__main__":
    smoke(sys.argv[1:] or ["gcc"])
