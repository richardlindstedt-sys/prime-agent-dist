"""Install the pinned Serena, a code navigation server, for the selected user.

It gets its own Python environment, away from a Serena that the user installed.
The packages come from PyPI; every download must match a hash in this repository.
Setup works without it: a failure here is a warning, and running setup again
continues. `start_serena.py` of the code-navigation skill starts it. The web
servers (web.py) are installed the same way, with `environment` and `download`.

Serena installs some language servers itself at their first use, in whatever
version npm or the PowerShell Gallery has then. language-servers.json pins them:
setup installs each one whose programs are there (node and npm, or pwsh) into the
folder where Serena looks, and marks the folder with the hash of its pin.
start_serena.py serves these languages only once that mark is there.
"""

import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import urllib.request
import zipfile

from . import core, version


SOURCE = Path(__file__).resolve().parent.parent / "serena"
FILES = ("requirements.txt", "build-requirements.txt")
SERVERS = SOURCE / "language-servers.json"
FOLDER = ".local/share/prime-agent-serena"
# Where Serena keeps the language servers, with SERENA_HOME=<FOLDER>/home.
STATIC = "home/language_servers/static"
PYTHON = ">=3.12,<3.14"
MARKER = "installed"
PINNED = ".prime-agent-pinned"  # start_serena.py looks for it too


def run(command, home, name, env=None, cwd=None):
    """Run a fixed command for the program `name`; return its output."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed commands, no shell
            command,
            env=dict(os.environ, HOME=str(home), **(env or {})),
            cwd=cwd,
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


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise OSError("the download was redirected away from HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch(url):
    return urllib.request.build_opener(_HttpsOnly).open(url, timeout=60)


def download(pin, target):
    """Download pin["url"] into the new file target; check its size and SHA-256."""
    digest, size = hashlib.sha256(), 0
    try:
        with _fetch(pin["url"]) as source, open(target, "xb") as file:
            while chunk := source.read(1024 * 1024):
                size += len(chunk)
                if size > pin["size"]:
                    break
                digest.update(chunk)
                file.write(chunk)
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise core.SetupError(f"cannot download {pin['url']}: {exc}") from exc
    if size != pin["size"] or digest.hexdigest() != pin["sha256"]:
        raise core.SetupError(f"{pin['url']} does not match its pinned size and hash")


def unpack(archive, target):
    """Unpack a zip file into the new folder target with the modes of the archive.

    Links and paths that lead out of target are refused.
    """
    target.mkdir(mode=0o755)
    root = target.resolve()
    with zipfile.ZipFile(archive) as bundle:
        for item in bundle.infolist():
            path = (root / item.filename).resolve()
            mode = item.external_attr >> 16
            if root not in path.parents or stat.S_ISLNK(mode):
                raise core.SetupError(f"unsafe entry in the download: {item.filename}")
            if item.is_dir():
                path.mkdir(mode=0o755, parents=True, exist_ok=True)
                continue
            path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            with bundle.open(item) as source, open(path, "xb") as file:
                shutil.copyfileobj(source, file, 1024 * 1024)
            path.chmod(stat.S_IMODE(mode) & 0o755 or 0o644)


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


def _programs(pin):
    """What Serena needs for this server, and setup to install it."""
    return ("node", "npm") if "lock" in pin else ("pwsh",)


def _install_server(home, name, pin, env):
    """Install one pinned language server; return whether it changed.

    A folder without the mark of this pin, also one that Serena filled itself, is
    built again next to it and then replaced.
    """
    target = home / FOLDER / STATIC / pin["folder"]
    mark = hashlib.sha256(json.dumps(pin, sort_keys=True).encode()).hexdigest()
    try:
        current = (target / PINNED).read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        current = None
    if current == mark and (target / pin["program"]).exists():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    new, old = (target.with_name(f".{target.name}.{end}") for end in ("new", "old"))
    shutil.rmtree(new, ignore_errors=True)
    shutil.rmtree(old, ignore_errors=True)
    try:
        if "lock" in pin:
            new.mkdir()
            files = {"package.json": pin["package"], "package-lock.json": pin["lock"]}
            for file, data in files.items():
                (new / file).write_text(json.dumps(data, indent=2) + "\n", "utf-8")
            # npm ci checks each package against the lock. Its cache stays out of the
            # home, and it writes no log, which would be in that cache.
            with tempfile.TemporaryDirectory(prefix="prime-agent-npm-") as cache:
                npm = {
                    **(env or {}),
                    "npm_config_cache": cache,
                    "npm_config_logs_max": "0",
                    "npm_config_update_notifier": "false",
                }
                ci = ["ci", "--ignore-scripts", "--no-audit", "--no-fund"]
                run([shutil.which("npm") or "npm", *ci], home, name, npm, cwd=new)
        else:
            archive = target.with_name(f".{target.name}.download")
            archive.unlink(missing_ok=True)
            try:
                download(pin, archive)
                unpack(archive, new)
            finally:
                archive.unlink(missing_ok=True)
        if not (new / pin["program"]).exists():
            raise core.SetupError(f"it has no {pin['program']}")
        (new / PINNED).write_text(mark + "\n", encoding="ascii")
        if os.path.lexists(target):
            target.rename(old)
        new.rename(target)
    except (OSError, zipfile.BadZipFile) as exc:
        raise core.SetupError(str(exc)) from exc
    finally:
        shutil.rmtree(new, ignore_errors=True)
        shutil.rmtree(old, ignore_errors=True)
    return True


def language_servers(home, env=None):
    """Install the pinned language servers whose programs are on PATH.

    Return whether one changed, and a warning for each one that failed: Serena
    works without it, and the next run tries again.
    """
    pins = json.loads(SERVERS.read_text(encoding="utf-8"))["servers"]
    changed, warnings = False, []
    for name, pin in pins.items():
        if not all(shutil.which(program) for program in _programs(pin)):
            continue
        try:
            changed = _install_server(Path(home), name, pin, env) or changed
        except core.SetupError as exc:
            # One line; run() starts its message with the same words.
            reason = str(exc).removeprefix(f"{name} was not installed:")
            reason = " ".join(reason.split())
            warnings.append(f"{name} was not installed: {reason}; run setup again")
    return changed, warnings


def install(home):
    """Return "unchanged" or "installed", and the warnings of the language servers."""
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

    status = environment(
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
    changed, warnings = language_servers(home, env)
    return ("installed" if changed else status), warnings
