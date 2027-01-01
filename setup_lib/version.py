"""Check selected Prime Agent and uv CLIs without using their configuration.

This executes a trusted local binary, not a sandbox. A malicious executable can
ignore the sanitized environment and write arbitrary absolute paths.
"""

import functools
import grp
import os
import pwd
import re
import selectors
import signal
import stat
import subprocess
import time


class VersionError(Exception):
    """The installed CLI is unavailable, unsafe to query, or unsupported."""


_PATH_FLAGS = os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC
_MAX_RUNTIME_NODES = 4096
_MAX_RUNTIME_BYTES = 64 * 1024 * 1024
# The standard shared temporary roots (root-owned sticky); a writable directory
# inside them must have a protected child.
_SHARED_TMP_ROOTS = (("tmp",), ("var", "tmp"))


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


def attributes(file):
    """Extended attributes, without the label that SELinux puts on every file."""
    return [name for name in os.listxattr(file) if name != "security.selinux"]


def writable_by_others(mode, gid):
    """Group write is harmless only for the user's own private group.

    Callers that accept it must also refuse ACLs, which can hide behind it.
    """
    return bool(mode & 0o002 or mode & 0o020 and not _private_group(gid))


def _trusted_info(fd, *, directory, executable=False):
    info = os.fstat(fd)
    if info.st_uid not in (0, os.geteuid()):
        raise VersionError("untrusted owner in executable or runtime path")
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise VersionError("invalid executable or runtime directory")
        sticky_root = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
        if writable_by_others(info.st_mode, info.st_gid) and not sticky_root:
            raise VersionError("writable executable or runtime ancestor")
    else:
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_mode & 0o7000
            or writable_by_others(info.st_mode, info.st_gid)
            or (executable and not info.st_mode & 0o111)
        ):
            raise VersionError("unsafe executable or runtime file")
    try:
        if attributes(f"/proc/self/fd/{fd}"):
            raise VersionError("executable or runtime attributes are unsupported")
    except OSError as exc:
        raise VersionError("cannot inspect executable or runtime attributes") from exc
    return info


def _runtime_mount(parent, child):
    # Imported lazily because core itself imports this version module.
    from . import core

    try:
        core._check_mount(parent, child)
    except core.SetupError as exc:
        raise VersionError(
            "filesystem mount boundary in executable or runtime path"
        ) from exc


def _trusted_open(
    path,
    *,
    directory=False,
    executable=False,
    mount_anchor=None,
    allow_root_sticky=False,
):
    text = os.fspath(path)
    if not os.path.isabs(text) or any(part in (".", "..") for part in text.split("/")):
        raise VersionError(
            "executable and runtime paths must be absolute and normalized"
        )
    parts = [part for part in text.split("/") if part]
    if not parts:
        raise VersionError(
            "filesystem root is not a supported executable or runtime path"
        )
    anchor_parts = None
    if mount_anchor is not None:
        anchor_text = os.fspath(mount_anchor)
        if not os.path.isabs(anchor_text) or any(
            part in (".", "..") for part in anchor_text.split("/")
        ):
            raise VersionError("runtime mount anchor must be absolute and normalized")
        anchor_parts = [part for part in anchor_text.split("/") if part]
        if (
            len(parts) <= len(anchor_parts)
            or parts[: len(anchor_parts)] != anchor_parts
        ):
            raise VersionError("runtime mount anchor is outside the checked path")
    fd = os.open("/", _PATH_FLAGS | os.O_DIRECTORY)
    try:
        root_info = _trusted_info(fd, directory=True)
        if root_info.st_mode & 0o022:
            raise VersionError("writable filesystem root is unsupported")
        sticky_needs_protected_child = False
        traversed = []
        for index, part in enumerate(parts):
            traversed.append(part)
            last = index == len(parts) - 1
            want_directory = not last or directory
            child = os.open(part, _PATH_FLAGS, dir_fd=fd)
            try:
                if (anchor_parts is not None and index >= len(anchor_parts)) or (
                    last and not want_directory
                ):
                    _runtime_mount(fd, child)
                info = _trusted_info(
                    child, directory=want_directory, executable=last and executable
                )
                if want_directory:
                    if writable_by_others(info.st_mode, info.st_gid):
                        if (
                            tuple(traversed) not in _SHARED_TMP_ROOTS
                            and not allow_root_sticky
                        ):
                            raise VersionError("unsupported writable ancestor")
                        if sticky_needs_protected_child:
                            raise VersionError(
                                "sticky ancestor lacks a protected subtree"
                            )
                        sticky_needs_protected_child = True
                    elif sticky_needs_protected_child:
                        sticky_needs_protected_child = False
                elif sticky_needs_protected_child:
                    raise VersionError("sticky ancestor lacks a protected subtree")
            except VersionError as exc:
                os.close(child)
                raise VersionError(f"/{'/'.join(traversed)}: {exc}") from exc
            except BaseException:
                os.close(child)
                raise
            os.close(fd)
            fd = child
        if sticky_needs_protected_child:
            raise VersionError("sticky ancestor lacks a protected subtree")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _binary_header(path, *, mount_anchor=None):
    try:
        fd = _trusted_open(path, executable=True, mount_anchor=mount_anchor)
        try:
            info = os.fstat(fd)
            flags = os.O_RDONLY | os.O_CLOEXEC
            if info.st_uid == os.geteuid():
                flags |= os.O_NOATIME
            reader = os.open(f"/proc/self/fd/{fd}", flags)
            try:
                _runtime_mount(fd, reader)
                current = os.fstat(reader)
                if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                    raise VersionError("executable changed while opening")
                return os.read(reader, 16)
            finally:
                os.close(reader)
        finally:
            os.close(fd)
    except OSError as exc:
        raise VersionError(f"cannot safely inspect {path}") from exc


def _native_binary(path):
    header = _binary_header(path)
    if header.startswith(b"\x7fELF"):
        parent = os.path.dirname(os.fspath(path))
        if (
            os.path.basename(parent) == "prime-agent"
            and os.path.basename(os.path.dirname(parent)) == "share"
        ):
            _binary_header(path, mount_anchor=os.path.dirname(parent))
        return os.fspath(path)
    if header.startswith((b"#!/bin/sh\n", b"#!/bin/sh\r\n")):
        native = os.path.join(
            os.path.dirname(os.path.dirname(os.fspath(path))),
            "share",
            "prime-agent",
            "prime-agent",
        )
        if not _binary_header(
            native, mount_anchor=os.path.dirname(os.path.dirname(native))
        ).startswith(b"\x7fELF"):
            raise VersionError("adjacent Prime Agent executable is not native ELF")
        return native
    raise VersionError("unsupported Prime Agent executable layout")


def trusted_launcher(name="prime-agent"):
    """Return the first trusted absolute PATH candidate, or None if absent."""
    if name not in ("prime-agent", "uv"):
        raise VersionError("unsupported executable name")
    raw_path = os.environ.get("PATH", os.defpath)
    for directory in raw_path.split(os.pathsep):
        if (
            not directory
            or not os.path.isabs(directory)
            or any(part in (".", "..") for part in directory.split("/"))
        ):
            continue
        # Skip entries where the lookup fails (missing, not a directory, not
        # searchable, broken mount): the shell cannot run the command from
        # there either. Present candidates fail closed.
        try:
            os.stat(os.path.join(directory, name), follow_symlinks=False)
        except OSError:
            continue
        candidate = os.path.join(directory, name)
        try:
            try:
                fd = _trusted_open(directory, directory=True)
            except OSError as exc:
                raise VersionError("cannot safely inspect PATH directory") from exc
            try:
                try:
                    os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise VersionError("cannot safely inspect PATH candidate") from exc
                if name == "prime-agent":
                    _native_binary(candidate)
                elif not _binary_header(candidate).startswith(b"\x7fELF"):
                    raise VersionError("unsupported uv executable layout")
                return candidate
            finally:
                os.close(fd)
        except VersionError as exc:
            raise VersionError(
                f"cannot use {candidate} ({exc}); setup needs the program itself, not "
                "a link, and only you or root may be able to change it and its "
                f"folders. Put such a {name} first on PATH or remove this one, then "
                "run setup again"
            ) from exc
    return None


def trusted_binary():
    launcher = trusted_launcher()
    if launcher is None:
        raise VersionError("prime-agent executable not found in trusted absolute PATH")
    return _native_binary(launcher)


def trusted_directory_exists(path, *, mount_anchor=None):
    if mount_anchor is None:
        mount_anchor = os.path.dirname(os.fspath(path))
    try:
        fd = _trusted_open(path, directory=True, mount_anchor=mount_anchor)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise VersionError("cannot safely inspect runtime directory") from exc
    os.close(fd)
    return True


def trusted_runtime_tree(path, *, mount_anchor=None):
    if mount_anchor is None:
        mount_anchor = os.path.dirname(os.fspath(path))
    try:
        root = _trusted_open(path, directory=True, mount_anchor=mount_anchor)
    except OSError as exc:
        raise VersionError("cannot safely inspect runtime package") from exc
    nodes, size = 0, 0

    def visit(directory):
        nonlocal nodes, size
        info = os.fstat(directory)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        if info.st_uid == os.geteuid():
            flags |= os.O_NOATIME
        listing = os.open(".", flags, dir_fd=directory)
        try:
            _runtime_mount(directory, listing)
            with os.scandir(listing) as entries:
                for entry in entries:
                    nodes += 1
                    if nodes > _MAX_RUNTIME_NODES:
                        raise VersionError("runtime package exceeds node limit")
                    if entry.name == ".git":
                        raise VersionError(
                            "runtime package repository metadata is unsupported"
                        )
                    if entry.name == "__pycache__" or entry.name.endswith(".pyc"):
                        continue
                    child = os.open(entry.name, _PATH_FLAGS, dir_fd=directory)
                    try:
                        _runtime_mount(directory, child)
                        child_info = os.fstat(child)
                        if stat.S_ISDIR(child_info.st_mode):
                            _trusted_info(child, directory=True)
                            if writable_by_others(
                                child_info.st_mode, child_info.st_gid
                            ):
                                raise VersionError("writable runtime package directory")
                            visit(child)
                        else:
                            _trusted_info(child, directory=False)
                            size += child_info.st_size
                            if size > _MAX_RUNTIME_BYTES:
                                raise VersionError("runtime package exceeds size limit")
                    finally:
                        os.close(child)
        finally:
            os.close(listing)

    try:
        visit(root)
    except (OSError, RecursionError) as exc:
        raise VersionError("cannot safely inspect runtime package") from exc
    finally:
        os.close(root)


def trusted_read(
    path, *, limit=1024 * 1024, mount_anchor=None, allow_root_sticky=False
):
    try:
        fd = _trusted_open(
            path, mount_anchor=mount_anchor, allow_root_sticky=allow_root_sticky
        )
        try:
            expected = os.fstat(fd)
            flags = os.O_RDONLY | os.O_CLOEXEC
            if expected.st_uid == os.geteuid():
                flags |= os.O_NOATIME
            reader = os.open(f"/proc/self/fd/{fd}", flags)
            try:
                _runtime_mount(fd, reader)
                actual = os.fstat(reader)
                if (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino):
                    raise VersionError("runtime file changed while opening")
                chunks, total = [], 0
                while total <= limit:
                    chunk = os.read(reader, min(65536, limit + 1 - total))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                if total > limit:
                    raise VersionError("runtime metadata exceeds size limit")
                return b"".join(chunks)
            finally:
                os.close(reader)
        finally:
            os.close(fd)
    except OSError as exc:
        raise VersionError("cannot safely read runtime metadata") from exc


def _require_sigchld_default():
    if signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
        raise VersionError("non-default SIGCHLD handling is unsupported")
    if any(
        not hasattr(os, name)
        for name in ("waitid", "P_PID", "WEXITED", "WNOHANG", "WNOWAIT")
    ):
        raise VersionError("safe child process observation is unavailable")
    try:
        os.waitid(os.P_PID, os.getpid(), os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        pass
    except OSError as exc:
        raise VersionError("safe child process observation is unavailable") from exc
    else:
        raise VersionError("unexpected child process observation")


def _stop_group(process):
    # Keep the leader unreaped until its group is killed, preventing PID reuse.
    try:
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except OSError as exc:
        raise VersionError(
            "child ownership is unavailable; no process group signalled"
        ) from exc
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        return process.wait(timeout=2)
    except subprocess.TimeoutExpired as exc:
        raise VersionError("installer child process could not be stopped") from exc


def _wait_group(process, deadline):
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise VersionError("installer child process timed out")
        try:
            state = os.waitid(
                os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT
            )
        except OSError as exc:
            raise VersionError(
                "child ownership is unavailable; no process group signalled"
            ) from exc
        if state is not None:
            return _stop_group(process)
        time.sleep(min(0.01, remaining))


def _query_version(binary, name):
    """Run only a trusted CLI's --version with no secrets or usable HOME/TMP."""
    _require_sigchld_default()
    env = {
        "HOME": "/dev/null",
        "TMPDIR": "/dev/null",
        "TMP": "/dev/null",
        "TEMP": "/dev/null",
        "XDG_CONFIG_HOME": "/dev/null",
        "XDG_CACHE_HOME": "/dev/null",
        "XDG_DATA_HOME": "/dev/null",
        "XDG_STATE_HOME": "/dev/null",
        "PI_OFFLINE": "1",
        "UV_NO_CONFIG": "1",
        "UV_NO_CACHE": "1",
        "UV_OFFLINE": "1",
        "NO_COLOR": "1",
        "PATH": "/usr/bin:/bin",
        "LANG": "C",
    }
    proc = None
    reaped = False
    selector = selectors.DefaultSelector()
    try:
        proc = subprocess.Popen(  # noqa: S603 - trusted CLI version only
            [binary, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd="/",
            env=env,
            start_new_session=True,
        )
        stdout = proc.stdout
        if stdout is None:
            raise VersionError(f"{name} version output pipe unavailable")
        selector.register(stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + 5
        result = bytearray()
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise VersionError(f"{name} version query timed out")
            events = selector.select(left)
            if not events:
                raise VersionError(f"{name} version query timed out")
            chunk = os.read(stdout.fileno(), 4097 - len(result))
            if not chunk:
                break
            result.extend(chunk)
            if len(result) > 4096:
                raise VersionError(f"{name} version output is too large")
        code = _wait_group(proc, deadline)
        reaped = True
        return code, bytes(result)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VersionError(f"{name} version query failed") from exc
    finally:
        selector.close()
        if proc is not None:
            try:
                if not reaped:
                    _stop_group(proc)
            finally:
                if proc.stdout is not None:
                    proc.stdout.close()


def check_version(binary=None):
    """Run only prime-agent --version with no secrets or usable HOME/TMP."""
    if binary is None:
        binary = trusted_binary()
    else:
        binary = _native_binary(binary)
    code, result = _query_version(binary, "prime-agent")
    if code or not re.fullmatch(rb"(?:prime-agent\s+)?0\.10\.10\s*", result):
        raise VersionError(
            f"{binary} is not prime-agent 0.10.10, which this setup needs"
        )
    return "0.10.10"


def check_uv(binary, *, pinned=False):
    """Identify a trusted uv; require 0.14.0 for the pinned release."""
    if not _binary_header(binary).startswith(b"\x7fELF"):
        raise VersionError("unsupported uv executable layout")
    code, result = _query_version(binary, "uv")
    match = re.fullmatch(
        rb"uv ([0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?)"
        rb"(?: \([^\r\n]*\))?\r?\n?",
        result,
    )
    if code or match is None or (pinned and match.group(1) != b"0.14.0"):
        need = " 0.14.0, which this setup needs" if pinned else ""
        raise VersionError(f"{binary} does not say that it is uv{need}")
    return match.group(1).decode("ascii")
