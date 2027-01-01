#!/usr/bin/env python3
"""Build the local installer distribution without downloading software.

The source tree, interpreter and filesystem must be trusted. As with the
installer, concurrent hostile filesystem changes are not supported.
"""

import argparse
import ctypes
import functools
import grp
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shutil
import stat
import sys
import tarfile


class DistributionError(ValueError):
    """The build could not safely produce the requested output."""


MODULES = (
    "__init__.py",
    "agent_bootstrap.py",
    "core.py",
    "direct_install.py",
    "harness_install.py",
    "kernel.py",
    "offline.py",
    "retired.py",
    "safe_tar.py",
    "serena.py",
    "settings_apply.py",
    "version.py",
    "web.py",
)
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOATIME
MAX_FILE = 16 * 1024 * 1024
SERVERS = "prime-agent-setup/serena/language-servers.json"
GALLERY = "https://www.powershellgallery.com/api/v2"
GITHUB_PACKAGE = re.compile(
    r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/"
    r"releases/download/v([0-9]+(?:\.[0-9]+){2,3})/([^/]+)"
)


def _absolute(path):
    text = os.fspath(path)
    if not os.path.isabs(text) or any(p in (".", "..") for p in text.split("/")):
        raise DistributionError("paths must be absolute without . or .. components")
    return Path(text)


def _attributes(fd):
    # SELinux puts its label on every file.
    if any(name != "security.selinux" for name in os.listxattr(fd)):
        path = os.readlink(f"/proc/self/fd/{fd}")
        raise DistributionError(
            f"extended attributes or ACLs are not supported: {path}"
        )


@functools.cache
def _private_group(gid):
    """Tell whether only this user is in a group, as with Ubuntu's own groups."""
    try:
        user, group = pwd.getpwuid(os.geteuid()), grp.getgrgid(gid)
    except KeyError:
        return False
    return (
        group.gr_name == user.pw_name
        and set(group.gr_mem) <= {user.pw_name}
        and all(
            item.pw_uid == user.pw_uid for item in pwd.getpwall() if item.pw_gid == gid
        )
    )


def _writable_by_others(info):
    """The rule of setup_lib/version.py, which is loaded only after these checks.

    Group write is harmless only for the user's own private group. Callers also
    refuse ACLs, which can hide behind it.
    """
    mode = info.st_mode
    return bool(mode & 0o002 or mode & 0o020 and not _private_group(info.st_gid))


def _mount_id(fd):
    with open(f"/proc/self/fdinfo/{fd}", "rb") as info:
        data = info.read(65537)
    entries = [
        line.split(b":", 1)[1].strip()
        for line in data.splitlines()
        if line.startswith(b"mnt_id:")
    ]
    if (
        len(data) > 65536
        or len(entries) != 1
        or not entries[0].isdigit()
        or int(entries[0]) <= 0
    ):
        raise DistributionError("cannot determine filesystem mount ID")
    return int(entries[0])


def _directory(path):
    """Open an absolute directory without symlinks and check its ancestors."""
    path = _absolute(path)
    parts = path.parts[1:]
    if not parts:
        raise DistributionError("filesystem root is not a supported directory")
    fd = os.open("/", DIR_FLAGS)
    try:
        for index in range(len(parts) + 1):
            info = os.fstat(fd)
            if info.st_uid not in (0, os.geteuid()):
                raise DistributionError("untrusted directory owner")
            if _writable_by_others(info) and not info.st_mode & stat.S_ISVTX:
                raise DistributionError(
                    f"unsafe writable directory: /{'/'.join(parts[:index])}; "
                    "remove the write access of others (chmod go-w) or use another "
                    "folder"
                )
            _attributes(fd)
            if index == len(parts):
                if info.st_uid != os.geteuid() or _writable_by_others(info):
                    raise DistributionError(f"unsafe selected directory: {path}")
                _mount_id(fd)
                return fd
            child = os.open(parts[index], DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise


def _child_dir(parent, name):
    fd = os.open(name, DIR_FLAGS, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or _writable_by_others(info):
            raise DistributionError(
                f"unsafe directory ownership or permissions: {name}"
            )
        _attributes(fd)
        if _mount_id(parent) != _mount_id(fd):
            raise DistributionError("filesystem mount boundary in checked path")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _bootstrap_read(parent, name):
    before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    fd = os.open(name, FILE_FLAGS, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o7000
            or _writable_by_others(info)
            or (info.st_dev, info.st_ino) != (before.st_dev, before.st_ino)
            or info.st_size > MAX_FILE
        ):
            raise DistributionError(f"unsafe validation module: {name}")
        _attributes(fd)
        if _mount_id(parent) != _mount_id(fd):
            raise DistributionError("filesystem mount boundary in validation modules")
        data = bytearray()
        while len(data) <= MAX_FILE:
            chunk = os.read(fd, min(65536, MAX_FILE + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        after = os.fstat(fd)
        fields = (
            "st_mode",
            "st_uid",
            "st_gid",
            "st_nlink",
            "st_size",
            "st_mtime_ns",
            "st_ctime_ns",
            "st_dev",
            "st_ino",
        )
        if (
            len(data) != after.st_size
            or len(data) > MAX_FILE
            or any(getattr(info, k) != getattr(after, k) for k in fields)
        ):
            raise DistributionError("validation module changed while reading")
        _attributes(fd)
        return bytes(data)
    finally:
        os.close(fd)


def _libraries():
    """Load the builder's validated installer helpers, never code from a dist."""
    source = _absolute(Path(__file__).absolute().parent.parent)
    root_fd = _directory(source)
    try:
        lib_fd = _child_dir(root_fd, "setup_lib")
        try:
            names = ("__init__.py", "core.py", "version.py", "harness_install.py")
            initial = {name: _bootstrap_read(lib_fd, name) for name in names}
            if not stat.S_ISCHR(os.lstat("/dev/null").st_mode):
                raise DistributionError("a character-device /dev/null is required")
            package_name = "_dist_setup_" + secrets.token_hex(12)
            old_bytecode, old_prefix = sys.dont_write_bytecode, sys.pycache_prefix
            sys.dont_write_bytecode = True
            sys.pycache_prefix = "/dev/null"
            loaded = {}
            try:
                for name in names:
                    module_name = (
                        package_name
                        if name == "__init__.py"
                        else package_name + "." + name[:-3]
                    )
                    spec = importlib.util.spec_from_file_location(
                        module_name,
                        source / "setup_lib" / name,
                        submodule_search_locations=[str(source / "setup_lib")]
                        if name == "__init__.py"
                        else None,
                    )
                    if spec is None or spec.loader is None:
                        raise DistributionError("cannot load validation modules")
                    module = importlib.util.module_from_spec(spec)
                    sys.modules[module_name] = module
                    spec.loader.exec_module(module)
                    loaded[name] = module
                if any(
                    _bootstrap_read(lib_fd, name) != initial[name] for name in names
                ):
                    raise DistributionError("validation modules changed while loading")
                return loaded["core.py"], loaded["harness_install.py"], initial
            finally:
                for name in list(sys.modules):
                    if name == package_name or name.startswith(package_name + "."):
                        del sys.modules[name]
                sys.dont_write_bytecode, sys.pycache_prefix = old_bytecode, old_prefix
        finally:
            os.close(lib_fd)
    finally:
        os.close(root_fd)


def _read(core, root_fd, path):
    item = core._read_target(root_fd, path)
    if item is None:
        raise DistributionError(f"missing input: {path}")
    return item[0]


def _payload_paths(core, harness):
    return (
        ["files/" + path for path in core.PAYLOAD_FILES]
        + [f"harness/subagent/{name}.json" for name in harness.ROLES]
        + [f"provenance/{harness.CALLABLE}.json"]
    )


def _validate_payload(core, harness, directory, data):
    core._load_payload(directory / "payload/files")
    harness._specs(directory / "payload/files")
    manifest = core._json(data["payload/manifest.json"])
    records = (
        manifest["source_files"]
        + manifest["harness_snapshots"]
        + manifest["provenance_only"]
    )
    paths = _payload_paths(core, harness)
    by_path = {record["path"]: record for record in records}
    if (
        len(records) != len(paths)
        or len(by_path) != len(paths)
        or set(by_path) != set(paths)
    ):
        raise DistributionError("invalid payload inventory")
    for path in paths:
        record = by_path[path]
        raw = data["payload/" + path]
        if hashlib.sha256(raw).hexdigest() != record["sha256"]:
            raise DistributionError(f"payload digest mismatch: {path}")
        if path.startswith(("harness/", "provenance/")):
            snapshot = core._json(raw)
            source = snapshot["source"]
            for key, expected_type in (
                ("id", str),
                ("kind", str),
                ("scope", str),
                ("version", int),
            ):
                value, expected = source[key], record["source_" + key]
                if (
                    type(value) is not expected_type
                    or type(expected) is not expected_type
                    or value != expected
                ):
                    raise DistributionError(f"inconsistent provenance source: {path}")
            for key, expected_type in (("derived", bool), ("status", str)):
                value, expected = snapshot[key], record[key]
                if (
                    type(value) is not expected_type
                    or type(expected) is not expected_type
                    or value != expected
                ):
                    raise DistributionError(f"inconsistent provenance {key}: {path}")
            entry = snapshot["entry"].copy()
            content = entry["content"]
            for adaptation in reversed(snapshot["adaptations"]):
                if content.count(adaptation["to"]) != 1:
                    raise DistributionError(f"invalid provenance adaptations: {path}")
                content = content.replace(adaptation["to"], adaptation["from"], 1)
            entry["content"] = content
            original = json.dumps(
                entry, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
            if (
                hashlib.sha256(content.encode("utf-8")).hexdigest()
                != record["source_content_sha256"]
                or hashlib.sha256(original).hexdigest()
                != record["source_fields_sha256"]
                or snapshot["source"]["content_sha256"]
                != record["source_content_sha256"]
                or snapshot["source"]["fields_sha256"] != record["source_fields_sha256"]
            ):
                raise DistributionError(f"invalid provenance hashes: {path}")


def _paths(core, harness):
    return (
        ["setup.sh", "installer.py", "cleanup.py"]
        + ["setup_lib/" + name for name in MODULES]
        + ["scripts/build_dist.py", "scripts/build_offline.py"]
        + ["payload/manifest.json"]
        + ["payload/" + path for path in _payload_paths(core, harness)]
        + ["serena/requirements.txt", "serena/build-requirements.txt"]
        + ["serena/language-servers.json"]
        + ["web/requirements.txt", "web/browser.json"]
        + ["README.md", "docs/SETTINGS.md", "LICENSE.md", "THIRD-PARTY.md"]
    )


def _directories(paths):
    return {
        "/".join(path.split("/")[:index])
        for path in paths
        for index in range(1, len(path.split("/")))
    }


def _verify_helpers(data, helpers):
    for name, content in helpers.items():
        if data["setup_lib/" + name] != content:
            raise DistributionError(f"validation module differs: {name}")


def _verify_tree(core, harness, helpers, directory):
    root_fd = _directory(directory)
    try:
        paths = _paths(core, harness)
        directories = _directories(paths)
        for relative in [""] + sorted(directories):
            if relative:
                parent, name = core._parent(root_fd, relative)
                if parent is None:
                    raise DistributionError(f"missing directory: {relative}")
                try:
                    fd = _child_dir(parent, name)
                finally:
                    os.close(parent)
            else:
                fd = os.dup(root_fd)
            try:
                if stat.S_IMODE(os.fstat(fd).st_mode) != 0o755:
                    raise DistributionError(
                        f"invalid directory mode: {relative or '.'}"
                    )
                prefix = relative + "/" if relative else ""
                expected = {
                    p[len(prefix) :].split("/")[0]
                    for p in paths
                    if p.startswith(prefix)
                }
                if set(core._listdir(fd)) != expected:
                    raise DistributionError(
                        f"unexpected directory contents: {relative or '.'}"
                    )
            finally:
                os.close(fd)
        result = {}
        for path in paths:
            item = core._read_target(root_fd, path)
            if item is None or item[1] != (0o755 if path == "setup.sh" else 0o644):
                raise DistributionError(f"missing file or invalid mode: {path}")
            result[path] = item[0]
        _verify_helpers(result, helpers)
        _validate_payload(core, harness, directory, result)
        return result
    finally:
        os.close(root_fd)


def _rename_noreplace(parent_fd, source, destination):
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameat2
    except AttributeError as exc:
        raise DistributionError("atomic no-replace rename is unavailable") from exc
    rename.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    rename.restype = ctypes.c_int
    if (
        rename(parent_fd, os.fsencode(source), parent_fd, os.fsencode(destination), 1)
        != 0
    ):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), destination)


def _identity(fd):
    info = os.fstat(fd)
    return info.st_dev, info.st_ino


def _parent_unchanged(path, fd):
    actual = _directory(path)
    try:
        if _identity(actual) != _identity(fd) or _mount_id(actual) != _mount_id(fd):
            raise DistributionError("output parent changed during build")
    finally:
        os.close(actual)


def _scratch_name(target):
    return "." + target + ".tmp-" + secrets.token_hex(12)


def _cleanup(parent, name, identity, is_dir, display):
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    if (info.st_dev, info.st_ino) != identity or info.st_uid != os.geteuid():
        raise DistributionError(f"scratch changed; inspect manually: {display}")
    try:
        if is_dir:
            shutil.rmtree(name, dir_fd=parent)
        else:
            os.unlink(name, dir_fd=parent)
    except OSError as exc:
        raise DistributionError(
            f"could not remove scratch; inspect manually: {display}"
        ) from exc


def _verify_archive(core, parent, name, identity, data):
    fd = os.open(name, FILE_FLAGS, dir_fd=parent)
    try:
        info = os.fstat(fd)
        core._check_file(info)
        core._check_attributes(fd)
        core._check_mount(parent, fd)
        if _identity(fd) != identity or stat.S_IMODE(info.st_mode) != 0o644:
            raise DistributionError("archive scratch changed")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            try:
                with tarfile.open(fileobj=stream, mode="r:gz") as tar:
                    directories = [""] + sorted(_directories(data))
                    paths = directories + sorted(data)
                    members = tar.getmembers()
                    if len(members) != len(paths):
                        raise DistributionError("unexpected archive contents")
                    for path, member in zip(paths, members):
                        expected = "prime-agent-setup" + ("/" + path if path else "")
                        mode = (
                            0o755
                            if path in directories or path == "setup.sh"
                            else 0o644
                        )
                        if (
                            member.name != expected
                            or member.mode != mode
                            or member.uid != 0
                            or member.gid != 0
                            or member.uname != ""
                            or member.gname != ""
                            or member.mtime != 0
                        ):
                            raise DistributionError("unexpected archive metadata")
                        if path in directories:
                            if not member.isdir():
                                raise DistributionError(
                                    "unexpected archive directory type"
                                )
                        else:
                            if not member.isfile():
                                raise DistributionError("unexpected archive file type")
                            content = tar.extractfile(member)
                            if content is None or content.read() != data[path]:
                                raise DistributionError(f"archive bytes differ: {path}")
            except tarfile.TarError as exc:
                raise DistributionError("invalid staged archive") from exc
            after = os.fstat(stream.fileno())
            fields = (
                "st_mode",
                "st_uid",
                "st_gid",
                "st_nlink",
                "st_size",
                "st_mtime_ns",
                "st_ctime_ns",
                "st_dev",
                "st_ino",
            )
            if any(getattr(info, field) != getattr(after, field) for field in fields):
                raise DistributionError("archive changed during verification")
            core._check_attributes(stream.fileno())
            core._check_mount(parent, stream.fileno())
    finally:
        if fd >= 0:
            os.close(fd)


def _build(core, harness, helpers, root, output):
    if not output.name:
        raise DistributionError("output must name a directory")
    root_fd = _directory(root)
    try:
        readme_source = "docs/INSTALL-DIST.md"
        if core._read_target(root_fd, readme_source) is None:
            # An unpacked release archive already has the installation guide
            # at its root README.md and no docs/INSTALL-DIST.md.
            readme_source = "README.md"
        data = {}
        for path in _paths(core, harness):
            source = readme_source if path == "README.md" else path
            item = core._read_target(root_fd, source)
            if item is None:
                raise DistributionError(f"missing input: {source}")
            if path == "setup.sh" and not item[1] & 0o111:
                raise DistributionError("source setup.sh must be executable")
            data[path] = item[0]
        _verify_helpers(data, helpers)
        _validate_payload(core, harness, root, data)
        parent = _directory(output.parent)
        try:
            scratch = _scratch_name(output.name)
            previous_umask = os.umask(0o077)
            try:
                os.mkdir(scratch, 0o700, dir_fd=parent)
            finally:
                os.umask(previous_umask)
            created = os.stat(scratch, dir_fd=parent, follow_symlinks=False)
            identity = (created.st_dev, created.st_ino)
            published = False
            try:
                stage = _child_dir(parent, scratch)
                try:
                    if _identity(stage) != identity:
                        raise DistributionError("scratch changed while opening")
                    os.fchmod(stage, 0o755)
                    for path, content in data.items():
                        previous_umask = os.umask(0o077)
                        try:
                            target, name = core._parent(stage, path, create=True)
                        finally:
                            os.umask(previous_umask)
                        try:
                            core._write_file(
                                target,
                                name,
                                content,
                                0o755 if path == "setup.sh" else 0o644,
                            )
                        finally:
                            os.close(target)
                    for path in sorted(
                        _directories(data), key=lambda p: (p.count("/"), p)
                    ):
                        target, name = core._parent(stage, path)
                        try:
                            fd = _child_dir(target, name)
                            try:
                                os.fchmod(fd, 0o755)
                            finally:
                                os.close(fd)
                        finally:
                            os.close(target)
                    staged = _verify_tree(
                        core, harness, helpers, output.parent / scratch
                    )
                    if staged != data:
                        raise DistributionError("staged bytes differ from source")
                    for path, content in data.items():
                        source = readme_source if path == "README.md" else path
                        if _read(core, root_fd, source) != content:
                            raise DistributionError(
                                f"source changed during build: {source}"
                            )
                    _parent_unchanged(output.parent, parent)
                    _rename_noreplace(parent, scratch, output.name)
                    published = True
                finally:
                    os.close(stage)
            finally:
                if not published:
                    _cleanup(parent, scratch, identity, True, output.parent / scratch)
        finally:
            os.close(parent)
    finally:
        os.close(root_fd)


def build(root: Path, output: Path):
    """Create a fresh validated distribution directory; never replace a path."""
    root, output = _absolute(root), _absolute(output)
    core, harness, helpers = _libraries()
    try:
        _build(core, harness, helpers, root, output)
    except core.SetupError as exc:
        raise DistributionError(str(exc)) from exc


def _write_archive(core, harness, helpers, dist, archive):
    if archive == dist or archive.is_relative_to(dist):
        raise DistributionError("archive must be outside the distribution")
    data = _verify_tree(core, harness, helpers, dist)
    parent = _directory(archive.parent)
    try:
        scratch = _scratch_name(archive.name)
        fd = os.open(
            scratch,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=parent,
        )
        identity = _identity(fd)
        published = False
        try:
            if _mount_id(parent) != _mount_id(fd):
                raise DistributionError("filesystem mount boundary in archive")
            _attributes(fd)
            os.fchmod(fd, 0o644)
            with os.fdopen(fd, "wb") as stream:
                fd = -1
                with gzip.GzipFile(
                    filename="", mode="wb", fileobj=stream, mtime=0
                ) as compressed:
                    with tarfile.open(
                        fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT
                    ) as tar:
                        for path in [""] + sorted(_directories(data)) + sorted(data):
                            name = "prime-agent-setup" + ("/" + path if path else "")
                            item = tarfile.TarInfo(name)
                            item.uid = item.gid = item.mtime = 0
                            item.uname = item.gname = ""
                            if path not in data:
                                item.type = tarfile.DIRTYPE
                                item.mode = 0o755
                                tar.addfile(item)
                            else:
                                item.mode = 0o755 if path == "setup.sh" else 0o644
                                item.size = len(data[path])
                                tar.addfile(item, io.BytesIO(data[path]))
                stream.flush()
                os.fsync(stream.fileno())
            _verify_archive(core, parent, scratch, identity, data)
            if _verify_tree(core, harness, helpers, dist) != data:
                raise DistributionError("distribution changed during archive creation")
            _parent_unchanged(archive.parent, parent)
            _rename_noreplace(parent, scratch, archive.name)
            published = True
        finally:
            if fd >= 0:
                os.close(fd)
            if not published:
                _cleanup(parent, scratch, identity, False, archive.parent / scratch)
    finally:
        os.close(parent)


def write_archive(dist: Path, archive: Path):
    """Write a deterministic tar.gz outside dist, refusing existing targets."""
    dist, archive = _absolute(dist), _absolute(archive)
    core, harness, helpers = _libraries()
    try:
        _write_archive(core, harness, helpers, dist, archive)
    except core.SetupError as exc:
        raise DistributionError(str(exc)) from exc


def language_server_components(data):
    """The packages that language-servers.json pins, as CycloneDX components."""
    found = {}
    document = json.loads(data)
    for server in document["servers"].values():
        if "lock" not in server:
            name, version = server["url"].removeprefix(GALLERY + "/package/").split("/")
            found[f"pkg:nuget/{name}@{version}?repository_url={GALLERY}"] = (
                name,
                version,
            )
            continue
        for path, entry in server["lock"]["packages"].items():
            if path:
                name = path.rpartition("node_modules/")[2]
                purl = f"pkg:npm/{name.replace('@', '%40')}@{entry['version']}"
                found[purl] = name, entry["version"]
    pses = document.get("powershell_editor_services")
    if pses is not None:
        match = GITHUB_PACKAGE.fullmatch(str(pses.get("url", "")))
        if match is None:
            raise DistributionError("invalid PowerShellEditorServices pin")
        owner, name, version, _asset = match.groups()
        found[f"pkg:github/{owner}/{name}@{version}"] = (name, version)
    evidence = {"occurrences": [{"location": "/" + SERVERS}]}
    return [
        {
            "bom-ref": purl,
            "type": "library",
            "name": name,
            "version": version,
            "purl": purl,
            "evidence": evidence,
        }
        for purl, (name, version) in sorted(found.items())
    ]


def add_language_servers(archive: Path, sbom: Path):
    """Add the language servers pinned in the archive to Syft's SBOM of it.

    Syft lists no packages from language-servers.json; verify_dist_sbom.py checks
    that the SBOM lists exactly these.
    """
    with tarfile.open(_absolute(archive), "r:gz") as tar:
        member = tar.extractfile(SERVERS)
        if member is None:
            raise DistributionError("the archive has no language-servers.json")
        data = member.read()
    sbom = _absolute(sbom)
    document = json.loads(sbom.read_bytes())
    document["components"].extend(language_server_components(data))
    sbom.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", default=str(Path(__file__).absolute().parent.parent / "dist")
    )
    parser.add_argument("--archive")
    parser.add_argument(
        "--sbom",
        help="only add the language servers pinned in --archive to this SBOM of it",
    )
    args = parser.parse_args(argv)
    try:
        if args.sbom:
            if not args.archive:
                raise DistributionError("--sbom needs --archive")
            add_language_servers(Path(args.archive), Path(args.sbom))
            print(f"Listed the pinned language servers in: {args.sbom}")
            return 0
        output = _absolute(args.output)
        archive = _absolute(args.archive) if args.archive else None
        if archive is not None and (
            archive == output or archive.is_relative_to(output)
        ):
            raise DistributionError("archive must be outside the distribution")
        root = Path(__file__).absolute().parent.parent
        build(root, output)
        print(f"Created distribution: {output}", flush=True)
        if archive is not None:
            write_archive(output, archive)
            print(f"Created archive: {archive}")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"build_dist: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
