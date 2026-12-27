"""Install the pinned Serena, a code navigation server, for the selected user.

It gets its own Python environment, away from a Serena that the user installed.
The packages come from PyPI; every download must match a hash in this repository.
Setup works without it: a failure here is a warning, and running setup again
continues. `start_serena.py` of the code-navigation skill starts it.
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


def _run(command, home):
    try:
        done = subprocess.run(  # noqa: S603 - fixed commands, no shell
            command,
            # Without SERENA_HOME, any command of Serena creates ~/.serena.
            env=dict(
                os.environ, HOME=str(home), SERENA_HOME=str(home / FOLDER / "home")
            ),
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
        raise core.SetupError("\n".join(["Serena was not installed:", *lines]))
    return done.stdout


def _works(folder, home):
    try:
        _run([str(folder / "venv/bin/serena"), "--version"], home)
    except core.SetupError:
        return False
    return True


def install(home):
    """Return "unchanged" or "installed"."""
    home = Path(home)
    os.close(core._open_home(home, reject_repo=True))
    folder = home / FOLDER
    names = [SOURCE / name for name in FILES]
    wanted = hashlib.sha256(b"".join(path.read_bytes() for path in names)).hexdigest()
    marker, venv = folder / MARKER, folder / "venv"
    try:
        current = marker.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        current = None
    works = _works(folder, home)
    if works and current == wanted:
        return "unchanged"
    uv = version.trusted_launcher("uv") or str(home / ".local/bin/uv")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Without the marker, an interrupted update is not started.
    marker.unlink(missing_ok=True)
    if not works:
        _run([uv, "venv", "--quiet", "--clear", "--python", PYTHON, str(venv)], home)
    _run(
        [
            uv,
            *("pip", "sync", "--quiet", "--python", str(venv), "--require-hashes"),
            *("--only-binary", ":all:", "--no-binary", "proxy-tools"),
            *("--build-constraints", str(names[1]), str(names[0])),
        ],
        home,
    )
    if not _works(folder, home):
        raise core.SetupError("Serena was installed but does not start")
    marker.write_text(wanted + "\n", encoding="ascii")
    return "installed"
