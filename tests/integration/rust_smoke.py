"""Exercise generated Cargo workflows with a native, dependency-free Rust server."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def smoke():
    platform = "win" if os.name == "nt" else "wsl"
    repository = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(prefix="dev-tools-rust-") as tmp:
        root = Path(tmp)
        source = root / "cargo workspace"
        controller = root / "controller"
        for name in ("scripts", "src/dev_tools"):
            shutil.copytree(
                repository / name, controller / name, ignore=shutil.ignore_patterns("__pycache__")
            )
        binding = ".host-python.win" if platform == "win" else ".host-python"
        (controller / binding).write_text(sys.executable + "\n", encoding="utf-8")
        entry = (
            [
                "pwsh",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(controller / "scripts/dev-tools.ps1"),
            ]
            if platform == "win"
            else ["bash", str(controller / "scripts/dev-tools")]
        )
        env = dict(
            os.environ,
            DEV_TOOLS_REGISTRY_ROOT=str(root / "registry"),
            DEV_TOOLS_STATE_ROOT=str(root / "state"),
            DEV_TOOLS_CACHE_ROOT=str(root / "cache"),
            DEV_TOOLS_TEST_TRANSIENT="1",
            CARGO_NET_OFFLINE="true",
        )
        name = root.name.lower().replace("_", "-")

        def invoke(*args):
            result = subprocess.run(
                [*entry, "-e", platform, *args, "--json"],
                cwd=source,
                check=False,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=120,
            )
            if result.returncode:
                raise AssertionError(f"{args}: {result.stdout}\n{result.stderr}")
            return json.loads(result.stdout)

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        def await_version(version):
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1) as connection:
                        if connection.recv(32) == version:
                            status = invoke("status")
                            if status["ready"]:
                                return status["services"]["rust-api"]["pid"]
                except OSError:
                    pass
                time.sleep(0.5)
            raise AssertionError(invoke("status"))

        for crate in ("api", "shared"):
            (source / crate / "src").mkdir(parents=True)
            extra = (
                '[[bin]]\nname="server"\npath="src/main.rs"\n[dependencies]\nshared = {path="../shared"}\n'
                if crate == "api"
                else ""
            )
            (source / crate / "Cargo.toml").write_text(
                f'[package]\nname="{crate}"\nversion="0.1.0"\nedition="2021"\n{extra}',
                encoding="utf-8",
            )
        (source / "Cargo.toml").write_text('[workspace]\nmembers=["api","shared"]\nresolver="2"\n')
        library = source / "shared/src/lib.rs"
        library.write_text('pub const MSG: &[u8] = b"v1";\n')
        main = source / "api/src/main.rs"
        code = """use std::{io::Write,net::TcpListener};
fn main() {
    let server = TcpListener::bind("127.0.0.1:PORT").unwrap();
    for mut socket in server.incoming().flatten() { let _ = socket.write_all(shared::MSG); }
}
""".replace("PORT", str(port))
        main.write_text(code)
        invoke("init", "--toolchain", "system", "--name", name)
        invoke("register", ".")
        try:
            plan = invoke("check")
            assert plan["ready"] and not (source / "Cargo.lock").exists()
            invoke("start")
            first = await_version(b"v1")
            assert (source / "Cargo.lock").is_file()
            assert (source / "target").exists() == (platform == "win")
            library.write_text('pub const MSG: &[u8] = b"v22";\n')
            second = await_version(b"v22")
            main.write_text(code.replace("shared::MSG", 'b"v333"'))
            third = await_version(b"v333")
            assert len({first, second, third}) == 3
            print(
                platform,
                "Cargo.lock, shared library and binary reload passed",
                first,
                second,
                third,
            )
        finally:
            invoke("stop")
            invoke("unregister")


if __name__ == "__main__":
    smoke()
