"""Install the pinned web search, browsing and scraping servers for the selected user.

Two MCP servers share one Python environment: duckduckgo-mcp-server searches, and
Scrapling reads pages, also in a browser that gets past common bot filters. The
packages come from PyPI and the browser from Playwright's download server; every
download must match a hash in this repository. Setup works without them: a failure
here is a warning, and running setup again continues. It never installs system
packages: when the browser lacks libraries, setup names them.
"""

import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import select
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import urllib.request
import zipfile

from . import core, direct_install, serena


SOURCE = Path(__file__).resolve().parent.parent / "web"
FILES = ("requirements.txt", "browser.json")
FOLDER = ".local/share/prime-agent-web"
NAME = "Web search"
# A tool that each server must offer; the rules of the agent name them.
TOOLS = {"duckduckgo": "search", "scrapling": "browser_fetch_once"}
COMPLETE = "INSTALLATION_COMPLETE"  # Playwright's mark of a finished browser


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise OSError("the download was redirected away from HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch(url):
    return urllib.request.build_opener(_HttpsOnly).open(url, timeout=60)


def _pin():
    """The browser build for this computer, from browser.json."""
    data = json.loads((SOURCE / "browser.json").read_text(encoding="utf-8"))
    machine = platform.machine()
    if machine not in data:
        raise core.SetupError(f"there is no browser build for {machine}")
    return {"folder": "chromium-" + data["revision"], **data[machine]}


def _browser_ready(folder):
    pin = _pin()
    return (folder / "browsers" / pin["folder"] / COMPLETE).is_file()


def _download(pin, target):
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
        raise core.SetupError(f"cannot download the browser: {exc}") from exc
    if size != pin["size"] or digest.hexdigest() != pin["sha256"]:
        raise core.SetupError(f"{pin['url']} does not match its pinned size and hash")


def _unpack(archive, target):
    """Unpack into the new folder target with the modes of the archive.

    Links and paths that lead out of target are refused.
    """
    target.mkdir(mode=0o755)
    root = target.resolve()
    with zipfile.ZipFile(archive) as bundle:
        for item in bundle.infolist():
            path = (root / item.filename).resolve()
            mode = item.external_attr >> 16
            if root not in path.parents or stat.S_ISLNK(mode):
                raise core.SetupError(f"unsafe entry in the browser: {item.filename}")
            if item.is_dir():
                path.mkdir(mode=0o755, parents=True, exist_ok=True)
                continue
            path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            with bundle.open(item) as source, open(path, "xb") as file:
                shutil.copyfileobj(source, file, 1024 * 1024)
            path.chmod(stat.S_IMODE(mode) & 0o755 or 0o644)


def _install_browser(folder):
    """Download, check and unpack the pinned browser once; remove older ones."""
    pin = _pin()
    browsers = folder / "browsers"
    browsers.mkdir(mode=0o700, exist_ok=True)
    target = browsers / pin["folder"]
    if not (target / COMPLETE).is_file():
        shutil.rmtree(target, ignore_errors=True)
        archive, scratch = browsers / ".download.zip", browsers / ".unpack"
        archive.unlink(missing_ok=True)
        shutil.rmtree(scratch, ignore_errors=True)
        try:
            _download(pin, archive)
            _unpack(archive, scratch)
            if not os.access(scratch / pin["executable"], os.X_OK):
                raise core.SetupError(f"the browser has no {pin['executable']}")
            (scratch / COMPLETE).touch()
            scratch.rename(target)
        except (OSError, zipfile.BadZipFile) as exc:
            raise core.SetupError(f"cannot unpack the browser: {exc}") from exc
        finally:
            archive.unlink(missing_ok=True)
            shutil.rmtree(scratch, ignore_errors=True)
    for old in browsers.glob("chromium-*"):
        if old != target:
            shutil.rmtree(old)
    return target / pin["executable"]


def _replies(stream, deadline, name):
    """Messages that the server writes, one JSON object per line."""
    buffer = b""
    while True:
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            if line.strip():
                yield json.loads(line)
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([stream], [], [], remaining)[0]:
            raise core.SetupError(f"the {name} server did not answer in time")
        chunk = os.read(stream.fileno(), 65536)
        if not chunk:
            raise core.SetupError(f"the {name} server stopped")
        buffer += chunk


def _send(process, message):
    process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
    process.stdin.flush()


def _ask(process, replies, number, method, params):
    _send(process, {"id": number, "method": method, "params": params})
    for reply in replies:
        if reply.get("id") == number:
            if "result" not in reply:
                raise core.SetupError(f"{method} failed: {reply.get('error')}")
            return reply["result"]
    raise AssertionError("unreachable")


def _check_server(name, home, folder):
    """Start the server as Prime Agent does, and list its tools over stdio."""
    entry = direct_install.SERVERS[name]
    env = {key: os.environ[key] for key in ("PATH", "TMPDIR") if key in os.environ}
    deadline = time.monotonic() + entry["startupTimeoutMs"] / 1000
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(  # noqa: S603 - the fixed settings entry
            [entry["command"], *entry["args"]],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errors,
            env={**env, "HOME": str(home)},
            cwd=folder,
            bufsize=0,
            start_new_session=True,
        )
        try:
            replies = _replies(process.stdout, deadline, name)
            hello = {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "prime-agent-setup", "version": "0"},
            }
            _ask(process, replies, 1, "initialize", hello)
            _send(process, {"method": "notifications/initialized"})
            tools = _ask(process, replies, 2, "tools/list", {})["tools"]
            if TOOLS[name] not in {tool.get("name") for tool in tools}:
                raise core.SetupError(f"the {name} server has no tool {TOOLS[name]}")
        except (core.SetupError, OSError, ValueError, KeyError, TypeError) as exc:
            errors.seek(0)
            tail = errors.read().decode(errors="replace").strip().splitlines()[-8:]
            raise core.SetupError("\n".join([f"{NAME} does not start: {exc}", *tail]))
        finally:
            _stop(process)


def _stop(process):
    try:
        process.stdin.close()
        process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        pass
    _kill_group(process)
    process.wait()
    process.stdout.close()


def _kill_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _missing_libraries(program):
    ldd = shutil.which("ldd")
    try:
        done = subprocess.run(  # noqa: S603 - fixed command
            [ldd or "ldd", str(program)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    lines = done.stdout.splitlines()
    return sorted(line.split()[0] for line in lines if "not found" in line)


def _browser_problem(program):
    """None when the browser starts, else what the user can do about it."""
    # Its own home, so that the browser writes nothing into the user's. The path of
    # its socket in there must stay short.
    with tempfile.TemporaryDirectory(prefix="prime-agent-web-") as scratch:
        env = {"HOME": scratch, "TMPDIR": scratch, "PATH": os.environ.get("PATH", "")}
        command = [
            str(program),
            *("--headless", "--no-sandbox", "--disable-gpu"),
            f"--user-data-dir={scratch}/profile",
            *("--dump-dom", "about:blank"),
        ]
        try:
            process = subprocess.Popen(  # noqa: S603 - the pinned browser
                command,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            output, errors, status = b"", str(exc).encode(), None
        else:
            try:
                output, errors = process.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                _kill_group(process)
                process.communicate()
                output, errors = b"", b"it did not finish within 60 seconds"
            # Also its helper processes.
            _kill_group(process)
            status = process.returncode
        if status == 0 and b"<html" in output:
            return None
    missing = _missing_libraries(program)
    if missing:
        reason = "these libraries are missing: " + ", ".join(missing)
    else:
        lines = errors.decode(errors="replace").strip().splitlines()
        fatal = [line for line in lines if ":FATAL:" in line or "error while" in line]
        reason = (fatal or lines or [f"exit status {status}"])[-1]
    packages = program.parent / "deb.deps"
    listed = (
        f" ({packages} lists them for Debian and Ubuntu)" if packages.is_file() else ""
    )
    return (
        f"The browser for web pages does not start ({reason}). Search and simple "
        f"pages work without it. Install the system packages that it needs{listed}, "
        "then run setup again."
    )


def install(home):
    """Return "unchanged" or "installed", and a warning or None."""
    home = Path(home)
    warnings = []

    def works(folder):
        if not _browser_ready(folder):
            return False
        python = str(folder / "venv/bin/python")
        try:
            serena.run(
                [python, "-I", "-c", "import scrapling, duckduckgo_mcp_server"],
                home,
                NAME,
            )
        except core.SetupError:
            return False
        return True

    def finish(folder):
        program = _install_browser(folder)
        for name in TOOLS:
            _check_server(name, home, folder)
        problem = _browser_problem(program)
        if problem:
            warnings.append(problem)
        return problem is None

    status = serena.environment(
        home,
        name=NAME,
        folder=FOLDER,
        pins=[SOURCE / name for name in FILES],
        sync=("--only-binary", ":all:", "--compile-bytecode"),
        works=works,
        finish=finish,
    )
    return status, (warnings[0] if warnings else None)
