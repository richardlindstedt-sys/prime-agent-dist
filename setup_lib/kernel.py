"""Prepare Prime Agent's Python kernel from an offline bundle.

The offline bundle carries CPython 3.11, the wheels of the kernel runtime and
its default packages, and the local prime-agent-runtime source. This builds the
same venv and .bootstrap-version that Prime Agent's first session would build
online, so the first session needs no network.

Readiness compares the recorded runtime, extras and Python skill records with
the current installation. The bundle carries only the kernel requirements, so a
user Python skill whose dependencies are not bundled fails an offline rebuild
closed instead of producing a kernel that lacks it.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile

from . import agent_bootstrap, core, offline, safe_tar, version

KERNEL_DIR = ".prime/agent/kernel-venv"
PYTHON_DIR = ".prime/agent/kernel-python"
RUNTIME_DIR = ".local/share/prime-agent/prime-agent-runtime"
# Work folders of this step; the number is the process that made them.
LEFT_VENVS = re.compile(r"kernel-venv\.(?:candidate|old)-setup-([0-9]+)")
LEFT_PYTHONS = re.compile(r"\.cpython-.+\.([0-9]+)\.(?:new|old)")
SCHEMA = 10
SNAPSHOT = "dill"
DEFAULT_EXTRAS = list(offline.KERNEL_EXTRA_PACKAGES)
PROBE = """
import inspect, rlm, dill, requests, httpx, yaml, tomli, dotenv, pandas, numpy, scipy
import bs4, lxml, pydantic, tyro, PIL
import rlm.mcp as mcp
from rlm.harness import HarnessEntry
assert callable(rlm.spawn) and callable(rlm.end_turn) and callable(rlm.host_request)
assert callable(rlm.rlm.spawn)
assert callable(mcp.list_tools) and callable(mcp.call_tool)
"""


def _run(command, home, name, env=None, timeout=1800):
    try:
        done = subprocess.run(  # noqa: S603 - fixed commands, no shell
            command,
            env={
                "HOME": str(home),
                "PATH": "/usr/bin:/bin",
                "LANG": "C",
                "PYTHONNOUSERSITE": "1",
                **(env or {}),
            },
            cwd=home,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise core.SetupError(f"cannot run {Path(command[0]).name}: {exc}") from exc
    if done.returncode:
        lines = (done.stderr or done.stdout).strip().splitlines()[-8:]
        raise core.SetupError("\n".join([f"{name} failed:", *lines]))
    return done.stdout


def _remove_leftovers(folder, pattern):
    """Delete what killed runs left; a run that still goes on keeps its folders."""
    for path in folder.iterdir():
        left = pattern.fullmatch(path.name)
        if left and core._process_gone(left[1]):
            shutil.rmtree(path, ignore_errors=True)


def _extract(archive, target, top):
    target.mkdir(mode=0o755)
    prefix = top + "/"
    try:
        with tarfile.open(archive) as tar:

            def check(member):
                if member.name.rstrip("/") == top:
                    return None
                if not member.name.startswith(prefix):
                    raise safe_tar.UnsafeMember(
                        f"unexpected path in the Python archive: {member.name}"
                    )
                changes = {"name": member.name[len(prefix) :]}
                if member.islnk() and member.linkname.startswith(prefix):
                    changes["linkname"] = member.linkname[len(prefix) :]
                return safe_tar.replace_member(member, **changes)

            safe_tar.extract(tar, target, check=check)
    except (OSError, tarfile.TarError) as exc:
        raise core.SetupError(f"cannot extract the kernel Python: {exc}") from exc


def _python_runtime(bundle, home, machine):
    pin = offline.KERNEL_PYTHON_RUNTIME.get(machine)
    if pin is None:
        raise core.SetupError(f"there is no bundled kernel Python for {machine}")
    base = home / PYTHON_DIR
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    _remove_leftovers(base, LEFT_PYTHONS)
    folder = f"cpython-{pin['version']}-linux-{machine}-gnu"
    target = base / folder
    program = target / pin["program"]
    try:
        current = (
            program.is_file()
            and _run(
                [str(program), "--version"], home, "kernel Python", timeout=60
            ).strip()
            == f"Python {pin['version']}"
        )
    except core.SetupError:
        current = False
    if not current:
        archive = bundle.path(pin["url"], size=pin["size"], sha256=pin["sha256"])
        new = base / f".{folder}.{os.getpid()}.new"
        old = base / f".{folder}.{os.getpid()}.old"
        shutil.rmtree(new, ignore_errors=True)
        shutil.rmtree(old, ignore_errors=True)
        try:
            _extract(archive, new, pin["top"])
            if not (new / pin["program"]).is_file():
                raise core.SetupError(
                    f"the bundled kernel Python has no {pin['program']}"
                )
            found = _run(
                [str(new / pin["program"]), "--version"],
                home,
                "kernel Python",
                timeout=60,
            ).strip()
            if found != f"Python {pin['version']}":
                raise core.SetupError(
                    f"the bundled kernel Python is {found or 'unknown'}, "
                    f"expected Python {pin['version']}"
                )
            if os.path.lexists(target):
                target.rename(old)
            new.rename(target)
        except (OSError, core.SetupError) as exc:
            raise core.SetupError(f"cannot install the kernel Python: {exc}") from exc
        finally:
            shutil.rmtree(new, ignore_errors=True)
            shutil.rmtree(old, ignore_errors=True)
    alias = base / f"cpython-3.11-linux-{machine}-gnu"
    if not os.path.lexists(alias):
        try:
            alias.symlink_to(folder)
        except OSError:
            pass
    return target / pin["program"]


def _package(home):
    """Folder of the Prime Agent on PATH, else of the one in ~/.local."""
    try:
        launcher = version.trusted_launcher()
        if launcher is not None:
            native = version._native_binary(launcher)
            agent_bootstrap._sidecar(native)
            return Path(native).parent
    except version.VersionError as exc:
        raise core.SetupError(str(exc)) from exc
    return (home / RUNTIME_DIR).parent


def _runtime_source(package):
    source = package / "prime-agent-runtime"
    if not all(
        (source / name).is_file()
        for name in ("pyproject.toml", "src/rlm/__init__.py", "src/rlm/repl.py")
    ):
        raise core.SetupError(
            f"{source}: the runtime of the installed Prime Agent is missing; "
            "install Prime Agent again, then run setup again"
        )
    return source


def _runtime_identity(source):
    rlm = source / "src" / "rlm"
    files = [source / "pyproject.toml"]
    files.extend(rlm.rglob("*.py"))
    machines = rlm / "machines"
    if machines.is_dir():
        files.extend(path for path in machines.rglob("*") if path.is_file())
    files.sort()
    digest = hashlib.sha256()
    for path in files:
        relative = path.relative_to(source).as_posix().encode()
        digest.update(relative)
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return "sha256:" + digest.hexdigest()


def _skills(home, package):
    records = []
    seen = set()
    for root in (package / "skills", home / ".prime/agent/skills"):
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir(), key=lambda path: path.name):
            if not entry.is_dir():
                continue
            pyproject = entry / "pyproject.toml"
            if not pyproject.is_file():
                continue
            import_name = entry.name.replace("-", "_")
            key = (import_name, str(entry))
            if key in seen:
                continue
            seen.add(key)
            records.append(
                {
                    "import_name": import_name,
                    "package_path": str(entry),
                    "pyproject_path": str(pyproject),
                    "pyproject_hash": "sha256:"
                    + hashlib.sha256(pyproject.read_bytes()).hexdigest(),
                }
            )
    records.sort(key=lambda record: (record["package_path"], record["import_name"]))
    return records


def _uv(home):
    try:
        uv = version.trusted_launcher("uv")
    except version.VersionError as exc:
        raise core.SetupError(str(exc)) from exc
    if uv is None:
        local = home / ".local/bin/uv"
        if not local.is_file():
            raise core.SetupError("uv is missing; run setup again")
        uv = str(local)
    try:
        version.check_uv(uv)
    except version.VersionError as exc:
        raise core.SetupError(str(exc)) from exc
    return uv


def _probe(python, home):
    _run(
        [str(python), "-P", "-s", "-c", PROBE],
        home,
        "the Prime Agent kernel",
        timeout=120,
    )


def _version_ready(venv, identity, skills):
    try:
        data = json.loads((venv / ".bootstrap-version").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return False
    return (
        type(data) is dict
        and data.get("schema") == SCHEMA
        and data.get("runtime") == identity
        and data.get("snapshot") == SNAPSHOT
        and data.get("extra_uv_args") == DEFAULT_EXTRAS
        and data.get("python_skills") == skills
    )


def install(home):
    """Build the kernel venv from the offline bundle; return "installed" or "unchanged"."""
    home = Path(home)
    os.close(core._open_home(home, reject_repo=True))
    bundle = offline.bundle()
    if bundle is None:
        raise core.SetupError("the kernel offline install needs an offline bundle")
    try:
        machine = platform.machine()
        wheels = bundle.kernel_wheels()
        runtime = _python_runtime(bundle, home, machine)
    finally:
        bundle.close()
    package = _package(home)
    source = _runtime_source(package)
    identity = _runtime_identity(source)
    skills = _skills(home, package)
    venv = home / KERNEL_DIR
    _remove_leftovers(venv.parent, LEFT_VENVS)
    python = venv / "bin" / "python"
    if _version_ready(venv, identity, skills) and python.is_file():
        try:
            _probe(python, home)
            return "unchanged"
        except core.SetupError:
            pass
    uv = _uv(home)
    venv.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    candidate = venv.with_name(f"kernel-venv.candidate-setup-{os.getpid()}")
    shutil.rmtree(candidate, ignore_errors=True)
    old = venv.with_name(f"kernel-venv.old-setup-{os.getpid()}")
    shutil.rmtree(old, ignore_errors=True)
    try:
        _run([str(runtime), "-m", "venv", str(candidate)], home, "kernel venv")
        python = candidate / "bin" / "python"
        if not python.is_file():
            raise core.SetupError("the kernel venv has no python")
        with tempfile.TemporaryDirectory(prefix="prime-kernel-") as cache:
            command = [
                uv,
                "--no-config",
                "pip",
                "install",
                "--python",
                str(python),
                "--offline",
                "--no-index",
                "--find-links",
                str(wheels),
                str(source),
                *DEFAULT_EXTRAS,
                "dill",
            ]
            for record in skills:
                command += ["--editable", record["package_path"]]
            _run(
                command,
                home,
                "kernel packages",
                env={
                    "UV_OFFLINE": "1",
                    "UV_NO_INDEX": "1",
                    "UV_FIND_LINKS": str(wheels),
                    "UV_CACHE_DIR": cache,
                },
            )
        (candidate / ".bootstrap-version").write_text(
            json.dumps(
                {
                    "schema": SCHEMA,
                    "runtime": identity,
                    "snapshot": SNAPSHOT,
                    "extra_uv_args": DEFAULT_EXTRAS,
                    "python_skills": skills,
                },
                separators=(",", ":"),
            )
            + "\n",
            encoding="utf-8",
        )
        _probe(python, home)
        if os.path.lexists(venv):
            venv.rename(old)
        try:
            candidate.rename(venv)
        except OSError:
            if old.exists() and not venv.exists():
                old.rename(venv)
            raise
        shutil.rmtree(old, ignore_errors=True)
    except (OSError, core.SetupError) as exc:
        shutil.rmtree(candidate, ignore_errors=True)
        raise core.SetupError(f"cannot prepare the Prime Agent kernel: {exc}") from exc
    return "installed"
