"""Install official Prime Agent and uv without replacing existing files.

Targets must be trusted and other writers stopped. This is not a sandbox
against hostile concurrent processes running as the same user.
"""

import ctypes
import gzip
import hashlib
import io
import os
from pathlib import Path
import platform
import shutil
import ssl
import stat
import sys
import tarfile
import tomllib
from typing import NamedTuple
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPSHandler,
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
)
from uuid import uuid4

from . import core, offline, version


class Artifact(NamedTuple):
    url: str
    size: int
    sha256: str


def _mkdir(parent, name):
    old_mask = os.umask(0o077)
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    finally:
        os.umask(old_mask)


def _create_parent(root, path):
    old_mask = os.umask(0o077)
    try:
        return core._parent(root, path, create=True)
    finally:
        os.umask(old_mask)


_PRIME_BASE = "https://pub-728493de92a943e2a9b2d17b4719f318.r2.dev/releases/v0.10.10/"
_UV_BASE = "https://github.com/astral-sh/uv/releases/download/0.14.0/"
PRIME_ARTIFACTS = {
    "x86_64": Artifact(
        _PRIME_BASE + "prime-agent-0.10.10-linux-x64.tar.gz",
        24519944,
        "e9296ca88b4a452d2557b43121d9ef13854ea879cf64cb4bd2a92adc73c2a8e2",
    ),
    "aarch64": Artifact(
        _PRIME_BASE + "prime-agent-0.10.10-linux-arm64.tar.gz",
        23798806,
        "b4e87d833e01f18b890d3d49a8f5a1ba2b69a3ddd5b1591b19b9873a60f85527",
    ),
}
UV_ARTIFACTS = {
    "x86_64": Artifact(
        _UV_BASE + "uv-x86_64-unknown-linux-gnu.tar.gz",
        17300110,
        "5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9",
    ),
    "aarch64": Artifact(
        _UV_BASE + "uv-aarch64-unknown-linux-gnu.tar.gz",
        16372297,
        "8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef",
    ),
}
MAX_ARCHIVE_ENTRIES = 256
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_ARCHIVE_DEPTH = 32
_OFFICIAL_LAUNCHER_SHA256 = (
    "fa8847b097d174766369952aaceee5898d17097a27efa37b43cbada0293f8c45"
)
_HOSTS = frozenset(
    (
        "pub-728493de92a943e2a9b2d17b4719f318.r2.dev",
        "github.com",
        "release-assets.githubusercontent.com",
    )
)
_LAUNCHER = (
    b"#!/bin/sh\n"
    b"PRIME_AGENT_CODING_AGENT_DIR=${PRIME_AGENT_CODING_AGENT_DIR:-$HOME/.prime/agent}\n"
    b"PRIME_AGENT_DAEMON_SOCKET=${PRIME_AGENT_DAEMON_SOCKET:-${TMPDIR:-/tmp}/prime-agent-rust-$(id -u)/daemon.sock}\n"
    b"export PRIME_AGENT_CODING_AGENT_DIR PRIME_AGENT_DAEMON_SOCKET\n"
    b'exec "$(dirname "$0")/../share/prime-agent/prime-agent" "$@"\n'
)


def _platform():
    machine = platform.machine()
    try:
        libc = os.confstr("CS_GNU_LIBC_VERSION")
        parts = libc.split() if libc else []
        release = tuple(int(part) for part in parts[1].split("."))
    except (AttributeError, IndexError, ValueError, OSError):
        parts, release = [], ()
    if platform.system() != "Linux" or machine not in PRIME_ARTIFACTS:
        raise core.SetupError("fresh installation requires Linux x86_64 or aarch64")
    if len(parts) != 2 or parts[0] != "glibc" or release < (2, 35):
        raise core.SetupError("fresh installation requires GNU glibc 2.35 or later")
    return machine


def _url_ok(url):
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and parsed.hostname in _HOSTS
            and parsed.port in (None, 443)
            and parsed.username is None
            and parsed.password is None
            and not parsed.fragment
        )
    except ValueError:
        return False


class _Redirects(HTTPRedirectHandler):
    def __init__(self):
        super().__init__()
        self.count = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.count += 1
        if self.count > 5 or not _url_ok(newurl):
            raise core.SetupError(
                "download redirect is outside the permitted HTTPS hosts or limit"
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(artifact):
    if not _url_ok(artifact.url):
        raise core.SetupError("artifact URL is outside the permitted HTTPS hosts")
    bundle = offline.bundle()
    if bundle is not None:
        try:
            return bundle.read(artifact.url, size=artifact.size, sha256=artifact.sha256)
        finally:
            bundle.close()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    defaults = ssl.get_default_verify_paths()
    cafile = (
        defaults.openssl_cafile
        if defaults.openssl_cafile and os.path.isfile(defaults.openssl_cafile)
        else None
    )
    capath = (
        defaults.openssl_capath
        if defaults.openssl_capath and os.path.isdir(defaults.openssl_capath)
        else None
    )
    if not cafile and not capath:
        raise core.SetupError("system TLS trust store is unavailable")
    context.load_verify_locations(cafile=cafile, capath=capath)
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context), _Redirects())
    request = Request(  # noqa: S310 - HTTPS hosts and redirects are allowlisted
        artifact.url,
        headers={"User-Agent": "prime-agent-setup", "Accept-Encoding": "identity"},
    )
    try:
        with opener.open(request, timeout=30) as response:  # noqa: S310 - HTTPS hosts and redirects are allowlisted
            if not _url_ok(response.geturl()):
                raise core.SetupError(
                    "download ended outside the permitted HTTPS hosts"
                )
            length = response.headers.get("Content-Length")
            if length is not None and (
                not length.isdigit() or int(length) != artifact.size
            ):
                raise core.SetupError("artifact size mismatch")
            digest = hashlib.sha256()
            chunks, size = [], 0
            while size <= artifact.size:
                chunk = response.read(min(65536, artifact.size + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                digest.update(chunk)
            if size != artifact.size or digest.hexdigest() != artifact.sha256:
                raise core.SetupError("artifact size or SHA-256 mismatch")
            return b"".join(chunks)
    except (OSError, URLError, ValueError) as exc:
        raise core.SetupError("artifact download failed") from exc


def _extract(data, destination, kind):
    if kind not in ("prime", "uv"):
        raise core.SetupError("unknown archive type")
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as compressed:
            raw = compressed.read(MAX_ARCHIVE_BYTES + 1)
        if len(raw) > MAX_ARCHIVE_BYTES:
            raise core.SetupError("expanded archive exceeds size limit")
        seen, total, entries, root_seen = set(), 0, 0, False
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            for member in archive:
                entries += 1
                if entries > MAX_ARCHIVE_ENTRIES:
                    raise core.SetupError("archive entry limit exceeded")
                name = member.name
                if name.startswith("/") or "\x00" in name:
                    raise core.SetupError("unsafe archive path")
                raw_parts = name.split("/")
                if ".." in raw_parts:
                    raise core.SetupError("unsafe archive path")
                parts = [part for part in raw_parts if part and part != "."]
                if not parts and member.isdir():
                    if root_seen or member.size != 0:
                        raise core.SetupError("duplicate or invalid archive root")
                    root_seen = True
                    continue
                if (
                    not parts
                    or len(parts) > MAX_ARCHIVE_DEPTH
                    or any(len(os.fsencode(p)) > 255 for p in parts)
                ):
                    raise core.SetupError("invalid archive path")
                path = "/".join(parts)
                if path in seen:
                    raise core.SetupError("duplicate archive path")
                seen.add(path)
                if not (member.isdir() or member.isreg()) or member.sparse is not None:
                    raise core.SetupError(
                        "archive links or special files are unsupported"
                    )
                if member.size < 0 or (member.isdir() and member.size != 0):
                    raise core.SetupError("invalid archive entry size")
                total += member.size
                if total > MAX_ARCHIVE_BYTES:
                    raise core.SetupError("archive file size limit exceeded")
                parent, leaf = _create_parent(destination, path)
                try:
                    if member.isdir():
                        try:
                            _mkdir(parent, leaf)
                        except FileExistsError:
                            pass
                        child = core._dir(parent, leaf, reject_repo=True)
                        os.close(child)
                    else:
                        source = archive.extractfile(member)
                        if source is None:
                            raise core.SetupError("cannot read archive member")
                        fd = os.open(
                            leaf,
                            os.O_WRONLY
                            | os.O_CREAT
                            | os.O_EXCL
                            | os.O_NOFOLLOW
                            | os.O_CLOEXEC,
                            0o600,
                            dir_fd=parent,
                        )
                        try:
                            core._check_mount(parent, fd)
                            remaining = member.size
                            while remaining:
                                chunk = source.read(min(65536, remaining))
                                if not chunk:
                                    raise core.SetupError("truncated archive member")
                                view = memoryview(chunk)
                                while view:
                                    count = os.write(fd, view)
                                    if not count:
                                        raise core.SetupError("short archive write")
                                    view = view[count:]
                                remaining -= len(chunk)
                            os.fchmod(fd, 0o700 if member.mode & 0o111 else 0o600)
                            os.fsync(fd)
                        finally:
                            os.close(fd)
                            source.close()
                finally:
                    os.close(parent)
        if kind == "uv":
            roots = {p.split("/")[0] for p in seen}
            if len(roots) != 1:
                raise core.SetupError("unexpected uv archive layout")
            top = next(iter(roots))
            files = {top + "/uv", top + "/uvx"}
            if top not in (
                "uv-x86_64-unknown-linux-gnu",
                "uv-aarch64-unknown-linux-gnu",
            ) or seen not in (files, files | {top}):
                raise core.SetupError("unexpected uv archive layout")
    except (OSError, EOFError, tarfile.TarError, ValueError) as exc:
        raise core.SetupError("invalid or unsafe artifact archive") from exc


def _validate_home(home):
    text = os.fspath(home)
    if "\n" in text or "\r" in text:
        raise core.SetupError("home cannot contain a line break")
    h = core._open_home(home, reject_repo=True)
    try:
        try:
            prime = core._dir(h, ".prime", reject_repo=True)
        except FileNotFoundError:
            return
        try:
            try:
                agent = core._dir(prime, "agent", reject_repo=True)
            except FileNotFoundError:
                return
            os.close(agent)
        finally:
            os.close(prime)
    finally:
        os.close(h)


def prepare_home(home):
    """Create only .prime, after the caller has stopped other writers."""
    _validate_home(home)
    h = core._open_home(home, reject_repo=True)
    try:
        try:
            prime = core._dir(h, ".prime", reject_repo=True)
        except FileNotFoundError:
            core._check_home(home, h)
            _mkdir(h, ".prime")
            os.fsync(h)
            core._check_home(home, h)
            prime = core._dir(h, ".prime", reject_repo=True)
        os.close(prime)
    finally:
        os.close(h)


def _prefix(launcher):
    path = Path(launcher)
    if path.name != "prime-agent":
        raise core.SetupError("ambiguous Prime Agent executable prefix")
    if path.parent.name == "bin":
        return path.parent.parent
    if path.parent.name == "prime-agent" and path.parent.parent.name == "share":
        return path.parent.parent.parent
    raise core.SetupError("ambiguous Prime Agent executable prefix")


def _check_bridge(prefix):
    path = os.path.join(os.fspath(prefix), "share", ".prime-agent-npm-bridge")
    try:
        fd = version._trusted_open(path, directory=True, mount_anchor=prefix)
    except FileNotFoundError:
        return
    except (version.VersionError, OSError) as exc:
        raise core.SetupError("cannot safely inspect legacy daemon bridge") from exc
    try:
        try:
            os.stat("legacy-daemon-socket", dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise core.SetupError("legacy daemon bridge marker exists; inspect it manually")
    finally:
        os.close(fd)


def _reject_alternate(native):
    parent = Path(native).parent
    source = parent / "prime-agent-runtime/src"
    # The installer's runtime lookup tries this layout before the adjacent one.
    alternate = parent.parent / "share/prime-agent/prime-agent-runtime/src"
    alternate_anchor = parent.parent / "share"
    if alternate != source and version.trusted_directory_exists(
        alternate, mount_anchor=alternate_anchor
    ):
        raise core.SetupError("ambiguous Prime Agent runtime package layout")


def _sidecar(native):
    parent = Path(native).parent
    source = parent / "prime-agent-runtime/src"
    anchor = parent.parent
    try:
        _reject_alternate(native)
        if not version.trusted_directory_exists(source, mount_anchor=anchor):
            raise core.SetupError(
                "Prime Agent runtime must be adjacent to its native executable"
            )
        version.trusted_runtime_tree(source / "rlm", mount_anchor=anchor)
        for relative in (
            "rlm/__init__.py",
            "rlm/repl.py",
            "rlm/repl.md",
            "rlm/harness.py",
        ):
            version.trusted_read(
                source / relative, limit=core.MAX_FILE, mount_anchor=anchor
            )
        metadata = version.trusted_read(
            source.parent / "pyproject.toml", mount_anchor=anchor
        )
        if tomllib.loads(metadata.decode("utf-8"))["project"]["version"] != "0.1.0":
            raise ValueError("unsupported runtime version")
    except (version.VersionError, OSError, UnicodeError, ValueError, KeyError) as exc:
        raise core.SetupError(
            "unsafe or unsupported Prime Agent runtime package"
        ) from exc


def _check_published(native, launcher):
    """Accept the folder of a run that stopped just before it added the command."""
    folder = os.path.dirname(native)
    try:
        header = version._binary_header(native, mount_anchor=os.path.dirname(folder))
        if not header.startswith(b"\x7fELF"):
            raise core.SetupError("its program is not a native one")
        version.check_version(native)
        _sidecar(native)
    except (core.SetupError, version.VersionError) as exc:
        raise core.SetupError(
            f"{folder} is there without its command {launcher}, and setup cannot use "
            f"it: {exc}. Move this folder away or delete it, then run setup again"
        ) from exc


def _verify_launcher(launcher):
    """Only recognize known wrappers; management always invokes the ELF."""
    if version._binary_header(launcher).startswith(b"\x7fELF"):
        return
    content = version.trusted_read(launcher, limit=65536)
    if (
        content != _LAUNCHER
        and hashlib.sha256(content).hexdigest() != _OFFICIAL_LAUNCHER_SHA256
    ):
        raise core.SetupError(
            "unrecognized Prime Agent shell wrapper; refusing to use it"
        )


def _exists(root, relative):
    parent, name = core._parent(root, relative)
    if parent is None:
        return False
    try:
        try:
            os.stat(name, dir_fd=parent, follow_symlinks=False)
            return True
        except FileNotFoundError:
            return False
    finally:
        os.close(parent)


def _target_dir(home, root, relative):
    core._check_home(home, root)
    parent, _ = _create_parent(root, relative + "/x")
    try:
        core._check_home(home, root)
        core._check_parent(root, relative + "/x", parent)
        return parent
    except BaseException:
        os.close(parent)
        raise


def _rename_noreplace(srcfd, src, dstfd, dst):
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise core.SetupError("atomic no-replace rename is unavailable") from exc
    rename.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    rename.restype = ctypes.c_int
    if rename(srcfd, os.fsencode(src), dstfd, os.fsencode(dst), 1):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), dst)
    os.fsync(dstfd)


def _stage(parent):
    name = ".prime-setup-stage-" + uuid4().hex
    _mkdir(parent, name)
    fd = core._dir(parent, name, reject_repo=True)
    return name, fd, os.fstat(fd)


def _check_stage(fd):
    for name in core._listdir(fd):
        entry = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        try:
            core._check_mount(fd, entry)
            info = os.fstat(entry)
            if stat.S_ISDIR(info.st_mode):
                child = core._dir(fd, name, reject_repo=True)
                try:
                    _check_stage(child)
                finally:
                    os.close(child)
            elif (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_nlink != 1
            ):
                raise core.SetupError("unexpected staging entry; refusing cleanup")
        finally:
            os.close(entry)


def _cleanup(parent, name, fd, expected):
    try:
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
            raise core.SetupError("staging directory changed; refusing cleanup")
        _check_stage(fd)
        if not shutil.rmtree.avoids_symlink_attacks:
            raise core.SetupError("safe staging cleanup is unavailable")
        shutil.rmtree(name, dir_fd=parent)
    finally:
        os.close(fd)


def _write_launcher(folder):
    fd = os.open(
        "launcher",
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o700,
        dir_fd=folder,
    )
    try:
        core._check_mount(folder, fd)
        view = memoryview(_LAUNCHER)
        while view:
            count = os.write(fd, view)
            if not count:
                raise core.SetupError("short launcher write")
            view = view[count:]
        os.fchmod(fd, 0o700)
        os.fsync(fd)
    finally:
        os.close(fd)


def bootstrap(home):
    """Return the trusted native CLI, installing missing official artifacts if needed."""
    _validate_home(home)
    root = core._open_home(home, reject_repo=True)
    stages = []
    dirs = []
    published = []
    started = False
    try:
        local = os.path.join(os.fspath(home), ".local")
        local_launcher = os.path.join(local, "bin", "prime-agent")
        local_uv = os.path.join(local, "bin", "uv")
        try:
            launcher = version.trusted_launcher()
            if launcher is None and _exists(root, ".local/bin/prime-agent"):
                version._native_binary(local_launcher)
                launcher = local_launcher
            prefix = _prefix(launcher) if launcher else Path(local)
            _check_bridge(prefix)
            if launcher:
                if "\n" in launcher or "\r" in launcher:
                    raise core.SetupError("launcher path cannot contain a line break")
                native = version._native_binary(launcher)
                _verify_launcher(launcher)
                version.check_version(native)
                _sidecar(native)
            uv = version.trusted_launcher("uv")
            if uv is None and _exists(root, ".local/bin/uv"):
                if not version._binary_header(local_uv).startswith(b"\x7fELF"):
                    raise core.SetupError("unsupported existing uv executable")
                uv = local_uv
            if uv is not None:
                version.check_uv(uv)
        except version.VersionError as exc:
            raise core.SetupError(str(exc)) from exc

        if launcher and uv:
            return native
        machine = _platform()
        if launcher is None and _exists(root, ".local/bin/prime-agent"):
            raise core.SetupError(
                f"{local_launcher} already exists; refusing replacement"
            )
        if uv is None and _exists(root, ".local/bin/uv"):
            raise core.SetupError("uv destination already exists; refusing replacement")

        final_native = os.path.join(local, "share", "prime-agent", "prime-agent")
        if launcher is None:
            _reject_alternate(final_native)
        # A run that stopped before its last step left everything but the command.
        kept = launcher is None and _exists(root, ".local/share/prime-agent")
        if kept:
            _check_published(final_native, local_launcher)
            native = final_native

        # Verify both downloads before any executable is unpacked or published.
        fresh = launcher is None and not kept
        prime_data = _download(PRIME_ARTIFACTS[machine]) if fresh else None
        uv_data = _download(UV_ARTIFACTS[machine]) if uv is None else None
        started = True
        bindir = _target_dir(home, root, ".local/bin")
        dirs.append(bindir)
        if launcher is None:
            share = _target_dir(home, root, ".local/share")
            dirs.append(share)
            stage_name, stage_fd, stage_info = _stage(share)
            stages.append((share, stage_name, stage_fd, stage_info))
            _write_launcher(stage_fd)
        if prime_data is not None:
            _mkdir(stage_fd, "release")
            release = core._dir(stage_fd, "release", reject_repo=True)
            try:
                _extract(prime_data, release, "prime")
            finally:
                os.close(release)
            native = os.path.join(local, "share", stage_name, "release", "prime-agent")
            try:
                version.check_version(native)
            except version.VersionError as exc:
                raise core.SetupError(str(exc)) from exc
            _sidecar(native)
        if uv_data is not None:
            uv_stage_name, uv_stage_fd, uv_stage_info = _stage(bindir)
            stages.append((bindir, uv_stage_name, uv_stage_fd, uv_stage_info))
            _extract(uv_data, uv_stage_fd, "uv")
            uv_top = f"uv-{machine}-unknown-linux-gnu"
            uv_path = os.path.join(local, "bin", uv_stage_name, uv_top, "uv")
            try:
                version.check_uv(uv_path, pinned=True)
            except version.VersionError as exc:
                raise core.SetupError(str(exc)) from exc
        core._check_home(home, root)
        _check_bridge(prefix)
        core._check_parent(root, ".local/bin/x", bindir)
        _reject_alternate(final_native if prime_data is not None else native)
        if uv_data is not None:
            uv_dir = core._dir(uv_stage_fd, uv_top, reject_repo=True)
            try:
                _rename_noreplace(uv_dir, "uv", bindir, "uv")
                published.append(local_uv)
            finally:
                os.close(uv_dir)
        if launcher is None:
            core._check_parent(root, ".local/share/x", share)
            if prime_data is not None:
                _rename_noreplace(stage_fd, "release", share, "prime-agent")
                published.append(os.path.join(local, "share", "prime-agent"))
            _rename_noreplace(stage_fd, "launcher", bindir, "prime-agent")
            published.append(local_launcher)
            native = version._native_binary(local_launcher)
        return native
    except (core.SetupError, OSError, version.VersionError) as exc:
        note = (
            "; installation may be partial (confirmed published: "
            + (", ".join(published) if published else "none")
            + "); inspect target directories before retrying"
            if started
            else ""
        )
        raise core.SetupError(f"bootstrap failed{note}: {exc}") from exc
    finally:
        prior = sys.exc_info()[1]
        cleanup_errors = []
        try:
            for parent, name, fd, info in reversed(stages):
                try:
                    core._check_home(home, root)
                    rel = ".local/bin/x" if parent == dirs[0] else ".local/share/x"
                    core._check_parent(root, rel, parent)
                except (core.SetupError, OSError) as exc:
                    os.close(fd)
                    cleanup_errors.append(str(exc))
                    continue
                try:
                    _cleanup(parent, name, fd, info)
                except (core.SetupError, OSError) as exc:
                    cleanup_errors.append(str(exc))
        finally:
            for fd in reversed(dirs):
                os.close(fd)
            os.close(root)
        if cleanup_errors:
            raise core.SetupError(
                "bootstrap cleanup failed; installation may be partial; "
                + "; ".join(cleanup_errors)
                + (f"; original failure: {prior}" if prior else "")
            ) from prior
