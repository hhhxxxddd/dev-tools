import os
import sys

from . import __version__


def main():
    args = sys.argv[1:]
    native = "win" if os.name == "nt" else "wsl"
    if args[:2] == ["-e", native]:
        args = args[2:]
    if args in (["-v"], ["--version"]):
        print(f"dev-tools {__version__}")
        return

    from .cli import main as dispatch

    dispatch()


if __name__ == "__main__":
    main()
