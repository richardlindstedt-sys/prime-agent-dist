#!/usr/bin/env python3
"""Put files of a project source into the project, and take them out again.

An item is a skill, which gets a folder of its own, or a component, whose files become
code of the project. components.py says which files that are.

project_sources.py uses this. A plan says what would change and has a digest; without
that digest nothing changes. The record, .prime/agent/project-sources.json, says which
file came from which source, with its hash, so that a removal deletes only what is as it
came. The record comes with the repository, so its paths are checked like those of a
source. Git and local folders only.

Stdlib only. Nothing of a source runs: no hook, no filter, no script and no test.
"""

from __future__ import annotations

import fcntl
import glob
import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import unicodedata
from collections.abc import Generator, Iterable
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

import docs_search
import docs_sources

AGENT = ".prime/agent"
RECORD = f"{AGENT}/project-sources.json"
SKILL_FOLDER = f"{AGENT}/skills"
LICENSE_FOLDER = f"{AGENT}/licenses"
STAGE = f"{AGENT}/.project-sources.part"  # only there while a command writes
OLD_STAGE = f"{AGENT}/.project-sources"  # a folder, as older versions made it
MAX_FILE = 1 << 20
MAX_FILES = 200
MAX_TOTAL = 10 << 20
MAX_RECORD = 5 << 20  # of an older version; the scripts that only look read 1 MB
NEW_RECORD = 1_000_000
MAX_ROWS = 20_000_000  # bytes of the list of a folder
MAX_NEEDS = 100
SKILL_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
ITEM_RE = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9._-]{0,63})/(?:skill:([a-z0-9-]{1,64})"
    r"|component:([A-Za-z0-9][A-Za-z0-9._-]{0,63}))"
)
LICENSE_PATH_RE = re.compile(
    re.escape(LICENSE_FOLDER) + r"/[A-Za-z0-9][\w.-]*-[0-9a-f]{12}\.txt"
)
LICENSE_RE = re.compile(r"(?:licen[sc]e|copying|unlicense)(?:[.-][\w.-]+)?", re.I)
YEARS_RE = re.compile(
    r"\b(?:19|20)\d\d\b(?:\s*(?:[-\u2013,]|to)\s*(?:(?:19|20)\d\d|present)\b)*"
)
NO_LICENSE_RE = re.compile(r".+\.(?:\w*py|[cm]?[jt]sx?|go|rs|sh|rb|java|json|ya?ml)")
LICENSES = (
    ("AGPL", r"GNU AFFERO GENERAL PUBLIC"),
    ("LGPL", r"GNU LESSER GENERAL PUBLIC"),
    ("GPL", r"GNU GENERAL PUBLIC"),
    ("Apache-2.0", r"Apache License\s+Version 2\.0"),
    ("MPL-2.0", r"Mozilla Public License"),
    ("MIT", r"Permission is hereby granted, free of charge"),
    ("BSD", r"Redistribution and use in source and binary forms"),
    ("ISC", r"Permission to use, copy, modify, and/or distribute"),
    ("Unlicense", r"This is free and unencumbered software"),
    ("Creative Commons", r"Creative Commons"),
)
MADE = {"__pycache__", "node_modules"}  # what tools make, not part of a skill
# What a component can bring, by the end of its name: code, styles, texts, images, fonts.
COPIED = {
    *(".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte"),
    *(".astro", ".py", ".pyi", ".rb", ".go", ".rs", ".java", ".kt", ".swift", ".php"),
    *(".cs", ".c", ".h", ".cc", ".cpp", ".hpp", ".m", ".dart", ".scala", ".ex", ".exs"),
    *(".erl", ".clj", ".lua", ".r", ".jl", ".css", ".scss", ".sass", ".less", ".pcss"),
    *(".html", ".md", ".mdx", ".txt", ".json", ".csv", ".graphql", ".gql", ".proto"),
    *(".glsl", ".vert", ".frag", ".wgsl", ".svg", ".png", ".jpg", ".jpeg", ".gif"),
    *(".webp", ".avif", ".ico", ".woff", ".woff2", ".ttf", ".otf"),
}
# The signs of names that every system, shell and tool reads in the same way; frameworks
# use the brackets.
PART_RE = re.compile(r"[A-Za-z0-9_@(\[$+][A-Za-z0-9._@()\[\]$+-]*")
RUNS_RE = re.compile(r"\$[(\[]")  # a program or a sum, between double quotes in a shell
DEVICE_RE = re.compile(r"(?:con|prn|aux|nul|com\d|lpt\d)(?:\..*)?")
FOR_AGENTS_RE = re.compile(
    r"(?:agents?|claude|gemini|qwen)(?:\.\w+)?\.(?:md|mdx|txt)"
    r"|copilot-instructions\.md|skill\.md|mcp\.json"
)
FOR_TOOLS_RE = re.compile(
    r"package(?:-lock)?\.json|npm-shrinkwrap\.json|composer\.json|deno\.json"
    r"|(?:ts|js)config.*\.json|components\.json|(?:vercel|turbo|nx|lerna|biome|knip)\.json"
    r"|.+\.(?:config|setup|workspace|rc)\.\w+|conftest\.py|setup\.py|noxfile\.py"
    r"|(?:site|user)customize\.py|build\.rs|package\.swift|gulpfile\..+|gruntfile\..+"
    r"|requirements.*\.txt|constraints.*\.txt|cmakelists\.txt"
)
PACKAGE_FILES = (
    *("package.json", "pyproject.toml", "Cargo.toml", "go.mod", "composer.json"),
    *("Gemfile", "pubspec.yaml", "Package.swift", "mix.exs", "setup.py"),
)
TEST_FOLDERS = {
    *("test", "tests", "spec", "specs", "__tests__", "__mocks__", "__snapshots__"),
    *("e2e", "cypress", "testdata"),
}
TEST_RE = re.compile(  # with a dot in scripts: spec-sheet.tsx is no test
    r".+\.(?:test|spec|cy|e2e|bench|stories|story)(?:\.\w+)*\.\w+"
    r"|(?:tests?|spec)\.\w+|(?:test|spec)_.+|.+_(?:test|spec)\.\w+"
    r"|.+Tests?\.(?:java|kt|cs|php|swift)"
)
STARTS_RE = re.compile(  # beside the code of an app
    r"(?:middleware|proxy|instrumentation(?:-client)?|hooks(?:\.\w+)?|service-worker|sw"
    r"|main|index|app)\.\w+",
    re.I,
)
# The same servers under the name that they have for SSH through port 443.
OTHER_HOSTS = {
    "ssh.github.com": "github.com",
    "altssh.gitlab.com": "gitlab.com",
    "altssh.bitbucket.org": "bitbucket.org",
}
# A repository can name a program that gets missing objects, and replace objects.
OFFLINE = {
    "GIT_ALLOW_PROTOCOL": "",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
}
FETCH = ("fetch", "-q", "--no-tags", "--no-recurse-submodules")
NO_HOOKS = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")
KEY_RE = re.compile(r"([A-Za-z][\w-]*):(?:[ \t]+(.*))?")
CONFLICT_RE = re.compile(r"(?m)^(?:<{7}|={7}|>{7})(?: |$)")
LINE_BREAKS = "\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"  # that some programs know


class Problem(Exception):
    """What stops the command, for the reason in the text."""


def quoted(text: object, length: int = 160) -> str:
    """Return text of a source for one line: it cannot begin a line of its own."""
    line = " ".join(str(text).split())
    return repr(line if len(line) <= length else line[: length - 3] + "...")


def git(folder: Path, *args: str, **settings: str) -> str:
    done = docs_sources._run_git("-C", str(folder), *NO_HOOKS, *args, **settings)
    if done.returncode:
        while args[0] == "-c":  # a setting, before the name of the command
            args = args[2:]
        raise Problem(f"git {args[0]}: {docs_sources._git_message(done.stderr)}")
    return done.stdout


def is_plain(name: str) -> bool:
    """Whether a name can be shown and written as it is."""
    parts = name.split("/")
    return name.isprintable() and "\\" not in name and not {"", ".", ".."} & {*parts}


def link_on(root: Path, path: str) -> Path | None:
    """The first link on the way from a folder to a file: it can lead anywhere."""
    place = root
    for part in PurePosixPath(path).parts:
        place /= part
        if place.is_symlink():
            return place
    return None


def front_matter(text: str) -> tuple[dict[str, str], str]:
    """The keys of a SKILL.md with their values as written, and what is wrong.

    Prime Agent reads YAML up to the first line that begins with ---. There a key has
    more than one spelling and a text can look like a key, so that a person sees another
    description than a session gets. Only the plain form counts here.
    """
    text = text.replace("\r\n", "\n")
    start = re.match(r"---[ \t]*\n", text)
    if not start:
        return {}, "it does not begin with a front matter, a line with ---"
    inner, end, rest = text[start.end() - 1 :].partition("\n---")
    if not end or rest.partition("\n")[0].strip(" \t"):
        return {}, "its front matter does not end with a line that has only ---"
    if any(letter in inner for letter in LINE_BREAKS):
        return {}, "its front matter has an unusual line break"
    keys: dict[str, str] = {}
    last, ended = "", False
    for line in inner.split("\n")[1:]:
        found = KEY_RE.fullmatch(line)
        if found and found[1] in keys:
            return keys, f"its front matter has {found[1]!r} twice"
        if found:
            last, ended = found[1], False
            keys[last] = found[2] or ""
        elif ended and line.strip() and last in ("name", "description"):
            return keys, f"a comment stands in the middle of {last!r}"
        elif last and (not line.strip() or line[0] in " \t" or line[:2] == "- "):
            keys[last] += f"\n{line}"
        elif line.startswith("#"):  # it ends a text
            ended = True
        elif line.strip():
            return (
                keys,
                f"a line of its front matter is no plain key: {quoted(line, 80)}",
            )
    return keys, ""


# --- What a source has ----------------------------------------------------------------


@dataclass(frozen=True)
class File:
    data: bytes
    runs: bool = False  # it may be started as a program

    @property
    def sha256(self) -> str:
        return hash_of(self.data)


@dataclass
class Selection:
    """The files of one folder of a source, by their names in it."""

    commit: str
    files: dict[str, File]
    left_out: list[str] = field(default_factory=list)
    licenses: dict[str, bytes] = field(
        default_factory=dict
    )  # by the path in the source
    notes: list[str] = field(default_factory=list)


def is_text(data: bytes) -> bool:
    with suppress(UnicodeDecodeError):
        return "\0" not in data.decode("utf-8")
    return False


def hash_of(data: bytes) -> str:
    """The hash in the record. Git can write the line ends of Windows in a checkout."""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def never_copied(target: str) -> str:
    """Why no component may bring a file with this path, or nothing. Only by its name,
    without case, because a record can name it long after it was copied."""
    parts = target.split("/")
    if any(part.startswith(".") for part in parts):
        return "its name begins with a dot"
    if {part.casefold() for part in parts} & MADE:
        return "it is in a folder that tools fill"
    if any(
        not PART_RE.fullmatch(part)
        or part.endswith(".")
        or DEVICE_RE.fullmatch(part.casefold())
        or RUNS_RE.search(part)
        for part in parts
    ):
        return "its name is unusual"
    base = parts[-1].casefold()
    if FOR_AGENTS_RE.fullmatch(base):
        return "agents load it by themselves"
    if FOR_TOOLS_RE.fullmatch(base):
        return "tools load it by themselves"
    if len(parts) == 1:
        return "it would be directly in the project's root folder"
    if posixpath.splitext(base)[1] not in COPIED:
        return "it is not a kind of file that is copied"
    return ""


def _is_left_out(name: str) -> bool:
    """A source could bring a stamp of a check, or hide files from Git or a review."""
    parts = name.split("/")
    if {".", ".."} & {*parts}:  # not a name with a dot, but another place
        return False
    return any(part.startswith(".") for part in parts) or not MADE.isdisjoint(parts)


def _check_names(names: Iterable[str]) -> None:
    seen: dict[str, str] = {}
    for name in names:
        ends = any(part.endswith((".", " ")) for part in name.split("/"))
        if not is_plain(name) or "\ufffd" in name or ends:
            raise Problem(f"the file name {quoted(name)} cannot be installed safely")
        same = seen.setdefault(unicodedata.normalize("NFC", name).casefold(), name)
        if same != name:
            raise Problem(
                f"{quoted(name)} and {quoted(same)} are one file on some computers"
            )


def _check_size(name: str, size: int | None) -> None:
    if size is None or size > MAX_FILE:
        raise Problem(f"{quoted(name)} is larger than 1 MiB")


def _check_total(sizes: list[int]) -> None:
    if len(sizes) > MAX_FILES or sum(sizes) > MAX_TOTAL:
        raise Problem(
            f"these are {len(sizes)} files with {sum(sizes) / (1 << 20):.1f} MiB; the "
            f"limits are {MAX_FILES} files and {MAX_TOTAL >> 20} MiB"
        )


def _check_content(files: dict[str, File]) -> None:
    for name, file in files.items():
        if file.data.startswith(b"version https://git-lfs.github.com/spec/"):
            raise Problem(
                f"{quoted(name)} is only a pointer of Git LFS, not the file itself"
            )


def licenses_near(names: Iterable[str], folder: str) -> list[str]:
    """The license files in a folder of a source, or in the nearest one above it."""
    found: dict[str, list[str]] = {}
    for name in names:
        base = posixpath.basename(name)
        if LICENSE_RE.fullmatch(base) and not NO_LICENSE_RE.fullmatch(base.lower()):
            found.setdefault(posixpath.dirname(name) or ".", []).append(name)
    for place in (PurePosixPath(folder), *PurePosixPath(folder).parents):
        if near := found.get(place.as_posix()):
            return sorted(near)[:4]
    return []


def terms_of(data: bytes) -> str:
    """What a license says, without its years, as a short mark."""
    text = YEARS_RE.sub("", data.decode("utf-8", "replace"))
    return hash_of(" ".join(text.casefold().split()).encode())


def license_title(text: str) -> str:
    """The usual name of a license, or nothing when the text is another one."""
    line = " ".join(text.split())
    title = next((t for t, pattern in LICENSES if re.search(pattern, line, re.I)), "")
    if re.search(r"Commons Clause", line, re.I):  # it takes a right away again
        return f"{title} with the Commons Clause".strip()
    return title


def plain_environment() -> dict[str, str]:
    """The environment without what points Git to a repository, and without a way to get
    anything from elsewhere."""
    drop = docs_sources.REPOSITORY_ENV
    return {**{k: v for k, v in os.environ.items() if k not in drop}, **OFFLINE}


def _objects(folder: Path, option: str, names: list[str]) -> bytes:
    done = subprocess.run(  # noqa: S603 - fixed read-only git command, no shell
        ["git", "-C", str(folder), "cat-file", option],  # noqa: S607
        env=plain_environment(),
        input="".join(f"{name}\n" for name in names).encode(),
        capture_output=True,
        timeout=60,
        check=False,
    )
    if done.returncode:
        raise Problem("the files of the commit cannot be read")
    return done.stdout


def sizes_of(folder: Path, blobs: Iterable[str]) -> dict[str, int]:
    """The sizes of these objects, without those that are not there."""
    sizes: dict[str, int] = {}
    for row in _objects(folder, "--batch-check", [*blobs]).split(b"\n"):
        parts = row.decode().split()
        if len(parts) == 3 and parts[1] == "blob":
            sizes[parts[0]] = int(parts[2])
    return sizes


def _blobs(folder: Path, wanted: dict[str, str]) -> dict[str, bytes]:
    """Read the files with these object names, after a look at their size."""
    sizes = sizes_of(folder, wanted.values())
    for name, blob in wanted.items():  # Git leaves out what was too large to fetch
        _check_size(name, sizes.get(blob))
    _check_total([sizes[blob] for blob in wanted.values()])
    return contents_of(folder, wanted, sizes)


def contents_of(
    folder: Path, wanted: dict[str, str], sizes: dict[str, int]
) -> dict[str, bytes]:
    output, found, at = _objects(folder, "--batch", [*wanted.values()]), {}, 0
    for name, blob in wanted.items():
        start = output.index(b"\n", at) + 1
        at = start + sizes[blob] + 1
        found[name] = output[start : at - 1]
    return found


def rows_of(
    folder: Path, tree: str, limit: int
) -> tuple[list[tuple[str, str, str]], bool]:
    """The mode, the object and the name of each file in a tree, and whether these are
    all: a small repository can name more files than fit in memory."""
    drop = docs_sources.REPOSITORY_ENV
    env = {k: v for k, v in os.environ.items() if k not in drop}
    command = ["timeout", "-k", "1", str(docs_sources.GIT_STOP_SECONDS), "git"]
    command += ["-C", str(folder), *NO_HOOKS, "ls-tree", "-r", "-z", tree]
    with subprocess.Popen(  # noqa: S603 - fixed read-only git command, no shell
        command,
        env={**env, **OFFLINE},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        found = proc.stdout.read(limit) if proc.stdout else b""
        whole = len(found) < limit
        if not whole:
            proc.terminate()
            found = found[: found.rfind(b"\0")]
    if whole and proc.returncode:
        raise Problem("the list of its files cannot be read")
    rows = []
    for line in filter(None, found.decode("utf-8", "replace").split("\0")):
        about, _, name = line.partition("\t")
        mode, _, blob = about.split()
        rows.append((mode, blob, name))
    return rows, whole


def _rows(folder: Path, tree: str) -> list[tuple[str, str, str]]:
    rows, whole = rows_of(folder, tree, MAX_ROWS)
    if not whole:
        raise Problem("the folder has too many files")
    return rows


def _tree_of(folder: Path, commit: str, inner: str) -> str:
    where = f"{commit}^{{tree}}" if inner == "." else f"{commit}:{inner}"
    args = ("rev-parse", "-q", "--verify", "--end-of-options", where)
    return git(folder, *args, **OFFLINE).strip()


def _chosen(rows: list[tuple[str, str, str]]) -> tuple[dict[str, str], list[str]]:
    """What a folder would install, and what it leaves out."""
    kinds = {"120000": "a link", "160000": "a submodule"}
    wanted, left_out = {}, []
    for mode, blob, name in rows:
        if _is_left_out(name):
            left_out.append(name)
            continue
        if odd := kinds.get(mode):
            raise Problem(f"{quoted(name)} is {odd}, which cannot be installed")
        if name in wanted:
            raise Problem(f"the source has {quoted(name)} twice")
        wanted[name] = blob
    _check_names(wanted)
    if len(wanted) > MAX_FILES:
        raise Problem(f"these are {len(wanted)} files; the limit is {MAX_FILES}")
    return wanted, left_out


def from_repository(
    store: Path, location: str, commit: str, inner: str, names: list[str]
) -> Selection:
    """Read a folder of a commit whose names are in `store` already."""
    tree = _tree_of(store, commit, inner)
    rows = _rows(store, tree)
    wanted, left_out = _chosen(rows)
    inside = "" if inner == "." else f"{inner}/"
    near = licenses_near(names, inner)
    whole = _rows(store, _tree_of(store, commit, ".")) if near else []
    licenses = {n: blob for mode, blob, n in whole if n in near and mode[:3] == "100"}
    address = docs_sources.git_address(location)
    ssh = {"GIT_SSH_COMMAND": docs_sources._ssh_command()}
    quick = (*docs_sources.NO_REDIRECT, "-c", "fetch.negotiationAlgorithm=noop")
    git(store, "config", "remote.source.url", address)
    small = f"--filter=blob:limit={MAX_FILE + 1}"
    git(store, *quick, *FETCH, "--depth", "1", small, "source", tree, **ssh)
    if above := {n: b for n, b in licenses.items() if not n.startswith(inside)}:
        # Without a list of its folder, only by itself.
        with suppress(Problem):
            git(store, *quick, *FETCH, small, "source", *above.values(), **ssh)
    data = _blobs(store, wanted)
    runs = {name for mode, _, name in rows if mode == "100755"}
    files = {name: File(content, name in runs) for name, content in data.items()}
    _check_content(files)
    texts = {}
    for name, blob in licenses.items():
        with suppress(Problem):
            texts |= _blobs(store, {name: blob})
    return Selection(commit, files, left_out, texts)


def _read_file(path: Path, name: str) -> File:
    """Read a regular file, never through a link."""
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise Problem(f"{quoted(name)} cannot be read: {exc.strerror}") from exc
    with os.fdopen(handle, "rb") as stream:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode):
            raise Problem(f"{quoted(name)} is no regular file")
        _check_size(name, info.st_size)
        return File(stream.read(MAX_FILE + 1), bool(info.st_mode & 0o100))


def is_test(path: str) -> bool:
    folder, base = posixpath.split(path)
    return not TEST_FOLDERS.isdisjoint(folder.casefold().split("/")) or bool(
        TEST_RE.fullmatch(base)
    )


def refused(root: Path, target: str) -> str:
    """Why no component may have a file in this place of a project, or nothing."""
    if why := never_copied(target):
        return why
    if is_test(target):
        return "it is a test"

    def is_package(folder: str) -> bool:
        return any((root / folder / name).is_file() for name in PACKAGE_FILES)

    folder, base = posixpath.split(target)
    if is_package(folder):
        return "it would be directly in the folder of a package"
    above, name = posixpath.split(folder)
    if name == "src" and STARTS_RE.fullmatch(base) and (not above or is_package(above)):
        return "tools load it by themselves"
    return ""


def _names_in(folder: Path, top: Path | None, of_skill: bool = True) -> list[str]:
    """The files of a local folder; in a repository, without those that Git ignores. A
    folder that Git ignores as a whole was named by the user: then all of them."""
    if top:
        options = ("--cached", "--others", "--exclude-standard")
        listed = git(folder, "ls-files", "-z", *options, "--", ".", **OFFLINE)
        names = sorted({name for name in listed.split("\0") if name})
        # Not the deleted ones. One that is no UTF-8 is refused later, as elsewhere.
        names = [
            name
            for name in names
            if "\ufffd" in name or os.path.lexists(folder / name.rstrip("/"))
        ]
        if "SKILL.md" in names or (names and not of_skill):
            return names
    names = []
    for place, folders, files in os.walk(folder):
        inner = Path(place).relative_to(folder)
        links = [n for n in folders if (Path(place) / n).is_symlink()]
        hidden = [n for n in folders if n not in links and _is_left_out(n)]
        folders[:] = [n for n in folders if n not in (*links, *hidden)]
        names += [(inner / name).as_posix() for name in (*files, *links)]
        names += [f"{(inner / name).as_posix()}/" for name in hidden]
        if len(names) > 50 * MAX_FILES:
            raise Problem("the folder has too many files")
    return sorted(names)


def _is_commit(files: dict[str, File], top: Path, commit: str, inner: str) -> bool:
    """Whether these files are those of a commit, apart from line ends."""
    make = hashlib.sha256 if len(commit) == 64 else hashlib.sha1

    def blob(data: bytes) -> str:
        return make(b"blob %d\0" % len(data) + data).hexdigest()

    try:
        rows = _rows(top, _tree_of(top, commit, inner))
        wanted, _ = _chosen(rows)
    except (Problem, IndexError):
        return False
    return wanted.keys() == files.keys() and all(
        wanted[name] in (blob(f.data), blob(f.data.replace(b"\r\n", b"\n")))
        for name, f in files.items()
    )


def from_folder(base: Path, inner: str) -> Selection:
    """Read a folder of a local source from its files, which the look read too."""
    base = base.resolve()
    folder = base / inner
    if folder.resolve() != Path(os.path.normpath(folder)):
        raise Problem(f"a link stands on the way to {quoted(inner)}")
    top: Path | None = docs_sources._git_root(folder)
    if top and not (top / ".git").exists():
        top = None
    files, left_out = {}, []
    names = _names_in(folder, top)
    chosen = [name for name in names if not _is_left_out(name.rstrip("/"))]
    left_out = [name for name in names if name not in chosen]
    for name in chosen:
        if link := link_on(folder, name):  # also one that Git does not name
            inner = link.relative_to(folder).as_posix()
            raise Problem(f"{quoted(inner)} is a link, which cannot be installed")
        if (folder / name).is_dir():
            raise Problem(
                f"{quoted(name)} is another repository, which cannot be installed"
            )
    _check_names(chosen)
    if len(chosen) > MAX_FILES:
        raise Problem(f"these are {len(chosen)} files; the limit is {MAX_FILES}")
    for name in chosen:
        files[name] = _read_file(folder / name, name)
    _check_total([len(file.data) for file in files.values()])
    _check_content(files)
    listing = {name: [f.sha256, f.runs] for name, f in files.items()}
    text = json.dumps(listing, sort_keys=True).encode()
    commit, notes = f"sha256:{hashlib.sha256(text).hexdigest()}", []
    if top:
        head = docs_search.revision_of(top)
        if head and _is_commit(files, top, head, folder.relative_to(top).as_posix()):
            commit = head
        else:
            notes.append("these files are not committed like this in the source")
    # Not above the source, unless that is a part of a repository.
    licenses = licenses_above(folder, base, top or base)
    return Selection(commit, files, left_out, licenses, notes)


def licenses_above(folder: Path, base: Path, end: Path) -> dict[str, bytes]:
    """The nearest license files of a folder on this computer, by their path from `base`."""
    for place in (folder, *folder.parents):
        here = [n.name for n in place.iterdir() if n.is_file() and not n.is_symlink()]
        if near := licenses_near(here, "."):
            found = {}
            for name in near:
                with suppress(Problem):
                    path = Path(os.path.relpath(place / name, base)).as_posix()
                    found[path] = _read_file(place / name, name).data
            return found
        if place == end:
            break
    return {}


# --- The project itself is no source --------------------------------------------------


def _ssh_host(host: str) -> str:
    """The real name of a host that the user's SSH settings call otherwise."""
    if not re.fullmatch(r"\w[\w.-]*", host) or not shutil.which("ssh"):
        return host
    with suppress(OSError, subprocess.SubprocessError):
        done = subprocess.run(  # noqa: S603 - it only prints settings; the host is a word
            ["ssh", "-G", host],  # noqa: S607
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            check=False,
        )
        if found := re.search(r"(?m)^hostname (\S+)$", done.stdout):
            return found[1].lower()
    return host


def _place_of(address: str, base: Path) -> tuple[str, str] | None:
    """Host and path of a repository address, or "" and a folder on this computer."""
    address = address.strip()
    local = re.match(r"file://[^/]*(/.*)", address, re.I)
    if local or docs_sources._is_local(address, base):
        path = unquote(local[1]) if local else address
        path = docs_sources.expand_home(path, Path.home())
        real = os.path.realpath(base / path)
        return "", real.removesuffix("/.git")
    ssh = False
    if "://" in address:
        try:
            parts = urlsplit(address)
            host, path = parts.hostname or "", unquote(parts.path)
        except ValueError:
            return None
        ssh = "ssh" in parts.scheme.lower()
    elif docs_sources.SCP_RE.fullmatch(address):
        host, _, path = address.partition(":")
        host, ssh = host.rpartition("@")[2], True
    else:
        return None
    host = host.lower().rstrip(".")
    host = _ssh_host(host) if ssh else host
    host = OTHER_HOSTS.get(host, host).removeprefix("www.")
    path = re.sub(r"/+", "/", path).strip("/").casefold().removesuffix(".git")
    return (host, path.rstrip("/")) if host and path else None


def _places_of(address: str, base: Path) -> set[tuple[str, str]]:
    """Where an address leads, as it is and with the user's `insteadOf` settings."""
    found = {_place_of(address, base)}
    with suppress(Problem):
        real = git(base, "ls-remote", "--get-url", "--", address).strip()
        found.add(_place_of(real, base))
    return {place for place in found if place}


def _remotes_of(top: Path) -> set[tuple[str, str]]:
    """The places of a repository: its own folder and all of its remotes."""
    places = {("", os.path.realpath(top))}
    if (top / ".git").exists():
        with suppress(Problem):
            pattern = r"^remote\..*\.(push)?url$"
            rows = git(top, "config", "-z", "--get-regexp", pattern).split("\0")
            for row in filter(None, rows):
                places |= _places_of(row.partition("\n")[2], top)
    return places


def _store_of(top: Path) -> str:
    """The folder that all worktrees of a repository share."""
    with suppress(Problem):
        shared = git(top, "rev-parse", "--path-format=absolute", "--git-common-dir")
        return os.path.realpath(shared.strip())
    return ""


def own_reason(folder: Path | None, location: str, root: Path) -> str:
    """Why a source is this project itself, or nothing."""
    top = root.resolve()
    here, tops = _remotes_of(top), [top]
    if main := docs_sources._main_checkout(top):
        tops.append(main.resolve())
        here.add(("", str(tops[1])))
    if folder is None:
        return (
            "it is a remote of this project" if _places_of(location, top) & here else ""
        )
    real = folder.resolve()
    if real.is_relative_to(top):
        return "it is inside this project"
    source = docs_sources._git_root(real)
    if (source / ".git").exists() and _store_of(source) == _store_of(top) != "":
        return "it is a worktree of this project"
    if any(real.is_relative_to(place) for place in tops):
        return "it is inside this project"
    if any(place.is_relative_to(real) for place in tops):
        return "this project is inside it"
    return "it is a clone of this project" if _remotes_of(source) & here else ""


def has_commit(root: Path, commit: str) -> bool:
    if not (root / ".git").exists() or not re.fullmatch(r"[0-9a-f]{40,64}", commit):
        return False
    return bool(docs_search.revision_of(root, commit))


# --- The record -----------------------------------------------------------------------


@dataclass
class Record:
    """What was installed: the items, and the files with their hash and owners."""

    items: dict[str, dict[str, Any]] = field(default_factory=dict)
    files: dict[str, dict[str, Any]] = field(default_factory=dict)

    def copy(self) -> Record:
        data = json.loads(json.dumps([self.items, self.files]))
        return Record(*data)

    def data(self) -> dict[str, Any]:
        # A setup from before components says of version 2 that it does not know it.
        version = 1 + any(component_of(key) for key in self.items)
        return {"version": version, "items": self.items, "files": self.files}

    def text(self) -> str:
        return json.dumps(self.data(), indent=2, ensure_ascii=False, sort_keys=True)

    def owned(self, key: str) -> list[str]:
        return sorted(path for path, f in self.files.items() if key in f["owners"])


def skill_of(key: str) -> str:
    """The name of a skill, or nothing for another item."""
    found = ITEM_RE.fullmatch(key)
    return found[2] or "" if found else ""


def component_of(key: str) -> str:
    """The name of a component, or nothing for another item."""
    found = ITEM_RE.fullmatch(key)
    return found[3] or "" if found else ""


def words_of(key: str) -> str:
    """An item as a person calls it."""
    kind, _, name = key.partition("/")[2].partition(":")
    return f"the {kind} {name}"


def source_of(key: str) -> str:
    return key.partition("/")[0]


def _may_own(key: str, path: str) -> bool:
    """Whether an item can have brought this file. The record can say anything."""
    if not is_plain(path):
        return False
    if LICENSE_PATH_RE.fullmatch(path):
        return True
    if not skill_of(key):  # code of the project, never what steers agents or tools
        return "/" in path and not _is_left_out(path)
    inner = path.removeprefix(f"{SKILL_FOLDER}/{skill_of(key)}/")
    return inner != path and not _is_left_out(inner)


def _are_words(asked: object, folder: object) -> bool:
    """Whether these can be the words that led to an item."""
    if not isinstance(asked, dict):
        return False
    texts = [folder, *(value for name, value in asked.items() if name != "copy")]
    copy = asked.get("copy", [])
    return isinstance(copy, list) and all(isinstance(x, str) for x in (*texts, *copy))


def _damage(data: Any) -> str:
    """What is wrong with the content of a record, or nothing."""
    if not isinstance(data, dict):
        return "it is no JSON object"
    if data.get("version") not in (1, 2) or isinstance(data["version"], bool):
        return "it has an unknown version"
    items, files = data.get("items"), data.get("files")
    if not isinstance(items, dict) or not isinstance(files, dict):
        return "it has no items and files"
    for key, about in items.items():
        fits = SKILL_NAME_RE.fullmatch(skill_of(key)) or component_of(key)
        fits = fits and isinstance(about, dict)
        texts = ("location", "commit", "license")
        if not fits or not all(isinstance(about.get(name), str) for name in texts):
            return f"it has the unknown item {quoted(key, 80)}"
        needs = about.get("needs", [])
        if (
            not isinstance(needs, list)
            or len(needs) > MAX_NEEDS
            or not all(isinstance(need, str) for need in needs)
        ):
            return f"it does not say what {quoted(key, 80)} needs"
        if not _are_words(about.get("asked", {}), about.get("folder", "")):
            return f"it does not say what led to {quoted(key, 80)}"
    for path, about in files.items():
        owners = about.get("owners") if isinstance(about, dict) else None
        if not isinstance(owners, list) or not owners:
            return f"it does not say who brought {quoted(path, 120)}"
        known = all(isinstance(key, str) and key in items for key in owners)
        if not known or not all(_may_own(key, path) for key in owners):
            return f"none of its items can have brought {quoted(path, 120)}"
        if not re.fullmatch(r"[0-9a-f]{64}", str(about.get("sha256"))):
            return f"it has no hash of {quoted(path, 120)}"
    return ""


def check_way(root: Path, path: str) -> None:
    """Refuse to work through a link that stands on the path of a file."""
    if link := link_on(root, path):
        raise Problem(f"a link stands on the way: {link}")


def load(root: Path) -> Record:
    check_way(root, RECORD)
    path = root / RECORD
    if not os.path.lexists(path):
        return Record()
    text = ""
    try:
        if not path.is_file() or path.stat().st_size > MAX_RECORD:
            raise ValueError
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
        version = data.get("version") if isinstance(data, dict) else None
        if isinstance(version, int) and version > 2:
            raise Problem(
                f"a newer version of this setup wrote {RECORD}, so nothing was changed. "
                "Tell the user to update the setup here"
            )
        damage = _damage(data)
    except (OSError, ValueError, RecursionError):
        if CONFLICT_RE.search(text):
            raise Problem(
                f"{RECORD} has the conflict marks of a merge, so nothing was changed. "
                "Edit it: keep the entries of both sides, under items and under files. "
                "Differ only the owners of a file? Keep the owners of both sides. Has an "
                "item another commit, or a file another sha256? Take the entry of the side "
                "with the older commit: with it, no change of the user gets lost. Merge "
                "the other files like any code, then run `update`: it names what does not "
                "fit"
            ) from None
        damage = "it cannot be read"
    if damage:
        raise Problem(
            f"{RECORD} is damaged, so nothing was changed: {damage}. Ask the user to "
            "restore it, for example from Git"
        )
    return Record(data["items"], data["files"])


def state_of(root: Path, path: str, sha256: str) -> str:
    """Whether a file is there as it was installed: same, changed or gone."""
    file = root / path
    if not os.path.lexists(file):
        return "gone"
    with suppress(OSError):
        if any((root / up).is_symlink() for up in PurePosixPath(path).parents):
            return "changed"
        if stat.S_ISREG(file.lstat().st_mode) and file.stat().st_size <= 2 * MAX_FILE:
            return "same" if hash_of(file.read_bytes()) == sha256 else "changed"
    return "changed"


@contextmanager
def locked(root: Path) -> Generator[None, None, None]:
    """Keep other sessions away, with the same lock as the file of the entries."""
    check_way(root, AGENT)
    folder = root / AGENT
    new = [f for f in (folder, folder.parent) if not f.exists()]
    folder.mkdir(parents=True, exist_ok=True)
    handle = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        for left in (STAGE, OLD_STAGE):  # a run was killed, and no other one writes now
            check_way(root, left)
            _clear(root / left)
        yield
    finally:
        os.close(handle)
        for made in new:  # nothing was written
            with suppress(OSError):
                made.rmdir()


@contextmanager
def _stage(root: Path) -> Generator[Path, None, None]:
    """The name of a file beside the targets, under which each of them is written before
    it moves to its place. A run that is killed after the last move leaves nothing."""
    check_way(root, STAGE)
    _clear(root / STAGE)
    try:
        yield root / STAGE
    finally:
        _clear(root / STAGE)


def _clear(stage: Path) -> None:
    if stage.is_dir() and not stage.is_symlink():
        shutil.rmtree(stage)
    stage.unlink(missing_ok=True)


def _put(stage: Path, target: Path, data: bytes, runs: bool, new: bool) -> None:
    stage.unlink(missing_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    handle = os.open(stage, flags, 0o777 if runs else 0o666)  # without the umask
    with os.fdopen(handle, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(handle)  # or a power loss could leave an empty file in its place
    if new and os.path.lexists(target):
        raise Problem(f"{target} is there now; nothing was overwritten")
    stage.replace(target)


def _save(root: Path, record: Record, stage: Path) -> None:
    check_way(root, RECORD)
    if record.items:
        data = f"{record.text()}\n".encode()
        _put(stage, root / RECORD, data, runs=False, new=False)
    else:
        (root / RECORD).unlink(missing_ok=True)


# --- Install --------------------------------------------------------------------------


@dataclass
class Item:
    """Something of a source with the files that it brings, by their targets."""

    key: str
    about: dict[str, Any]
    files: dict[str, File]


@dataclass
class Plan:
    before: Record
    after: Record
    digest: str
    write: dict[str, File] = field(default_factory=dict)  # what is not there yet
    fates: dict[str, str] = field(default_factory=dict)  # of a removal, for each file

    @property
    def is_done(self) -> bool:
        return not self.write and self.before.data() == self.after.data()


def _digest(*parts: object) -> str:
    text = json.dumps(parts, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def license_path(source: str, text: bytes) -> str:
    return f"{LICENSE_FOLDER}/{source}-{hash_of(text)[:12]}.txt"


def _check_free(root: Path, key: str, record: Record) -> None:
    """A skill gets a folder of its own, never one that is there already."""
    if not skill_of(key):  # its files stand beside others
        return
    for other in record.items:
        if skill_of(other) == skill_of(key):
            raise Problem(
                f"the skill {skill_of(key)} is installed already from the source "
                f"{source_of(other)}. Ask the user which one they want. For this one, "
                f"take the other out first: `{command_for(root, 'remove', other)}`"
            )
    folder, name = root / SKILL_FOLDER, skill_of(key)
    check_way(root, f"{SKILL_FOLDER}/{name}")
    if folder.is_dir():
        for other in sorted(folder.iterdir()):
            if other.name.casefold() != name:
                continue
            files = [] if other.is_symlink() else sorted(other.rglob("*"))
            files = [quoted(file.name) for file in files if file.is_file()]
            some = f", with {', '.join(files[:5])}" if files else ""
            raise Problem(
                f"the project has {SKILL_FOLDER}/{other.name} already{some}. Nothing is "
                "overwritten: ask the user whether that folder can go"
            )


def same_about(one: dict[str, Any], other: dict[str, Any]) -> bool:
    """Whether two entries are about the same state of an item. The words that led to it
    do not count: an older version of this setup did not write them down."""
    words = ("asked", "folder")
    first, second = (
        {k: v for k, v in x.items() if k not in words} for x in (one, other)
    )
    return first == second


def command_for(root: Path, action: str, key: str) -> str:
    """A command about an installed item, for the folder in which the shell stands."""
    option, _, name = key.partition("/")[2].partition(":")
    here = docs_sources._git_root(Path.cwd())
    repo = (
        []
        if os.path.realpath(here) == os.path.realpath(root)
        else ["--repo", str(root)]
    )
    script = str(Path(__file__).resolve().with_name("project_sources.py"))
    words = [action, *repo, source_of(key), f"--{option}", name]
    return shlex.join(["python3", script, *words])


def installed_already(root: Path, key: str, about: dict[str, Any]) -> str:
    return (
        f"{words_of(key)} is installed already, from commit "
        f"{quoted(about['commit'][:19])[1:-1]}. This says what is new, and keeps what was "
        f"changed here: `{command_for(root, 'update', key)}`"
    )


def _check_installed(root: Path, before: Record, item: Item) -> None:
    """Whether the same item is there, complete or because a run was killed."""
    old, what = before.items[item.key], words_of(item.key)
    files = {path: before.files[path]["sha256"] for path in before.owned(item.key)}
    new = {path: file.sha256 for path, file in item.files.items()}
    same = files == new
    if not same_about(old, item.about) or not same:
        place = ("location", "commit")
        if not same and [old[k] for k in place] == [item.about[k] for k in place]:
            code = [path for path in files if not is_license(path)]
            if component_of(item.key) and files.keys() != new.keys() and code:
                raise Problem(
                    f"{what} is in this project already, from this commit, with "
                    f"{quoted(code[0])}. It gets no more files: files of the source "
                    "that are missing go with --copy alone, without --component"
                )
            raise Problem(
                f"{what} is in the record from this commit, but the source has other "
                "content there: somebody changed the record or the files. Compare "
                f"them with the source before you use {what}"
            )
        raise Problem(installed_already(root, item.key, old))
    states = {path: state_of(root, path, sha256) for path, sha256 in files.items()}
    if component_of(item.key) and "gone" in states.values():
        return  # a run that was killed goes on, whatever somebody adapted since
    for path, state in states.items():
        others = {*before.files[path]["owners"]} - {item.key}
        if state == "changed" and not (others and component_of(item.key)):
            raise Problem(
                f"{what} is installed already and {quoted(path)} was changed here; it "
                "stays as it is"
            )


def plan_install(root: Path, items: list[Item], answers: list[Any]) -> Plan:
    """What installing these items would change. It changes nothing. The digest covers the
    answers, which are any JSON data."""
    before = load(root)
    after = before.copy()
    files = {path: f for item in items for path, f in item.files.items()}
    _check_total([len(file.data) for file in files.values()])
    write = {}
    for item in items:
        if item.key in before.items:
            _check_installed(root, before, item)
        else:
            _check_free(root, item.key, before)
            after.items[item.key] = item.about
        for path, file in item.files.items():
            check_way(root, path)
            entry = after.files.get(path)
            if entry and entry["sha256"] != file.sha256:
                raise Problem(f"another item brought {path} with other content")
            there = state_of(root, path, file.sha256)
            # A component can share a file that somebody changed here since.
            shared = entry is not None and not skill_of(item.key)
            if there == "changed" and not shared:
                raise Problem(f"{path} exists already and is not overwritten")
            own = not path.startswith(f"{AGENT}/") and path not in before.files
            if there == "same" and own:  # a removal would delete the project's file
                raise Problem(f"{path} exists already and stays the project's own")
            if there == "gone":
                write[path] = file
            fresh: dict[str, Any] = {"sha256": file.sha256, "owners": []}
            if there == "same" and path.startswith(f"{LICENSE_FOLDER}/"):
                fresh["stays"] = True  # for files that stayed when their component went
            entry = entry or fresh
            owners = sorted({*entry["owners"], item.key})
            after.files[path] = {**entry, "owners": owners}
    if damage := _damage(after.data()):  # nobody could take it out again
        raise Problem(f"this cannot be recorded: {damage}")
    size = len(after.text().encode())
    if size > max(NEW_RECORD, len(before.text().encode())):
        raise Problem(
            f"{RECORD} would get larger than 1 MB, which other scripts of this setup "
            "do not read. Take something out first"
        )
    content = {
        p: [hashlib.sha256(f.data).hexdigest(), f.runs] for p, f in files.items()
    }
    return Plan(before, after, _digest(answers, content, after.data()), write)


def install(root: Path, plan: Plan) -> None:
    """Do what the plan says, with the lock held. The record comes first, so that the
    same command can finish a run that was killed."""
    with _stage(root) as stage:
        if plan.before.data() != plan.after.data():
            _save(root, plan.after, stage)
        for path, file in sorted(plan.write.items()):
            check_way(root, path)
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            _put(stage, root / path, file.data, file.runs, new=True)


# --- Remove ---------------------------------------------------------------------------


GOES = ("delete", "already gone")
CHANGED = "kept, changed here"
OWN = "kept, the project's own now"
NOT_COPIED = "kept, no component brings such a file"
LICENSE_STAYS = "kept, the license of the files that stay"
LICENSE_STAYED = (  # nothing says which files these were
    "kept, the license of the files that stayed earlier; delete it when none is left"
)


def is_license(path: str) -> bool:
    base = posixpath.basename(path)
    named = LICENSE_RE.fullmatch(base) and not NO_LICENSE_RE.fullmatch(base.lower())
    return bool(named) or path.startswith(f"{LICENSE_FOLDER}/")


def plan_removal(root: Path, keys: list[str], keep: bool = False) -> Plan:
    """What taking these items out would change. It changes nothing. With `keep`, the
    files of components stay and only the record forgets them."""
    before = load(root)
    after, fates = before.copy(), {}
    for path in sorted({path for key in keys for path in before.owned(key)}):
        check_way(root, posixpath.dirname(path))
        left = [key for key in before.files[path]["owners"] if key not in keys]
        if left:
            fates[path] = f"kept, also used by {', '.join(left)}"
            after.files[path]["owners"] = left
            continue
        del after.files[path]
        state = state_of(root, path, before.files[path]["sha256"])
        words = {"same": "delete", "gone": "already gone"}
        fates[path] = words.get(state, CHANGED)
        if before.files[path].get("stays") is True and state == "same":
            fates[path] = LICENSE_STAYED
        if fates[path] == "delete" and not path.startswith(f"{AGENT}/"):
            if refused(root, path):  # the record can name any file of the project
                fates[path] = NOT_COPIED
            elif keep:
                fates[path] = OWN
    for key in keys:
        del after.items[key]
        mine = before.owned(key)
        left = [p for p in mine if fates[p] in (CHANGED, OWN, NOT_COPIED)]
        if not all(map(is_license, left)):
            for path in filter(is_license, mine):
                if fates[path] not in (CHANGED, OWN, "already gone"):
                    fates[path] = LICENSE_STAYS
                    if path in after.files:  # for the removal of its other owners
                        after.files[path]["stays"] = True
    # A killed run deleted some files already, and the same command goes on.
    same = {p: "goes" if f in GOES else f for p, f in fates.items()}
    digest = _digest(sorted(keys), same, before.data(), after.data())
    return Plan(before, after, digest, fates=fates)


def others_in(root: Path, plan: Plan, keys: list[str]) -> list[str]:
    """Files in the folders of these skills that did not come from the source."""
    found = []
    for key in filter(skill_of, keys):
        folder = root / SKILL_FOLDER / skill_of(key)
        if link_on(root, folder.relative_to(root).as_posix()):
            continue  # what is behind it is no part of the project
        for place, _, names in os.walk(folder):
            for name in names:
                path = (Path(place) / name).relative_to(root).as_posix()
                if path not in plan.fates and not _made_from(root, path, plan):
                    found.append(path)
    return sorted(found)


def _made_from(root: Path, path: str, plan: Plan) -> bool:
    """Whether Python made this file from one that goes."""
    file = PurePosixPath(path)
    if file.suffix != ".pyc" or file.parent.name != "__pycache__":
        return False
    source = (file.parent.parent / f"{file.name.partition('.')[0]}.py").as_posix()
    return plan.fates.get(source) in GOES


def take_out(root: Path, plan: Plan) -> dict[str, str]:
    """Do what the plan of a removal says, with the lock held. Returns what stays all
    the same: files that changed in the last moment, and the license of these."""
    before = plan.before.files
    kept: dict[str, str] = {}
    need: set[str] = set()  # the items whose license stays
    for path in sorted(plan.fates, key=is_license):  # the licenses last
        if plan.fates[path] != "delete":
            continue
        owners = {*before[path]["owners"]}
        if is_license(path) and need & owners:
            kept[path] = LICENSE_STAYS
            continue
        check_way(root, path)
        if state_of(root, path, before[path]["sha256"]) == "changed":
            kept[path] = CHANGED
            need |= owners if not is_license(path) else set()
            continue
        # First what Python made from it: after a stop, nothing would lead there.
        made = (root / path).parent / "__pycache__"
        if path.endswith(".py") and not made.is_symlink():
            stem = glob.escape(PurePosixPath(path).stem)
            for file in made.glob(f"{stem}.*.pyc"):
                if file.is_file() and not file.is_symlink():
                    file.unlink()
            with suppress(OSError):
                made.rmdir()
        (root / path).unlink(missing_ok=True)
    folders = {up for path in plan.fates for up in PurePosixPath(path).parents}
    for folder in sorted(folders, key=lambda up: -len(up.parts)):
        # .prime and .prime/agent go after the record.
        if folder.as_posix() not in (".", AGENT, posixpath.dirname(AGENT)):
            with suppress(OSError):
                (root / folder).rmdir()
    with _stage(root) as stage:
        _save(root, plan.after, stage)
    for folder in (AGENT, posixpath.dirname(AGENT)):
        with suppress(OSError):
            (root / folder).rmdir()
    return kept
