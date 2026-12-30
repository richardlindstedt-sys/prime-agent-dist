"""Safe tar extraction on Python 3.11.0 and later.

Python 3.12 added tarfile extraction filters; Python 3.11.4 backported them.
This module applies the same checks to each member and extracts it one by one,
so that the setup's downloads stay safe on every supported Python 3.11.
"""

from __future__ import annotations

import copy
import os
import stat
import tarfile
from typing import Any


class UnsafeMember(tarfile.TarError):
    """A tar member would escape the destination or is not plain data."""


def _normalized(name: str) -> list[str]:
    if not name or "\x00" in name or "\\" in name or name.startswith("/"):
        raise UnsafeMember(f"unsafe archive path: {name!r}")
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise UnsafeMember(f"unsafe archive path: {name!r}")
    return parts


def _inside(dest: str, path: str) -> str:
    real = os.path.realpath(path)
    try:
        inside = os.path.commonpath([real, dest]) == dest
    except ValueError:
        inside = False
    if not inside:
        raise UnsafeMember(f"archive member leads outside the destination: {path!r}")
    return real


def replace_member(member: tarfile.TarInfo, **changes: Any) -> tarfile.TarInfo:
    """Return a copy of member with changes, without Python 3.11.4's replace()."""
    adjusted: Any = copy.copy(member)
    for name, value in changes.items():
        setattr(adjusted, name, value)
    return adjusted


def check_member(member: tarfile.TarInfo, dest: str) -> tarfile.TarInfo | None:
    """Return the member with safe attributes, or None for the destination itself."""
    parts = _normalized(member.name)
    if not parts:
        if member.isdir():
            return None
        raise UnsafeMember(f"invalid archive root: {member.name!r}")
    if not (member.isreg() or member.isdir() or member.issym() or member.islnk()):
        raise UnsafeMember(f"special archive member is unsupported: {member.name!r}")
    if member.size < 0:
        raise UnsafeMember(f"invalid archive entry size: {member.name!r}")
    name = "/".join(parts)
    _inside(dest, os.path.join(dest, name))
    if member.islnk() or member.issym():
        if not parts or name == ".":
            raise UnsafeMember("link replaces the destination")
        linkname = member.linkname
        if (
            not linkname
            or "\x00" in linkname
            or "\\" in linkname
            or linkname.startswith("/")
        ):
            raise UnsafeMember(f"unsafe archive link: {linkname!r}")
        normalized = os.path.normpath(linkname)
        if member.issym():
            base = os.path.dirname(os.path.join(dest, name))
            _inside(dest, os.path.join(base, normalized))
        else:
            _inside(dest, os.path.join(dest, normalized))
        linkname = normalized
    else:
        linkname = member.linkname
    raw_mode = 0o755 if member.mode is None else member.mode
    if member.isdir():
        mode = (raw_mode & 0o755) | 0o700
    elif member.issym():
        mode = 0o777
    else:
        mode = raw_mode & 0o755
        if not mode & 0o100:
            mode &= ~0o111
        mode |= 0o600
    adjusted: Any = copy.copy(member)
    adjusted.name = name
    adjusted.mode = mode
    adjusted.linkname = linkname
    adjusted.uid = adjusted.gid = None
    adjusted.uname = adjusted.gname = None
    return adjusted


def extract(
    tar: tarfile.TarFile,
    dest: str | os.PathLike[str],
    *,
    members=None,
    check=None,
) -> None:
    """Extract safe members into the existing directory dest.

    `check(member)` may adjust a member, return None to skip it, or raise.
    """
    dest_text = os.fspath(dest)
    if os.path.islink(dest_text) or not os.path.isdir(dest_text):
        raise UnsafeMember("destination must be a real directory")
    dest_real = os.path.realpath(dest_text)
    for member in tar if members is None else members:
        checked = check_member(member, dest_real)
        if checked is None:
            continue
        if check is not None:
            changed = check(checked)
            if changed is None:
                continue
            checked = check_member(changed, dest_real)
            if checked is None:
                continue
        tar.extract(checked, dest_real, set_attrs=False)
        if checked.isreg() or checked.isdir():
            target = os.path.join(dest_real, checked.name)
            try:
                info = os.lstat(target)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode):
                os.chmod(target, checked.mode)
