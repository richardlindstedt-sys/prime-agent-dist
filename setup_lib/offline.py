"""Read the verified files of an offline setup bundle.

A bundle is a directory with manifest.json and the files it lists. Every read
stays inside the bundle, refuses links, and checks the size and SHA-256 of the
manifest entry. When PRIME_AGENT_OFFLINE_BUNDLE names a bundle, setup must use
it and fail closed instead of downloading anything.
"""

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import stat

from . import core

ENV = "PRIME_AGENT_OFFLINE_BUNDLE"
MANIFEST = "manifest.json"
VERSION = 1
WHEELS = "wheels"
CHUNK = 1024 * 1024
MAX_FILE = 512 * 1024 * 1024
MAX_MANIFEST = 16 * 1024 * 1024
MAX_ENTRIES = 20000
SHA256 = re.compile(r"[0-9a-f]{64}")

# CPython 3.13 for offline Serena and web virtual environments, from
# python-build-standalone release 20261215 (install_only_stripped).
PYTHON_RUNTIME = {
    machine: {
        "folder": "python",
        "program": "bin/python3",
        "url": (
            "https://github.com/astral-sh/python-build-standalone/releases/"
            f"download/20261215/cpython-3.13.18%2B20261215-{arch}-"
            "unknown-linux-gnu-install_only_stripped.tar.gz"
        ),
        "size": size,
        "sha256": sha256,
        "top": "python",
    }
    for machine, arch, size, sha256 in (
        (
            "x86_64",
            "x86_64",
            31647691,
            "ff74eb4cbfedf13968cb04545b4626bbcd1c05bf976f7dbaa625cb5143ef44b7",
        ),
        (
            "aarch64",
            "aarch64",
            27388148,
            "6ba18019c976442543df14609e3c8d32943a85dff417900cea3fc9290a61748d",
        ),
    )
}


# CPython 3.11 for the Prime Agent kernel, from the same python-build-standalone
# release. The kernel venv is prepared from it and the bundled wheels at setup.
KERNEL_PYTHON_RUNTIME = {
    machine: {
        "version": "3.11.18",
        "folder": "python",
        "program": "bin/python3",
        "url": (
            "https://github.com/astral-sh/python-build-standalone/releases/"
            f"download/20261215/cpython-3.11.18%2B20261215-{arch}-"
            "unknown-linux-gnu-install_only_stripped.tar.gz"
        ),
        "size": size,
        "sha256": sha256,
        "top": "python",
    }
    for machine, arch, size, sha256 in (
        (
            "x86_64",
            "x86_64",
            28534998,
            "5f30d27b1b62ad31d6a229d8da25a8d331fecde5ee64f8aef0ed53be0dadd0a3",
        ),
        (
            "aarch64",
            "aarch64",
            28926096,
            "d7724ebe89a9e37ebd1e973f618c691dc434dd588994b41847215689a2e3bba0",
        ),
    )
}

# The default packages Prime Agent installs in its kernel venv, plus the
# runtime's own dependencies and the build backend for its local source.
KERNEL_EXTRA_PACKAGES = (
    "requests",
    "httpx",
    "pyyaml",
    "tomli",
    "python-dotenv",
    "pandas",
    "numpy",
    "scipy",
    "beautifulsoup4",
    "lxml",
    "pydantic",
    "tyro",
    "pillow",
)
KERNEL_REQUIREMENTS = (
    "mcp>=2.2,<3",
    "pyjwt>=2.15,<3",
    "opentelemetry-api>=1.45.1,<2",
    *KERNEL_EXTRA_PACKAGES,
    "dill",
    "hatchling",
    "editables",
)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise core.SetupError("offline bundle manifest has a duplicate key")
        result[key] = value
    return result


def _safe_parts(text):
    if (
        type(text) is not str
        or not text
        or "\x00" in text
        or "\\" in text
        or text.startswith("/")
    ):
        raise core.SetupError("offline bundle manifest has an unsafe path")
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise core.SetupError("offline bundle manifest has an unsafe path")
    return parts


def _read_fd(fd, limit):
    chunks = []
    size = 0
    while size <= limit:
        chunk = os.read(fd, min(CHUNK, limit + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    if size > limit:
        raise core.SetupError("offline bundle manifest is too large")
    return b"".join(chunks)


def _open_relative(root_fd, parts, flags, mode=0o600):
    current = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            try:
                child = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=current,
                )
            except OSError as exc:
                raise core.SetupError(
                    "offline bundle path is missing or unsafe: " + "/".join(parts)
                ) from exc
            os.close(current)
            current = child
        try:
            return os.open(parts[-1], flags, mode, dir_fd=current)
        except OSError as exc:
            raise core.SetupError(
                "offline bundle file is missing or unsafe: " + "/".join(parts)
            ) from exc
    finally:
        os.close(current)


class Bundle:
    """A parsed manifest and verified access to its files."""

    def __init__(self, directory):
        self.directory = Path(os.path.abspath(directory))
        try:
            self._root = os.open(
                self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
            )
        except OSError as exc:
            raise core.SetupError(
                f"offline bundle is not a readable directory: {directory}"
            ) from exc
        try:
            self._manifest = self._load_manifest()
        except BaseException:
            os.close(self._root)
            raise

    def close(self):
        if self._root is not None:
            os.close(self._root)
            self._root = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()

    def _load_manifest(self):
        fd = _open_relative(
            self._root,
            [MANIFEST],
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
        )
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MANIFEST:
                raise core.SetupError("offline bundle manifest is not a regular file")
            data = _read_fd(fd, MAX_MANIFEST)
            if len(data) != info.st_size:
                raise core.SetupError("offline bundle manifest changed while reading")
        finally:
            os.close(fd)
        try:
            manifest = json.loads(
                data.decode("utf-8"), object_pairs_hook=_unique_object
            )
        except (UnicodeError, ValueError) as exc:
            raise core.SetupError("offline bundle manifest is not valid JSON") from exc
        if (
            type(manifest) is not dict
            or set(manifest) != {"version", "machine", "files"}
            or type(manifest["version"]) is not int
            or manifest["version"] != VERSION
            or type(manifest["machine"]) is not str
            or type(manifest["files"]) is not list
            or not 0 < len(manifest["files"]) <= MAX_ENTRIES
        ):
            raise core.SetupError("offline bundle manifest has an invalid form")
        if manifest["machine"] != platform.machine():
            raise core.SetupError(
                f"offline bundle is for {manifest['machine']}, "
                f"this computer is {platform.machine()}"
            )
        entries, urls, paths = {}, set(), set()
        for entry in manifest["files"]:
            if (
                type(entry) is not dict
                or set(entry) != {"url", "path", "size", "sha256"}
                or type(entry["url"]) is not str
                or not entry["url"].startswith("https://")
                or any(c in entry["url"] for c in "\r\n\x00")
                or type(entry["path"]) is not str
                or type(entry["size"]) is not int
                or isinstance(entry["size"], bool)
                or not 0 <= entry["size"] <= MAX_FILE
                or type(entry["sha256"]) is not str
                or not SHA256.fullmatch(entry["sha256"])
            ):
                raise core.SetupError("offline bundle manifest has an invalid entry")
            parts = _safe_parts(entry["path"])
            if entry["url"] in urls or tuple(parts) in paths:
                raise core.SetupError("offline bundle manifest has duplicate entries")
            urls.add(entry["url"])
            paths.add(tuple(parts))
            entries[entry["url"]] = (entry, parts)
        return entries

    def _entry(self, url, size=None, sha256=None):
        if type(url) is not str or url not in self._manifest:
            raise core.SetupError(f"offline bundle has no file for {url}")
        entry, parts = self._manifest[url]
        if (size is not None and entry["size"] != size) or (
            sha256 is not None and entry["sha256"] != sha256
        ):
            raise core.SetupError(
                f"offline bundle file for {url} does not match its pinned size and hash"
            )
        return entry, parts

    def _verify_fd(self, url, entry, fd):
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != entry["size"]:
            raise core.SetupError(
                f"offline bundle file for {url} does not match its manifest size and hash"
            )
        digest, size = hashlib.sha256(), 0
        while chunk := os.read(fd, CHUNK):
            digest.update(chunk)
            size += len(chunk)
            if size > entry["size"]:
                raise core.SetupError(
                    f"offline bundle file for {url} does not match its manifest size and hash"
                )
        if size != entry["size"] or digest.hexdigest() != entry["sha256"]:
            raise core.SetupError(
                f"offline bundle file for {url} does not match its manifest size and hash"
            )

    def read(self, url, *, size=None, sha256=None):
        entry, parts = self._entry(url, size, sha256)
        fd = _open_relative(
            self._root,
            parts,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
        )
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size != entry["size"]:
                raise core.SetupError(
                    f"offline bundle file for {url} does not match its manifest size and hash"
                )
            chunks, digest, total = [], hashlib.sha256(), 0
            while total <= entry["size"]:
                chunk = os.read(fd, min(CHUNK, entry["size"] + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                digest.update(chunk)
                total += len(chunk)
            if total != entry["size"] or digest.hexdigest() != entry["sha256"]:
                raise core.SetupError(
                    f"offline bundle file for {url} does not match its manifest size and hash"
                )
            return b"".join(chunks)
        finally:
            os.close(fd)

    def path(self, url, *, size=None, sha256=None):
        entry, parts = self._entry(url, size, sha256)
        fd = _open_relative(
            self._root,
            parts,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
        )
        try:
            self._verify_fd(url, entry, fd)
        finally:
            os.close(fd)
        return self.directory.joinpath(*parts)

    def copy(self, url, target, *, size=None, sha256=None):
        entry, parts = self._entry(url, size, sha256)
        source = _open_relative(
            self._root,
            parts,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
        )
        try:
            info = os.fstat(source)
            if not stat.S_ISREG(info.st_mode) or info.st_size != entry["size"]:
                raise core.SetupError(
                    f"offline bundle file for {url} does not match its manifest size and hash"
                )
            try:
                target_fd = os.open(
                    target,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    0o600,
                )
            except OSError as exc:
                raise core.SetupError(f"cannot write {target}: {exc}") from exc
            digest, total = hashlib.sha256(), 0
            try:
                while chunk := os.read(source, CHUNK):
                    digest.update(chunk)
                    total += len(chunk)
                    if total > entry["size"]:
                        raise core.SetupError(
                            f"offline bundle file for {url} does not match its manifest size and hash"
                        )
                    view = memoryview(chunk)
                    while view:
                        count = os.write(target_fd, view)
                        if not count:
                            raise core.SetupError(f"short write to {target}")
                        view = view[count:]
                if total != entry["size"] or digest.hexdigest() != entry["sha256"]:
                    raise core.SetupError(
                        f"offline bundle file for {url} does not match its manifest size and hash"
                    )
            except BaseException:
                os.close(target_fd)
                try:
                    os.unlink(target)
                except OSError:
                    pass
                raise
            os.close(target_fd)
        finally:
            os.close(source)

    def _verified_directory(self, name, *, required=False):
        try:
            fd = os.open(
                name,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=self._root,
            )
        except OSError as exc:
            raise core.SetupError(f"offline bundle has no {name} directory") from exc
        try:
            actual = set(os.listdir(fd))
        finally:
            os.close(fd)
        listed = set()
        for url, (_entry, parts) in self._manifest.items():
            if parts[0] == name:
                if len(parts) != 2:
                    raise core.SetupError(f"offline bundle has an invalid {name} entry")
                listed.add(parts[1])
                self.path(url)
        if actual != listed:
            raise core.SetupError(f"offline bundle {name} inventory does not match")
        if required and not listed:
            raise core.SetupError(f"offline bundle has no files in {name}")
        return self.directory / name

    def wheels(self):
        return self._verified_directory(WHEELS)

    def kernel_wheels(self):
        return self._verified_directory(WHEELS, required=True)

    def verify(self):
        """Verify the size and hash of every file listed in the manifest."""
        for url in self._manifest:
            self.path(url)


def enabled():
    """Whether setup must use an offline bundle instead of the network."""
    return bool(os.environ.get(ENV))


def load(directory):
    return Bundle(directory)


def bundle():
    """Return the selected Bundle, None when online, or fail closed."""
    directory = os.environ.get(ENV)
    if not directory:
        return None
    return Bundle(directory)
