#!/usr/bin/env python3
"""Preview or install the portable setup, with internal bootstrap commands.

Linux only. Preview and install require an existing .prime and do not download
software. Bootstrap, serena and web install pinned tools under .local. Stop other
writers before changing the selected home; hostile concurrent changes are not
supported.
"""

import sys
import os
import stat

if not stat.S_ISCHR(os.lstat("/dev/null").st_mode):
    raise RuntimeError("a character-device /dev/null is required for isolated imports")
sys.dont_write_bytecode = True
sys.pycache_prefix = "/dev/null"

import argparse
import importlib.machinery
import importlib.util
import json
from pathlib import Path


def _deny_sourceless(*_args, **_kwargs):
    raise ImportError("sourceless bytecode imports are not supported")


setattr(importlib.machinery.SourcelessFileLoader, "get_code", _deny_sourceless)

# Isolated Python omits the script directory. Load only this package, without
# adding arbitrary peer modules to the interpreter's import search path.
package_dir = Path(__file__).resolve().parent / "setup_lib"
package_spec = importlib.util.spec_from_file_location(
    "setup_lib",
    package_dir / "__init__.py",
    submodule_search_locations=[str(package_dir)],
)
if package_spec is None or package_spec.loader is None:
    raise RuntimeError("cannot load installer support package")
package = importlib.util.module_from_spec(package_spec)
sys.modules["setup_lib"] = package
package_spec.loader.exec_module(package)

from setup_lib.core import SetupError
from setup_lib import agent_bootstrap, direct_install, kernel, serena, version, web


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("preview", "install"):
        command = commands.add_parser(
            name,
            help="show selected writes"
            if name == "preview"
            else "directly install selected setup",
        )
        command.add_argument(
            "--home", required=True, help="absolute home; .prime must exist"
        )
        if name == "install":
            command.add_argument(
                "--confirm-stopped",
                action="store_true",
                help="accepted for compatibility; stop other writers before installation",
            )
    for name in ("bootstrap", "prepare-home", "kernel", "serena", "web"):
        command = commands.add_parser(name, help="internal setup launcher command")
        command.add_argument("--home", required=True, help="absolute selected home")
    commands.add_parser("resolve-native", help="internal setup launcher command")
    args = parser.parse_args(argv)
    if not sys.platform.startswith("linux"):
        parser.error("this installer supports Linux only")
    payload = Path(__file__).resolve().parent / "payload" / "files"
    try:
        if args.command == "resolve-native":
            print(version.trusted_binary())
            return 0
        if args.command == "bootstrap":
            print(agent_bootstrap.bootstrap(args.home))
            return 0
        if args.command == "prepare-home":
            agent_bootstrap.prepare_home(args.home)
            return 0
        if args.command == "kernel":
            print(kernel.install(args.home))
            return 0
        if args.command == "serena":
            status, warnings = serena.install(args.home)
            print(status)
            for warning in warnings:
                print(warning, file=sys.stderr)
            return 0
        if args.command == "web":
            status, warning = web.install(args.home)
            print(status)
            if warning:
                print(warning, file=sys.stderr)
            return 0
        if args.command == "preview":
            result = direct_install.preview(args.home, payload)
        else:
            result = direct_install.install(
                args.home, payload, confirm_stopped=args.confirm_stopped
            )
        print(json.dumps(result, indent=2))
        return 0
    except (SetupError, OSError, version.VersionError) as exc:
        print(f"setup failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
