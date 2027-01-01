"""Install the pinned Serena, a code navigation server, for the selected user.

It gets its own Python environment, away from a Serena that the user installed.
The packages come from PyPI; every download must match a hash in this repository.
Setup works without it: a failure here is a warning, and running setup again
continues. `start_serena.py` of the code-navigation skill starts it. The web
servers (web.py) are installed the same way, with `environment` and `download`.

Serena installs some language servers itself at their first use, in whatever
version npm, the PowerShell Gallery or GitHub has then. language-servers.json
pins them: setup installs each one whose programs are there (node and npm, or
pwsh) into the folder where Serena looks, and marks the folder with the hash of
its pin. PowerShell Editor Services is installed before PSScriptAnalyzer, which
lives inside its folder. start_serena.py serves these languages only once that
mark is there.
Serena runs Pyright with uvx, which would get it from PyPI, and the PyPI package
downloads Pyright from npm; start_serena.py runs the pinned one in its place.
Pyright always gets a pinned Node.js of its own (NODE), which installs and runs it
by its full path: Python works without node, and with any node of the user, which
it never replaces or shadows. The npm of that Node.js installs every other npm
server too, so the npm of the user never runs; node and npm still have to be on
PATH, because Serena checks for both.

uv gets a temporary cache: setup writes only below ~/.prime and ~/.local.
"""

import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile

from . import core, offline, safe_tar, version


SOURCE = Path(__file__).resolve().parent.parent / "serena"
FILES = ("requirements.txt", "build-requirements.txt")
SERVERS = SOURCE / "language-servers.json"
FOLDER = ".local/share/prime-agent-serena"
# Where Serena keeps the language servers, with SERENA_HOME=<FOLDER>/home.
STATIC = "home/language_servers/static"
PYTHON = ">=3.12,<3.14"
BUNDLED_PYTHON = "3.13"
MARKER = "installed"
PINNED = ".prime-agent-pinned"  # start_serena.py looks for it too
VERSION = "0123456789."  # what a folder such as "svelte-lsp-0.18.0" ends with
# The official archives, as in scripts/ci_tools.py; start_serena.py knows the folder.
NODE_FOLDER = "PyrightServer/node"
NODE = {
    machine: {
        "folder": NODE_FOLDER,
        "program": "bin/node",
        "url": f"https://nodejs.org/dist/v26.15.1/node-v26.15.1-linux-{arch}.tar.xz",
        "size": size,
        "sha256": sha256,
        "top": f"node-v26.15.1-linux-{arch}",
    }
    for machine, arch, size, sha256 in (
        (
            "x86_64",
            "x64",
            34979808,
            "382e7f8a496c242fcfa2063d23d7904cb5b0629a6cb059e26548f047511e41ae",
        ),
        (
            "aarch64",
            "arm64",
            33549536,
            "47740c479c839dec174bfffccda8207540211c4d33031759fa168472f2fa6420",
        ),
    )
}
NPM = "lib/node_modules/npm/bin/npm-cli.js"  # in the folder of Node.js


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
    bundle = offline.bundle()
    if bundle is not None:
        try:
            bundle.copy(pin["url"], target, size=pin["size"], sha256=pin["sha256"])
        finally:
            bundle.close()
        return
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


def untar(archive, target, top):
    """Unpack the folder top of a tar archive into the new folder target.

    safe_tar refuses links and paths that lead out of target, also on Python 3.11.0.
    """
    prefix = top + "/"

    def inside(name):
        name = name.removeprefix("./")
        if not name.startswith(prefix):
            raise core.SetupError(f"unsafe entry in the download: {name}")
        return name.removeprefix(prefix)

    def check(member):
        if member.name.rstrip("/") == top:
            return None
        changes = {"name": inside(member.name)}
        if member.islnk():
            changes["linkname"] = inside(member.linkname)
        return safe_tar.replace_member(member, **changes)

    target.mkdir(mode=0o755)
    with tarfile.open(archive) as bundle:
        try:
            safe_tar.extract(bundle, target, check=check)
        except (safe_tar.UnsafeMember, tarfile.TarError) as exc:
            raise core.SetupError(f"unsafe entry in the download: {exc}") from exc


def environment(
    home, *, name, folder, pins, sync, works, usable=None, env=None, finish=None
):
    """Install pins[0] into <folder>/venv; return "unchanged" or "installed".

    The marker keeps the hash of all pin files, so an unchanged second run does
    nothing. `sync` are more options of `uv pip sync`, `works(folder)` says whether
    the installation can be used, and `finish(folder)` runs after the packages;
    when it returns False, no marker is written, so that the next run checks again.
    When `works` needs more than the packages, `usable(folder)` says whether these
    run: they stay until the new ones are there, so that a failed download does not
    take them away.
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
    bundle = offline.bundle()
    if bundle is not None:
        try:
            wheels = str(bundle.wheels())
        finally:
            bundle.close()
    else:
        wheels = None
    works_now = works(folder)
    if works_now and current == wanted:
        return "unchanged"
    uv = version.trusted_launcher("uv") or str(home / ".local/bin/uv")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Without the marker, an interrupted update is not started.
    marker.unlink(missing_ok=True)
    if wheels is not None:
        python = _python_runtime(home, env)
        uv_venv = [
            uv,
            "venv",
            "--quiet",
            "--clear",
            "--offline",
            "--no-python-downloads",
            "--python",
            str(python),
            str(venv),
        ]
        pip = (
            "pip",
            "sync",
            "--quiet",
            "--python",
            str(venv),
            "--require-hashes",
            "--offline",
            "--no-index",
            "--find-links",
            wheels,
        )
    else:
        uv_venv = [uv, "venv", "--quiet", "--clear", "--python", PYTHON, str(venv)]
        pip = ("pip", "sync", "--quiet", "--python", str(venv), "--require-hashes")
        # Not with a bundle: its packages need its Python, and nothing is downloaded.
        works_now = works_now or (usable is not None and usable(folder))
    with tempfile.TemporaryDirectory(prefix="prime-agent-uv-") as cache:
        # Copies, not links into the cache, which goes away.
        uv_env = {**(env or {}), "UV_CACHE_DIR": cache, "UV_LINK_MODE": "copy"}
        if not works_now:
            run(uv_venv, home, name, uv_env)
        run([uv, *pip, *sync, str(pins[0])], home, name, uv_env)
    complete = finish(folder) if finish is not None else True
    if not works(folder):
        raise core.SetupError(f"{name} was installed but does not start")
    if complete is not False:
        marker.write_text(wanted + "\n", encoding="ascii")
    return "installed"


def _python_runtime(home, env=None):
    """Install the bundled Python persistently; return its program path."""
    pin = offline.PYTHON_RUNTIME.get(platform.machine())
    if pin is None:
        raise core.SetupError(f"there is no bundled Python for {platform.machine()}")
    target = home / FOLDER / pin["folder"]
    program = target / pin["program"]
    mark = hashlib.sha256(json.dumps(pin, sort_keys=True).encode()).hexdigest()
    marker = target.with_name(target.name + ".installed")
    try:
        current = marker.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        current = None
    if current == mark and program.is_file():
        try:
            _check_python(program, home, env)
            return program
        except core.SetupError:
            pass
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker.unlink(missing_ok=True)
    new, old = (target.with_name(f".{target.name}.{end}") for end in ("new", "old"))
    archive = target.with_name(f".{target.name}.download")
    shutil.rmtree(new, ignore_errors=True)
    shutil.rmtree(old, ignore_errors=True)
    archive.unlink(missing_ok=True)
    try:
        download(pin, archive)
        untar(archive, new, pin["top"])
        if not (new / pin["program"]).is_file():
            raise core.SetupError(f"the bundled Python has no {pin['program']}")
        _check_python(new / pin["program"], home, env)
        if os.path.lexists(target):
            target.rename(old)
        new.rename(target)
        marker.write_text(mark + "\n", encoding="ascii")
    except (OSError, zipfile.BadZipFile, tarfile.TarError) as exc:
        raise core.SetupError(str(exc)) from exc
    finally:
        archive.unlink(missing_ok=True)
        shutil.rmtree(new, ignore_errors=True)
        shutil.rmtree(old, ignore_errors=True)
    return program


def _check_python(program, home, env=None):
    version = run([str(program), "--version"], home, "Python", env).strip()
    if not version.startswith(f"Python {BUNDLED_PYTHON}"):
        raise core.SetupError(
            f"the bundled Python is {version or 'unknown'}, "
            f"expected Python {BUNDLED_PYTHON}"
        )


def _programs(pin):
    """What Serena needs to run this server: node and npm, or pwsh."""
    return ("node", "npm") if "lock" in pin else ("pwsh",)


def _install_server(home, name, pin, env, npm=None):
    """Install one pinned language server; return whether it changed.

    A folder without the mark of this pin, also one that Serena filled itself, is
    built again next to it and then replaced. `npm` is the command of npm, else the
    one on PATH.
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
            lock = pin["lock"]
            bundle = offline.bundle()
            offline_mode = bundle is not None
            if bundle is not None:
                try:
                    lock = json.loads(json.dumps(lock))
                    for entry in lock["packages"].values():
                        url = entry.get("resolved")
                        if url:
                            entry["resolved"] = bundle.path(url).as_uri()
                finally:
                    bundle.close()
            files = {"package.json": pin["package"], "package-lock.json": lock}
            for file, data in files.items():
                (new / file).write_text(json.dumps(data, indent=2) + "\n", "utf-8")
            # npm ci checks each package against the lock. Its cache stays out of the
            # home, and it writes no log, which would be in that cache.
            with tempfile.TemporaryDirectory(prefix="prime-agent-npm-") as cache:
                npm_env = {
                    **(env or {}),
                    "npm_config_cache": cache,
                    "npm_config_logs_max": "0",
                    "npm_config_update_notifier": "false",
                }
                ci = ["ci", "--ignore-scripts", "--no-audit", "--no-fund"]
                if offline_mode:
                    ci.append("--offline")
                    npm_env["npm_config_offline"] = "true"
                command = npm or [shutil.which("npm") or "npm"]
                run([*command, *ci], home, name, npm_env, cwd=new)
        else:
            archive = target.with_name(f".{target.name}.download")
            archive.unlink(missing_ok=True)
            try:
                download(pin, archive)
                if "top" in pin:
                    untar(archive, new, pin["top"])
                else:
                    unpack(archive, new)
            finally:
                archive.unlink(missing_ok=True)
        if not (new / pin["program"]).exists():
            raise core.SetupError(f"it has no {pin['program']}")
        if "installed_version" in pin:
            # Serena installs the server again when this file has another text.
            (new / ".installed_version").write_text(pin["installed_version"], "ascii")
        (new / PINNED).write_text(mark + "\n", encoding="ascii")
        if os.path.lexists(target):
            target.rename(old)
        new.rename(target)
        # A folder named after its version does not take the place of the last one.
        stem = target.name.rstrip(VERSION)
        for path in list(target.parent.iterdir()):
            same = path.name.rstrip(VERSION) == stem and path != target
            if same and (path / PINNED).is_file():
                shutil.rmtree(path, ignore_errors=True)
    except (OSError, zipfile.BadZipFile, tarfile.TarError) as exc:
        raise core.SetupError(str(exc)) from exc
    finally:
        shutil.rmtree(new, ignore_errors=True)
        shutil.rmtree(old, ignore_errors=True)
    return True


def _warning(name, exc):
    """One line for a server that was not installed; run() starts with the name."""
    reason = str(exc).removeprefix(f"{name} was not installed:")
    return f"{name} was not installed: {' '.join(reason.split())}; run setup again"


def language_servers(home, env=None):
    """Install Pyright and the pinned language servers whose programs are on PATH.

    PowerShell Editor Services is installed before PSScriptAnalyzer, which lives
    inside its folder. Return whether one changed, and a warning for each one that
    failed: Serena works without it, and the next run tries again. Every npm
    server comes with the npm of Pyright's Node.js; the npm on PATH only has to
    be there, as Serena checks it.
    """
    home = Path(home)
    document = json.loads(SERVERS.read_text(encoding="utf-8"))
    pins = document["servers"]
    pses = document["powershell_editor_services"]
    changed, warnings = False, []
    npm = None
    powershell = None
    # Pyright first: the npm of its Node.js installs every other npm server. Without
    # that Node.js, the npm on PATH installs them, as it did before.
    order = sorted(pins, key=lambda name: pins[name]["language"] != "python")
    for name in order:
        pin = pins[name]
        try:
            if pin["language"] == "python":
                node = NODE.get(platform.machine())
                if node is None:
                    raise core.SetupError(
                        f"there is no Node.js for {platform.machine()}"
                    )
                changed = _install_server(home, name, node, env) or changed
                folder = home / FOLDER / STATIC / NODE_FOLDER
                npm = [str(folder / "bin/node"), str(folder / NPM)]
            elif not all(shutil.which(program) for program in _programs(pin)):
                continue
            elif pin["language"] == "powershell":
                if powershell is None:
                    powershell = False
                    try:
                        changed = (
                            _install_server(home, "PowerShellEditorServices", pses, env)
                            or changed
                        )
                        powershell = True
                    except core.SetupError as exc:
                        warnings.append(_warning("PowerShellEditorServices", exc))
                if not powershell:
                    continue
            changed = _install_server(home, name, pin, env, npm) or changed
        except core.SetupError as exc:
            warnings.append(_warning(name, exc))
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
