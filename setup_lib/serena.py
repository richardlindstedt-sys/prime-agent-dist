"""Install the pinned Serena, a code navigation server, for the selected user.

It gets its own Python environment, away from a Serena that the user installed.
The packages come from PyPI; every download must match a hash in this repository.
Setup works without it: a failure here is a warning, and running setup again
continues. `start_serena.py` of the code-navigation skill starts it. The web
servers (web.py) are installed the same way, with `environment`.
"""

import hashlib
import os
from pathlib import Path
import subprocess

from . import core, version


SOURCE = Path(__file__).resolve().parent.parent / "serena"
FILES = ("requirements.txt", "build-requirements.txt")
FOLDER = ".local/share/prime-agent-serena"
PYTHON = ">=3.12,<3.14"
MARKER = "installed"


def run(command, home, name, env=None):
    """Run a fixed command for the program `name`; return its output."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed commands, no shell
            command,
            env=dict(os.environ, HOME=str(home), **(env or {})),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise core.SetupError(f"cannot run {Path(command[0]).name}: {exc}") from exc
    if done.returncode:
        lines = (done.stderr or done.stdout).strip().splitlines()[-8:]
        raise core.SetupError("\n".join([f"{name} was not installed:", *lines]))
    return done.stdout


def environment(home, *, name, folder, pins, sync, works, env=None, finish=None):
    """Install pins[0] into <folder>/venv; return "unchanged" or "installed".

    The marker keeps the hash of all pin files, so an unchanged second run does
    nothing. `sync` are more options of `uv pip sync`, `works(folder)` says whether
    the installation can be used, and `finish(folder)` runs after the packages;
    when it returns False, no marker is written, so that the next run checks again.
    """
    home = Path(home)
    os.close(core._open_home(home, reject_repo=True))
    folder = home / folder
    wanted = hashlib.sha256(b"".join(path.read_bytes() for path in pins)).hexdigest()
    marker, venv = folder / MARKER, folder / "venv"
    try:
        current = marker.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        current = None
    works_now = works(folder)
    if works_now and current == wanted:
        return "unchanged"
    uv = version.trusted_launcher("uv") or str(home / ".local/bin/uv")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Without the marker, an interrupted update is not started.
    marker.unlink(missing_ok=True)
    if not works_now:
        uv_venv = [uv, "venv", "--quiet", "--clear", "--python", PYTHON, str(venv)]
        run(uv_venv, home, name, env)
    pip = ("pip", "sync", "--quiet", "--python", str(venv), "--require-hashes")
    run([uv, *pip, *sync, str(pins[0])], home, name, env)
    complete = finish(folder) if finish is not None else True
    if not works(folder):
        raise core.SetupError(f"{name} was installed but does not start")
    if complete is not False:
        marker.write_text(wanted + "\n", encoding="ascii")
    return "installed"


def install(home):
    """Return "unchanged" or "installed"."""
    home = Path(home)
    # Without SERENA_HOME, any command of Serena creates ~/.serena.
    env = {"SERENA_HOME": str(home / FOLDER / "home")}
    names = [SOURCE / name for name in FILES]

    def works(folder):
        try:
            run([str(folder / "venv/bin/serena"), "--version"], home, "Serena", env)
        except core.SetupError:
            return False
        return True

    return environment(
        home,
        name="Serena",
        folder=FOLDER,
        pins=names,
        sync=(
            *("--only-binary", ":all:", "--no-binary", "proxy-tools"),
            *("--build-constraints", str(names[1])),
        ),
        works=works,
        env=env,
    )
