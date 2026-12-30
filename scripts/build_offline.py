#!/usr/bin/env python3
"""Build an offline setup bundle for one machine architecture.

Run this on a computer with network access, from the unpacked release archive:

    python3 scripts/build_offline.py --output /path/to/offline-dist

The output directory contains the setup tree with its offline/ bundle and the
archive prime-agent-setup-offline-<machine>.tar.gz. Copy that archive to the
computer without network, extract it, and run ./setup.sh (or ./setup.sh
--offline). Existing output paths are never replaced.
"""

import argparse
import base64
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from setup_lib import agent_bootstrap, offline, safe_tar, serena  # noqa: E402
from scripts import build_dist  # noqa: E402

MACHINES = ("x86_64", "aarch64")
CHUNK = 1024 * 1024
MAX_DOWNLOAD = 512 * 1024 * 1024
MAX_PYPI_BYTES = 16 * 1024 * 1024
SHA256 = re.compile(r"[0-9a-f]{64}")
SHA512 = re.compile(r"[0-9a-f]{128}")
REQUIREMENT = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s]+)")


class OfflineBuildError(ValueError):
    """The offline bundle could not be built safely or completely."""


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise OfflineBuildError("the download was redirected away from HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url):
    """Download url over HTTPS, bounded by MAX_DOWNLOAD."""
    if type(url) is not str or not url.startswith("https://"):
        raise OfflineBuildError(f"refusing non-HTTPS URL: {url!r}")
    opener = urllib.request.build_opener(_HttpsOnly)
    try:
        with opener.open(url, timeout=120) as response:
            data = response.read(MAX_DOWNLOAD + 1)
    except (OSError, ValueError) as exc:
        raise OfflineBuildError(f"cannot download {url}: {exc}") from exc
    if len(data) > MAX_DOWNLOAD:
        raise OfflineBuildError(f"download is too large: {url}")
    return data


def run(command, *, cwd=None, env=None):
    """Run a fixed build command and report its output on failure."""
    merged = dict(os.environ)
    if env:
        merged.update(env)
    try:
        done = subprocess.run(  # noqa: S603 - fixed commands, no shell
            command,
            cwd=cwd,
            env=merged,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OfflineBuildError(f"cannot run {command[0]}: {exc}") from exc
    if done.returncode:
        lines = (done.stderr or done.stdout).strip().splitlines()[-8:]
        raise OfflineBuildError(
            "build command failed: " + " ".join(command[:4]) + "\n" + "\n".join(lines)
        )


def _json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise OfflineBuildError(f"cannot read {path}: {exc}") from exc


def _safe_name(url):
    name = urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1])
    name = re.sub(r"[^A-Za-z0-9._+-]", "_", name)
    if not name or name in (".", ".."):
        name = "file"
    return name[:200]


def _pin(url, *, size=None, sha256=None, sha512=None):
    if type(url) is not str or not url.startswith("https://"):
        raise OfflineBuildError(f"pin URL must be HTTPS: {url!r}")
    if size is not None and (type(size) is not int or size < 0):
        raise OfflineBuildError(f"invalid pin size for {url}")
    if sha256 is not None:
        if type(sha256) is not str or not SHA256.fullmatch(sha256):
            raise OfflineBuildError(f"invalid SHA-256 pin for {url}")
    if sha512 is not None:
        if type(sha512) is not str or not SHA512.fullmatch(sha512):
            raise OfflineBuildError(f"invalid SHA-512 pin for {url}")
    if sha256 is None and sha512 is None:
        raise OfflineBuildError(f"pin has no hash: {url}")
    return {"url": url, "size": size, "sha256": sha256, "sha512": sha512}


def _merge_pins(pins):
    merged = {}
    for pin in pins:
        url = pin["url"]
        if url not in merged:
            merged[url] = dict(pin)
            continue
        current = merged[url]
        for field in ("size", "sha256", "sha512"):
            if pin[field] is not None:
                if current[field] is not None and current[field] != pin[field]:
                    raise OfflineBuildError(f"conflicting pins for {url}")
                current[field] = pin[field]
    return [merged[url] for url in sorted(merged)]


def _browser_pins(root, machine):
    path = Path(root) / "payload/files/skills/ui-testing/browser.py"
    if not path.is_file():
        raise OfflineBuildError(f"missing browser pins: {path}")
    module_name = "_offline_browser_pins"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise OfflineBuildError("cannot load browser.py pins")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise OfflineBuildError(f"cannot read browser.py pins: {exc}") from exc
    finally:
        sys.dont_write_bytecode = previous
        sys.modules.pop(module_name, None)
    programs = getattr(module, "PROGRAMS", {})
    if machine not in programs:
        raise OfflineBuildError(f"there is no pinned agent-browser for {machine}")
    asset, sha256 = programs[machine]
    version = module.VERSION
    return [
        _pin(f"{module.RELEASE}/v{version}/{asset}", sha256=sha256),
        _pin(
            f"{module.PACKAGE}/agent-browser-{version}.tgz",
            sha512=module.TEXTS_SHA512,
        ),
    ]


def collect_pins(root, machine):
    """Return every URL download pin for the selected machine."""
    root = Path(root)
    pins = []
    for artifact in (
        agent_bootstrap.PRIME_ARTIFACTS[machine],
        agent_bootstrap.UV_ARTIFACTS[machine],
    ):
        pins.append(_pin(artifact.url, size=artifact.size, sha256=artifact.sha256))
    pins.append(
        _pin(
            **{
                "url": serena.NODE[machine]["url"],
                "size": serena.NODE[machine]["size"],
                "sha256": serena.NODE[machine]["sha256"],
            }
        )
    )
    runtime = offline.PYTHON_RUNTIME[machine]
    pins.append(_pin(runtime["url"], size=runtime["size"], sha256=runtime["sha256"]))
    kernel_runtime = offline.KERNEL_PYTHON_RUNTIME[machine]
    pins.append(
        _pin(
            kernel_runtime["url"],
            size=kernel_runtime["size"],
            sha256=kernel_runtime["sha256"],
        )
    )
    servers_path = root / "serena/language-servers.json"
    document = _json(servers_path)
    pses = document.get("powershell_editor_services")
    if pses is not None:
        pins.append(_pin(pses["url"], size=pses["size"], sha256=pses["sha256"]))
    for server in document.get("servers", {}).values():
        if "lock" in server:
            for entry in server["lock"]["packages"].values():
                if "resolved" not in entry:
                    continue
                integrity = entry.get("integrity")
                if not isinstance(integrity, str) or not integrity.startswith(
                    "sha512-"
                ):
                    raise OfflineBuildError(
                        f"npm package has no SHA-512 integrity: {entry['resolved']}"
                    )
                try:
                    raw = base64.b64decode(integrity.split("-", 1)[1], validate=True)
                except ValueError as exc:
                    raise OfflineBuildError(
                        f"invalid npm integrity for {entry['resolved']}"
                    ) from exc
                if len(raw) != 64:
                    raise OfflineBuildError(
                        f"invalid npm integrity for {entry['resolved']}"
                    )
                pins.append(_pin(entry["resolved"], sha512=raw.hex()))
        else:
            pins.append(
                _pin(server["url"], size=server["size"], sha256=server["sha256"])
            )
    browser = _json(root / "web/browser.json")
    if machine not in browser:
        raise OfflineBuildError(f"there is no browser build for {machine}")
    build = browser[machine]
    pins.append(_pin(build["url"], size=build["size"], sha256=build["sha256"]))
    pins.extend(_browser_pins(root, machine))
    return _merge_pins(pins)


def _download_pins(pins, artifacts, fetch):
    entries = {}
    paths = {}
    for pin in pins:
        url = pin["url"]
        data = fetch(url)
        if not isinstance(data, (bytes, bytearray)):
            raise OfflineBuildError(f"download did not return bytes: {url}")
        data = bytes(data)
        if pin["size"] is not None and len(data) != pin["size"]:
            raise OfflineBuildError(
                f"{url} has size {len(data)}, expected {pin['size']}"
            )
        sha256 = hashlib.sha256(data).hexdigest()
        if pin["sha256"] is not None and sha256 != pin["sha256"]:
            raise OfflineBuildError(f"{url} does not match its pinned SHA-256")
        if (
            pin["sha512"] is not None
            and hashlib.sha512(data).hexdigest() != pin["sha512"]
        ):
            raise OfflineBuildError(f"{url} does not match its pinned SHA-512")
        relative = f"artifacts/{sha256}/{_safe_name(url)}"
        target = artifacts / relative.removeprefix("artifacts/")
        target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        with open(target, "xb") as stream:
            stream.write(data)
        entries[url] = {
            "url": url,
            "path": relative,
            "size": len(data),
            "sha256": sha256,
        }
        paths[url] = target
    return entries, paths


def _requirement_packages(paths):
    packages = {}
    for path in paths:
        text = Path(path).read_text(encoding="utf-8").replace("\\\n", " ")
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if " --hash=" not in line:
                raise OfflineBuildError(f"unpinned requirement in {path}: {line}")
            spec = line.split(" --hash=", 1)[0].split(";", 1)[0].strip()
            match = REQUIREMENT.fullmatch(spec)
            if not match:
                raise OfflineBuildError(f"invalid requirement in {path}: {line}")
            hashes = set(re.findall(r"--hash=sha256:([0-9a-f]{64})", line))
            if not hashes:
                raise OfflineBuildError(f"requirement has no SHA-256 in {path}: {line}")
            key = (match.group(1).lower(), match.group(2))
            packages.setdefault(key, set()).update(hashes)
    return packages


def _pypi_files(packages, fetch):
    files = {}
    for (name, version), hashes in sorted(packages.items()):
        url = f"https://pypi.org/pypi/{name}/{version}/json"
        data = fetch(url)
        if len(data) > MAX_PYPI_BYTES:
            raise OfflineBuildError(f"PyPI metadata is too large for {name}=={version}")
        try:
            document = json.loads(data.decode("utf-8"))
            items = document["urls"]
        except (UnicodeError, ValueError, KeyError, TypeError) as exc:
            raise OfflineBuildError(
                f"cannot read PyPI metadata for {name}=={version}: {exc}"
            ) from exc
        found = {}
        for item in items:
            digest = item.get("digests", {}).get("sha256")
            file_url = item.get("url")
            filename = item.get("filename")
            size = item.get("size")
            if (
                digest not in hashes
                or type(file_url) is not str
                or not file_url.startswith("https://")
                or type(filename) is not str
                or type(size) is not int
            ):
                continue
            found[digest] = (file_url, filename, size)
        if not found:
            raise OfflineBuildError(f"PyPI has no pinned file for {name}=={version}")
        files.update(found)
    return files


def _extract_python(archive, target, pin):
    top = pin.get("top", "python")
    prefix = top + "/"
    target.mkdir(mode=0o755)
    try:
        with tarfile.open(archive) as tar:

            def check(member):
                if member.name == top:
                    return None
                if not member.name.startswith(prefix):
                    raise OfflineBuildError(
                        f"unexpected path in the Python archive: {member.name}"
                    )
                changes = {"name": member.name[len(prefix) :]}
                if member.islnk() and member.linkname.startswith(prefix):
                    changes["linkname"] = member.linkname[len(prefix) :]
                return safe_tar.replace_member(member, **changes)

            safe_tar.extract(tar, target, check=check)
    except (OSError, tarfile.TarError) as exc:
        raise OfflineBuildError(f"cannot extract the Python archive: {exc}") from exc


def _pip_commands(root, python, machine, wheels):
    target = []
    if machine != platform.machine():
        for tag in (
            f"manylinux_2_35_{machine}",
            f"manylinux_2_28_{machine}",
            f"manylinux_2_17_{machine}",
            f"manylinux2014_{machine}",
            f"linux_{machine}",
        ):
            target += ["--platform", tag]
        target += [
            "--python-version",
            "3.13",
            "--implementation",
            "cp",
            "--abi",
            "cp313",
        ]
    base = [
        str(python),
        "-m",
        "pip",
        "download",
        "--disable-pip-version-check",
        "--no-cache-dir",
        "--dest",
        str(wheels),
        "--require-hashes",
        "--no-deps",
        *target,
    ]
    return [
        [
            *base,
            "--only-binary",
            ":all:",
            "--no-binary",
            "proxy-tools",
            "-r",
            str(Path(root) / "serena/requirements.txt"),
        ],
        [
            *base,
            "--only-binary",
            ":all:",
            "-r",
            str(Path(root) / "serena/build-requirements.txt"),
        ],
        [
            *base,
            "--only-binary",
            ":all:",
            "-r",
            str(Path(root) / "web/requirements.txt"),
        ],
    ]


def _kernel_pip_command(python, machine, dest):
    target = []
    for tag in (
        f"manylinux_2_35_{machine}",
        f"manylinux_2_28_{machine}",
        f"manylinux_2_17_{machine}",
        f"manylinux2014_{machine}",
        f"linux_{machine}",
    ):
        target += ["--platform", tag]
    target += [
        "--python-version",
        "3.11",
        "--implementation",
        "cp",
        "--abi",
        "cp311",
    ]
    return [
        str(python),
        "-m",
        "pip",
        "download",
        "--disable-pip-version-check",
        "--no-cache-dir",
        "--dest",
        str(dest),
        "--only-binary",
        ":all:",
        *target,
        *offline.KERNEL_REQUIREMENTS,
    ]


def _kernel_wheel_entries(kernel_wheels, fetch):
    cache = {}
    entries = {}
    for path in sorted(kernel_wheels.iterdir()):
        if not path.is_file() or path.is_symlink() or path.suffix != ".whl":
            raise OfflineBuildError(f"unexpected kernel wheel entry: {path.name}")
        parts = path.name.split("-")
        if len(parts) < 5:
            raise OfflineBuildError(f"invalid kernel wheel name: {path.name}")
        name, version = parts[0], parts[1]
        key = (name, version)
        if key not in cache:
            url = f"https://pypi.org/pypi/{name}/{version}/json"
            data = fetch(url)
            if len(data) > MAX_PYPI_BYTES:
                raise OfflineBuildError(
                    f"PyPI metadata is too large for {name}=={version}"
                )
            try:
                document = json.loads(data.decode("utf-8"))
                items = document["urls"]
            except (UnicodeError, ValueError, KeyError, TypeError) as exc:
                raise OfflineBuildError(
                    f"cannot read PyPI metadata for {name}=={version}: {exc}"
                ) from exc
            cache[key] = items
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        found = None
        for item in cache[key]:
            if (
                isinstance(item, dict)
                and item.get("filename") == path.name
                and item.get("digests", {}).get("sha256") == digest
                and isinstance(item.get("url"), str)
                and item["url"].startswith("https://")
                and item.get("size") == len(data)
            ):
                found = item
                break
        if found is None:
            raise OfflineBuildError(
                f"kernel wheel is not the pinned PyPI file: {path.name}"
            )
        entries[found["url"]] = {
            "url": found["url"],
            "path": path.name,
            "size": len(data),
            "sha256": digest,
        }
    if not entries:
        raise OfflineBuildError("no kernel wheels were downloaded")
    return entries


def _download_wheels(
    root, wheels, kernel_wheels, machine, fetch, run, python_archive, pin
):
    requirement_files = [
        Path(root) / "serena/requirements.txt",
        Path(root) / "serena/build-requirements.txt",
        Path(root) / "web/requirements.txt",
    ]
    packages = _requirement_packages(requirement_files)
    pypi = _pypi_files(packages, fetch)
    with tempfile.TemporaryDirectory(prefix="prime-offline-python-") as temporary:
        runtime = Path(temporary) / "python"
        if machine == platform.machine():
            _extract_python(python_archive, runtime, pin)
        else:
            host = platform.machine()
            host_pin = offline.PYTHON_RUNTIME.get(host)
            if host_pin is None:
                raise OfflineBuildError(
                    f"cannot run pip for {machine}: no build Python for {host}"
                )
            data = fetch(host_pin["url"])
            if (
                not isinstance(data, (bytes, bytearray))
                or len(data) != host_pin["size"]
                or hashlib.sha256(data).hexdigest() != host_pin["sha256"]
            ):
                raise OfflineBuildError(
                    f"build Python for {host} does not match its pinned size and hash"
                )
            host_archive = Path(temporary) / "host-python.tar.gz"
            host_archive.write_bytes(data)
            _extract_python(host_archive, runtime, host_pin)
        python = runtime / "bin/python3"
        if not python.is_file():
            raise OfflineBuildError("the bundled Python has no bin/python3")
        for command in _pip_commands(root, python, machine, wheels):
            run(
                command,
                cwd=root,
                env={
                    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                    "PIP_NO_CACHE_DIR": "1",
                    "PYTHONNOUSERSITE": "1",
                },
            )
        run(
            _kernel_pip_command(python, machine, kernel_wheels),
            cwd=root,
            env={
                "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                "PIP_NO_CACHE_DIR": "1",
                "PYTHONNOUSERSITE": "1",
            },
        )
    entries = {}
    for path in sorted(wheels.iterdir()):
        if not path.is_file() or path.is_symlink():
            raise OfflineBuildError(f"unexpected wheel entry: {path.name}")
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest not in pypi:
            raise OfflineBuildError(
                f"downloaded wheel is not pinned in requirements: {path.name}"
            )
        url, filename, _size = pypi[digest]
        if filename != path.name:
            raise OfflineBuildError(
                f"downloaded wheel has an unexpected name: {path.name}"
            )
        relative = f"wheels/{path.name}"
        entries[url] = {
            "url": url,
            "path": relative,
            "size": len(data),
            "sha256": digest,
        }
    if not entries:
        raise OfflineBuildError("no Python wheels were downloaded")
    return entries, _kernel_wheel_entries(kernel_wheels, fetch)


def _merge_wheels(wheels, kernel_wheels, entries, kernel_entries):
    """Move kernel-only wheels into wheels/ and deduplicate shared PyPI URLs."""
    for url, entry in kernel_entries.items():
        name = entry["path"]
        source = kernel_wheels / name
        if url in entries:
            if entries[url]["sha256"] != entry["sha256"]:
                raise OfflineBuildError(f"conflicting wheel for {url}")
            source.unlink()
            continue
        target = wheels / name
        if target.exists():
            if hashlib.sha256(target.read_bytes()).hexdigest() != entry["sha256"]:
                raise OfflineBuildError(f"conflicting wheel file: {name}")
            source.unlink()
        else:
            os.replace(source, target)
        entries[url] = {
            "url": url,
            "path": f"{offline.WHEELS}/{name}",
            "size": entry["size"],
            "sha256": entry["sha256"],
        }
    try:
        kernel_wheels.rmdir()
    except OSError as exc:
        raise OfflineBuildError(f"kernel wheels were left over: {exc}") from exc


def _write_manifest(offline_dir, machine, entries):
    paths = [entry["path"] for entry in entries]
    if len(paths) != len(set(paths)):
        raise OfflineBuildError("offline bundle manifest has duplicate paths")
    manifest = {
        "version": offline.VERSION,
        "machine": machine,
        "files": sorted(entries, key=lambda entry: entry["url"]),
    }
    path = offline_dir / offline.MANIFEST
    path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    listed = {offline.MANIFEST} | {entry["path"] for entry in manifest["files"]}
    actual = {
        item.relative_to(offline_dir).as_posix()
        for item in offline_dir.rglob("*")
        if item.is_file() or item.is_symlink()
    }
    if actual != listed:
        extra = sorted(actual - listed)
        missing = sorted(listed - actual)
        raise OfflineBuildError(
            f"offline bundle inventory mismatch (extra={extra}, missing={missing})"
        )
    for entry in manifest["files"]:
        target = offline_dir / entry["path"]
        if target.is_symlink() or not target.is_file():
            raise OfflineBuildError(f"unsafe bundle file: {entry['path']}")
        data = target.read_bytes()
        if (
            len(data) != entry["size"]
            or hashlib.sha256(data).hexdigest() != entry["sha256"]
        ):
            raise OfflineBuildError(f"bundle file does not verify: {entry['path']}")
    return manifest


def _write_archive(tree, archive):
    files = {}
    for item in sorted(tree.rglob("*")):
        if item.is_symlink() or not (item.is_file() or item.is_dir()):
            raise OfflineBuildError(f"unsafe setup tree entry: {item}")
        if item.is_file():
            files[item.relative_to(tree).as_posix()] = item
    directories = {""}
    for relative in files:
        parts = relative.split("/")
        for index in range(1, len(parts)):
            directories.add("/".join(parts[:index]))
    if archive.exists() or archive.is_symlink():
        raise OfflineBuildError(f"archive already exists: {archive}")
    with open(archive, "xb") as stream:
        with gzip.GzipFile(
            filename="", mode="wb", fileobj=stream, mtime=0
        ) as compressed:
            with tarfile.open(
                fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT
            ) as tar:
                for relative in sorted(directories) + sorted(files):
                    name = "prime-agent-setup" + ("/" + relative if relative else "")
                    item = tarfile.TarInfo(name)
                    item.uid = item.gid = item.mtime = 0
                    item.uname = item.gname = ""
                    if relative not in files:
                        item.type = tarfile.DIRTYPE
                        item.mode = 0o755
                        tar.addfile(item)
                    else:
                        data = files[relative].read_bytes()
                        item.mode = 0o755 if relative == "setup.sh" else 0o644
                        item.size = len(data)
                        tar.addfile(item, io.BytesIO(data))
        stream.flush()
        os.fsync(stream.fileno())


def build(
    root,
    output,
    *,
    machine=None,
    fetch=None,
    run=None,
    build_tree=None,
):
    """Build the offline bundle and archive under the new directory output."""
    root = Path(root).resolve()
    output = Path(os.path.abspath(output))
    machine = machine or platform.machine()
    if machine not in MACHINES:
        raise OfflineBuildError(f"unsupported machine: {machine}")
    if os.path.lexists(output):
        raise OfflineBuildError(f"output already exists: {output}")
    fetch = fetch or globals()["fetch"]
    run = run or globals()["run"]
    created = False
    try:
        output.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        output.mkdir(mode=0o755)
        created = True
        tree = output / "prime-agent-setup"
        if build_tree is None:
            build_dist.build(root, tree)
        else:
            build_tree(root, tree)
        offline_dir = tree / "offline"
        artifacts = offline_dir / "artifacts"
        wheels = offline_dir / "wheels"
        kernel_wheels = offline_dir / "kernel-wheels"
        artifacts.mkdir(mode=0o755, parents=True)
        wheels.mkdir(mode=0o755)
        kernel_wheels.mkdir(mode=0o755)
        pins = collect_pins(root, machine)
        artifact_entries, paths = _download_pins(pins, artifacts, fetch)
        runtime = offline.PYTHON_RUNTIME[machine]
        wheel_entries, kernel_entries = _download_wheels(
            root,
            wheels,
            kernel_wheels,
            machine,
            fetch,
            run,
            paths[runtime["url"]],
            runtime,
        )
        _merge_wheels(wheels, kernel_wheels, wheel_entries, kernel_entries)
        entries = [*artifact_entries.values(), *wheel_entries.values()]
        _write_manifest(offline_dir, machine, entries)
        archive = output / f"prime-agent-setup-offline-{machine}.tar.gz"
        _write_archive(tree, archive)
        return output
    except BaseException:
        if created:
            shutil.rmtree(output, ignore_errors=True)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        default=str(Path(__file__).absolute().parent.parent / "dist-offline"),
        help="new directory for the setup tree and offline archive",
    )
    parser.add_argument("--machine", choices=MACHINES)
    args = parser.parse_args(argv)
    machine = args.machine or platform.machine()
    try:
        output = build(ROOT, Path(args.output), machine=machine)
    except (OfflineBuildError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"build_offline: {exc}", file=sys.stderr)
        return 1
    print(f"Created offline setup: {output / 'prime-agent-setup'}")
    print(
        "Created offline archive: "
        f"{output / f'prime-agent-setup-offline-{machine}.tar.gz'}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
