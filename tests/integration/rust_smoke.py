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
import tomllib
from pathlib import Path

COOPERATIVE_EXIT = r"""
fn can_close() -> bool {
    use std::sync::atomic::{AtomicBool, Ordering};
    static ASKED: AtomicBool = AtomicBool::new(false);
    shared::MSG != b"v1" || ASKED.swap(true, Ordering::SeqCst)
}
#[cfg(windows)]
fn listen() {
    #[link(name="user32")]
    extern "system" {
        fn CreateWindowExA(ex:u32, class:*const u8, title:*const u8, style:u32,
            x:i32,y:i32,w:i32,h:i32,parent:usize,menu:usize,module:usize,data:usize) -> usize;
        fn GetMessageA(msg:*mut usize, window:usize, first:u32, last:u32) -> i32;
    }
    unsafe {
        // Off-screen, no activation, no taskbar entry.
        let window = CreateWindowExA(0x08000080, b"STATIC\0".as_ptr(), b"smoke\0".as_ptr(),
            0x90000000, -9000,-9000,1,1,0,0,0,0);
        assert_ne!(window, 0);
        let mut msg = [0usize; 12];
        while GetMessageA(msg.as_mut_ptr(), window, 0x10, 0x10) > 0 {
            if can_close() { break; }
        }
        std::process::exit(0);
    }
}
#[cfg(unix)]
fn listen() {
    extern "C" {
        fn signal(sig:i32, handler:extern "C" fn(i32)) -> usize;
        fn _exit(status:i32) -> !;
    }
    extern "C" fn close(_:i32) { if can_close() { unsafe { _exit(0) } } }
    unsafe { signal(15, close); }
}
"""


def smoke(*, safe=False):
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
        if safe:
            code = COOPERATIVE_EXIT + code.replace(
                "fn main() {", "fn main() { std::thread::spawn(listen);"
            )
        main.write_text(code)
        invoke("init", "--toolchain", "system", "--name", name)
        if safe:
            sys.path.insert(0, str(repository / "src"))
            from dev_tools.projects.config import render_toml

            config = source / "dev-tools.toml"
            raw = tomllib.loads(config.read_text(encoding="utf-8"))
            raw["discovery"] = "manual"
            raw["services"]["rust-api"].update(command=["{artifact}"], restart="never")
            raw["builds"]["rust-api"]["restart_artifact"] = "target/debug/server{exe}"
            config.write_text(render_toml(raw), encoding="utf-8")
        invoke("register", ".")
        try:
            plan = invoke("check")
            assert plan["ready"] and not (source / "Cargo.lock").exists()
            invoke("start")
            first = await_version(b"v1")
            assert (source / "Cargo.lock").is_file()
            assert (source / "target").exists() == (platform == "win")
            if safe:
                library.write_text('compile_error!("expected smoke failure");')
                deadline = time.monotonic() + 45
                while not (invoke("status").get("recovery") or {}).get("error"):
                    assert time.monotonic() < deadline, "did not observe failed build"
                    time.sleep(0.5)
                with socket.create_connection(("127.0.0.1", port), timeout=1) as connection:
                    assert connection.recv(32) == b"v1"
                assert invoke("status")["services"]["rust-api"]["pid"] == first
                library.write_text('pub const MSG: &[u8] = b"declined";\n')
                deadline = time.monotonic() + 75
                while not (invoke("status").get("recovery") or {}).get("deferred_inputs"):
                    assert time.monotonic() < deadline, "did not observe deferred restart"
                    time.sleep(0.5)
                assert invoke("status")["services"]["rust-api"]["pid"] == first
                with socket.create_connection(("127.0.0.1", port), timeout=1) as connection:
                    assert connection.recv(32) == b"v1"
            library.write_text('pub const MSG: &[u8] = b"v22";\n')
            second = await_version(b"v22")
            main.write_text(code.replace("write_all(shared::MSG)", 'write_all(b"v333")'))
            third = await_version(b"v333")
            assert len({first, second, third}) == 3
            print(
                platform,
                "safe restart" if safe else "default",
                "Cargo.lock, shared library and binary reload passed",
                first,
                second,
                third,
            )
        finally:
            invoke("stop")
            invoke("unregister")


if __name__ == "__main__":
    smoke(safe="--safe" in sys.argv)
