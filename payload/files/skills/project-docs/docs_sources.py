#!/usr/bin/env python3
"""Resolve project documentation sources for the project-docs skill.

Stdlib only. Supports the legacy single-source config file and the
multi-source config file, with repo-local config overriding the global one.
It reads configuration files, turns copied GitHub and GitLab links into Git
sources and checks whether local sources exist. It does not read the documentation
itself. Only `--check` uses the network: it contacts each source once.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import posixpath
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from itertools import islice, pairwise
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urljoin, urlsplit, urlunsplit

CONFIG = Path(".prime/agent/docs-source.json")
SEARCH = Path(__file__).resolve().with_name("docs_search.py")
ALLOWED_TYPES = ("git", "url", "path")
LEGACY_TYPES = ("git", "url", "path", "unset")
SOURCE_KEYS = ("type", "location", "ref", "paths", "name", "description", "auth_env")
TOKEN_RE = re.compile(r"gh[oprsu]_|github_pat_|glpat-|hf_|x-token-auth$", re.I)
ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# name:password@ at the start, also in an address that is otherwise malformed.
PASSWORD_RE = re.compile(
    r"[a-z+]+:/+[^/@\s:\[]+:(?!\d*(?:/|$))[^@\s]*@|[^/@\s:]+:[^/@\s]+@", re.I
)
# "key" and "auth" are also ordinary names, so there only a long value with a digit counts.
SECRET_RE = re.compile(
    r"(?:gh[oprsu]_|hf_)[A-Za-z0-9]{20,}|github_pat_\w{20,}|glpat-[\w-]{20,}"
    r"|[?#&;](?i:key|auth)=(?=[^&;#]*\d)[\w.~+/=-]{20,}"
)
# A page token only names the next page of a list.
SECRET_NAME_RE = re.compile(
    r"(?!.*(?:page|next|continuation)[_-]?token)"
    r".*(?:token|secret|password|passwd|pwd|signature|credential|jwt|api[_-]?key|authorization|cookie)|sig",
    re.I,
)
# A page of a repository: its address, "/-" on GitLab, and the branch with a path.
LINK_RE = re.compile(
    r"(https?://([^/\s]+)/[^/\s?#]+/[^\s?#]+?)(/-)?/(tree|blob)/([^\s?#/][^\s?#]*)"
    r"(?:[?#]\S*)?"
)
# The excluded first parts are pages of GitHub itself, not owners of repositories.
GITHUB_RE = re.compile(
    r"(https?://(?:www\.)?github\.com/"
    r"(?!(?:about|apps|collections|enterprise|features|login|marketplace|orgs|readme"
    r"|resources|security|settings|solutions|sponsors|topics|trending|users)/)"
    r"[\w.-]+/[\w.-]+)/?(?:[?#]\S*)?",
    re.I,
)
LINK_HOSTS = ("github.com", "www.github.com", "gitlab.com")
SCP_RE = re.compile(r"(?!(?:https?|ssh|file):)(?:[\w.-]+@)?\w[\w.-]*:(?!:|//)\S.*")
SHORT_RE = re.compile(r"[\w.-]+/[\w.-]+")
COMMIT_RE = re.compile(r"[0-9a-f]{7,64}", re.I)
PDF_RE = re.compile(r"\.pdf(?=$|[?#])", re.I)
MAX_LISTED = 5000
MAX_DESCRIPTION = 300
UNLISTED = (".git", "node_modules", ".venv")
GIT_SECONDS = 30
# Git's own limit, for when this program was stopped and cannot stop Git.
GIT_STOP_SECONDS = 35
URL_SECONDS = 20
LIST_SECONDS = 5
# With these answers, many sites refuse a script but not a browser.
REFUSED = (401, 403, 405, 406, 429)
# These would point Git at the repository of the calling hook or command.
REPOSITORY_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_CONFIG",
)


# Git fails instead of waiting for a password. This has no double quotes or backslashes,
# see _quote.
GIT_NEVER_ASKS = (
    "umask 077; GIT_SSH_COMMAND=${GIT_SSH_COMMAND:-"
    "$(git -C / config core.sshCommand || echo ssh)}' -oBatchMode=yes'; "
    "export GIT_SSH_COMMAND GIT_TERMINAL_PROMPT=0 GIT_ASKPASS= GCM_INTERACTIVE=0 "
    "SSH_ASKPASS_REQUIRE=never"
)


class CheckError(Exception):
    """A source answered, but not with what the configuration names."""


def _is_non_empty_string(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _has_credentials(location: str) -> bool:
    location = location.strip()
    if PASSWORD_RE.match(location) or SECRET_RE.search(unquote(location)):
        return True
    for part in re.split(r"[?#;]", location)[1:]:
        if any(SECRET_NAME_RE.fullmatch(name) for name, _ in parse_qsl(part)):
            return True
    try:
        parts = urlsplit(location)
        # A short name is normal, as in ssh://git@host, and also a long one that begins
        # the path, as in https://team@dev.azure.com/team/project.
        name = parts.username or ""
        long = len(name) >= 20 and not parts.path.startswith(f"/{name}/")
        return bool(parts.password or long or TOKEN_RE.match(name))
    except ValueError:
        return False


def _split_link(source: dict[str, Any]) -> None:
    """Turn a copied GitHub or GitLab link into repository, ref and paths."""
    location = source["location"].strip()
    page = LINK_RE.fullmatch(location)
    if page is None:
        repository = GITHUB_RE.fullmatch(location)
        if repository:
            source.update(type="git", location=repository[1])
        return
    address, host, dash, view, tail = page.groups()
    if not dash and host.lower() not in LINK_HOSTS and source["type"] == "url":
        return  # an ordinary website can have such an address
    first, _, path = (unquote(part) for part in tail.strip("/").partition("/"))
    ref = source.get("ref") or first
    if f"{first}/{path}/".startswith(f"{ref}/"):
        path = f"{first}/{path}"[len(ref) :].strip("/")
    source.update(type="git", location=address, ref=ref)
    paths = source.get("paths", [])
    if path and view == "tree":
        source["paths"] = [f"{path}/{p.strip('/')}" for p in paths] or [path]
    elif path:
        source["paths"] = [path, *paths]


def _validate_source(
    raw: Any, *, label: str, allow_unset: bool
) -> tuple[dict[str, Any], bool]:
    if not isinstance(raw, dict):
        raise ValueError(f"{label}: source config must be a JSON object")
    unknown = sorted(set(raw) - set(SOURCE_KEYS))
    if any(map(SECRET_NAME_RE.fullmatch, unknown)):
        raise ValueError(f"{label}: unknown key(s): {', '.join(unknown)}")
    if "type" not in raw:
        raise ValueError(f"{label}: missing required key 'type'")
    source_type = raw["type"]
    if not isinstance(source_type, str):
        raise ValueError(f"{label}: 'type' must be a string")
    allowed = LEGACY_TYPES if allow_unset else ALLOWED_TYPES
    if source_type not in allowed:
        if allow_unset:
            raise ValueError(
                f"{label}: invalid type {source_type!r}; "
                "expected one of git, url, path, unset"
            )
        raise ValueError(
            f"{label}: invalid type {source_type!r}; expected one of git, url, path"
        )
    if "location" not in raw:
        raise ValueError(f"{label}: missing required key 'location'")
    location = raw["location"]
    if not isinstance(location, str):
        raise ValueError(f"{label}: 'location' must be a string")
    if source_type == "unset":
        if location.strip() != "":
            raise ValueError(f"{label}: type 'unset' requires an empty location")
    else:
        if location.strip() == "":
            raise ValueError(
                f"{label}: type {source_type!r} requires a non-empty location"
            )

        if _has_credentials(location):
            raise ValueError(
                f"{label}: 'location' must not contain credentials or a token; "
                "use 'auth_env'"
            )

    normalized: dict[str, Any] = {"type": source_type, "location": location}
    if unknown:  # of a newer setup on another computer, or misspelled
        normalized["ignored"] = [" ".join(key.split())[:40] for key in unknown]

    if "ref" in raw:
        ref = raw["ref"]
        if not _is_non_empty_string(ref):
            raise ValueError(f"{label}: 'ref' must be a non-empty string")
        if source_type != "git":
            raise ValueError(f"{label}: 'ref' is only allowed for type 'git'")
        normalized["ref"] = ref

    if "paths" in raw:
        paths = raw["paths"]
        if not isinstance(paths, list) or len(paths) == 0:
            raise ValueError(
                f"{label}: 'paths' must be a non-empty array of non-empty strings"
            )
        for i, path_value in enumerate(paths):
            if not _is_non_empty_string(path_value):
                raise ValueError(f"{label}: 'paths[{i}]' must be a non-empty string")
        normalized["paths"] = list(paths)

    if "name" in raw:
        name = raw["name"]
        if not isinstance(name, str):
            raise ValueError(f"{label}: 'name' must be a string")
        normalized["name"] = name

    if "description" in raw:
        description = raw["description"]
        if not isinstance(description, str):
            raise ValueError(f"{label}: 'description' must be a string")
        normalized["description"] = " ".join(description.split())[:MAX_DESCRIPTION]

    if "auth_env" in raw:
        auth_env = raw["auth_env"]
        if not isinstance(auth_env, str) or ENV_VAR_RE.fullmatch(auth_env) is None:
            raise ValueError(
                f"{label}: 'auth_env' must be a valid environment variable name"
            )
        normalized["auth_env"] = auth_env

    if source_type in ("git", "url"):
        _split_link(normalized)
    for key in ("location", "ref"):
        # Git would read it as an option.
        if normalized.get(key, "").strip().startswith("-"):
            raise ValueError(f"{label}: '{key}' must not start with '-'")
    return normalized, source_type == "unset"


def parse_config(data: Any) -> tuple[list[dict[str, Any]], bool]:
    """Parse decoded docs-source JSON data.

    Returns (sources, is_unset). Raises ValueError on invalid config.
    """
    if not isinstance(data, dict):
        raise ValueError("config must be a JSON object")
    if "sources" in data:
        extra = sorted(set(data) - {"sources"})
        if extra:
            raise ValueError(
                "config mixing 'sources' with other top-level key(s): "
                + ", ".join(extra)
            )
        sources = data["sources"]
        if not isinstance(sources, list):
            raise ValueError("'sources' must be an array")
        if len(sources) == 0:  # the last one was removed
            return [], True
        normalized_sources: list[dict[str, Any]] = []
        for index, item in enumerate(sources):
            source, _ = _validate_source(
                item, label=f"sources[{index}]", allow_unset=False
            )
            normalized_sources.append(source)
        return normalized_sources, False
    source, is_unset = _validate_source(data, label="config", allow_unset=True)
    if is_unset:
        return [], True
    return [source], False


def _load_config(path: Path) -> tuple[str, Any, str | None]:
    """Return (state, payload, error) for a config path.

    state is 'missing', 'ok', or 'error'.
    """
    try:
        path.stat()
    except FileNotFoundError:
        return "missing", None, None
    except OSError as exc:
        return "error", None, f"cannot access {path}: {exc}"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return "error", None, f"cannot read {path}: {exc}"
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return "error", None, f"invalid JSON in {path}: {exc}"
    try:
        sources, is_unset = parse_config(data)
    except ValueError as exc:
        return "error", None, f"invalid config in {path}: {exc}"
    return "ok", (sources, is_unset), None


def _git_root(start: Path) -> Path:
    """Return the nearest folder at or above start that holds .git, else start."""
    for folder in (start, *start.parents):
        if (folder / ".git").exists():
            return folder
    return start


def _main_checkout(root: Path) -> Path | None:
    """Return the main checkout of a linked worktree, or None.

    A configuration that was never committed exists only there.
    """
    marker = root / ".git"
    try:
        if not marker.is_file():
            return None
        text = marker.read_text(encoding="utf-8").strip()
        git_dir = root / text.removeprefix("gitdir:").strip()
        common = (git_dir / "commondir").read_text(encoding="utf-8").strip()
        common_dir = (git_dir / common).resolve()
    except (OSError, UnicodeError):
        return None
    return common_dir.parent if common_dir.name == ".git" else None


def _config_folders(start: Path, root: Path) -> list[Path]:
    """Folders to search: start up to the Git root, then the main checkout."""
    folders = [start]
    while folders[-1] != root:
        folders.append(folders[-1].parent)
    main = _main_checkout(root)
    return [*folders, main] if main is not None else folders


def _host(location: str) -> str:
    """Return the host of a well-formed address, else an empty string."""
    try:
        parts = urlsplit(location)
        _ = parts.port  # raises for a port that is not a number
    except ValueError:
        return ""
    host = parts.hostname or ""
    return "" if host.startswith("-") or re.search(r"\s", host) else host


def _address_problem(source: dict[str, Any]) -> str | None:
    location = source["location"].strip()
    scheme = location.partition("://")[0].lower() if "://" in location else ""
    # Git accepts a space in the path of its other addresses.
    web = scheme in ("https", "http") and not re.search(r"\s", location)
    if source["type"] == "url":
        if web and _host(location):
            return None
        return "not a valid web address, such as https://docs.example.com/page"
    if (web or scheme == "ssh") and _host(location):
        return None
    if re.fullmatch(r"file://.+", location, re.I) or SCP_RE.fullmatch(location):
        return None
    problem = (
        "not a repository address (https://, ssh://, file:// or user@host:path) "
        "or an existing folder"
    )
    if SHORT_RE.fullmatch(location):
        problem += f"; for GitHub use https://github.com/{location}"
    return problem


def _is_local(location: str, base: Path) -> bool:
    """Say whether the location of a Git source is a folder on this computer."""
    return (
        location in (".", "..", "~")
        or location.startswith(("./", "../", "/", "~/"))
        or (":" not in location and os.path.isdir(base / location))
    )


def _matches(base: Path, focus: str) -> Iterator[Path]:
    """Yield what a focus path names: one file or folder, or all that fit a pattern."""
    if os.path.exists(base / focus):
        yield base / focus
    elif re.search(r"[*?\[]", focus):
        try:
            yield from base.glob(focus)
        except (OSError, ValueError, NotImplementedError):
            return  # not a usable pattern, so it matches nothing


def _local_problem(source: dict[str, Any]) -> str | None:
    base = Path(source["path"])
    if not os.path.exists(base):
        return "folder or file not found"
    if source["type"] == "git":
        checkout = os.path.exists(base / ".git")
        if not checkout and not os.path.isfile(base / "HEAD"):
            return "not a Git repository; use type 'path' for an ordinary folder"
        if not checkout or "ref" in source:
            return None  # the files of that revision are not in the folder
    missing = [p for p in source.get("paths", []) if not any(_matches(base, p))]
    return f"not found in it: {', '.join(missing)}" if missing else None


def _problem(source: dict[str, Any]) -> str | None:
    """Return a reason why the source cannot be read as configured, if known."""
    problem = _local_problem(source) if "path" in source else _address_problem(source)
    if problem:
        return problem
    auth_env = source.get("auth_env")
    if auth_env and not os.environ.get(auth_env):
        return f"environment variable {auth_env} is not set"
    return None


def _listed_names(source: dict[str, Any]) -> Iterator[str]:
    """Yield the names of the files and folders in a local source."""
    for focus in source.get("paths", ["."]):
        for match in _matches(Path(source["path"]), focus):
            yield match.name
            for _, folders, files in os.walk(match):
                folders[:] = [name for name in folders if name not in UNLISTED]
                yield from (*folders, *files)


def _has_pdf(source: dict[str, Any]) -> bool:
    names = [source["location"].strip(), *source.get("paths", [])]
    if "path" in source:
        names += islice(_listed_names(source), MAX_LISTED)
    return any(PDF_RE.search(name) for name in names)


def _pdf_hint() -> str:
    hint = "contains PDF files; grep does not see them, "
    if shutil.which("pdftotext"):
        return hint + "docs_search.py and pdftotext do (project-docs skill, section 3)"
    return hint + (
        "and pdftotext is not installed (package poppler-utils with apt, "
        "poppler with pacman)"
    )


def _describe(
    sources: list[dict[str, Any]], base: Path, home: Path, first: int = 1
) -> list[dict[str, Any]]:
    """Add a label, the absolute path of a local source, a known problem and a hint.

    The label is safe to commit: without a name, it does not show the location.
    """
    described = []
    for number, source in enumerate(sources, first):
        item = dict(source)
        name = " ".join(source.get("name", "").split())
        item["label"] = name or f"{source['type']} source {number}"
        location = source["location"].strip()
        local = source["type"] == "git" and _is_local(location, base)
        if local or source["type"] == "path":
            if location == "~" or location.startswith("~/"):
                location = str(home) + location[1:]
            item["path"] = os.path.normpath(base / location)
        problem = _problem(item)
        if problem:
            item["problem"] = problem
        hints = [_pdf_hint()] if _has_pdf(item) else []
        if ignored := item.pop("ignored", None):
            hints.append(
                f"this version does not know and ignores: {', '.join(ignored)}"
            )
        if hints:
            item["hint"] = "; ".join(hints)
        described.append(item)
    return described


def _result(
    scope: str,
    config: Path | None,
    sources: list[dict[str, Any]],
    error: str | None = None,
) -> dict[str, Any]:
    return {
        "ok": error is None,
        "scope": scope,
        "config_path": None if config is None else str(config),
        "sources": sources,
        "errors": [] if error is None else [error],
    }


def _identity(source: dict[str, Any]) -> tuple[Any, ...]:
    where = source.get("path", source["location"])
    return source["type"], where, source.get("ref"), tuple(source.get("paths", ()))


def _quote(*words: str) -> str:
    """Quote words for a shell without the double quotes that shlex uses.

    JSON would escape those. Somebody who copies the command from the JSON text could
    then run what a repository's file has behind an apostrophe. `$q` is an apostrophe.
    """
    return " ".join(
        "'" + word.replace("'", "'$q'") + "'" if "'" in word else shlex.quote(word)
        for word in words
    )


def copy_folder(home: Path, *identity: str) -> str:
    """Return the folder that keeps what is known by these words, for all projects."""
    text = "\n".join([*identity, ""]).encode()
    name = hashlib.sha1(b"blob %d\0" % len(text) + text, usedforsecurity=False)
    cache = Path(os.environ.get("XDG_CACHE_HOME", ""))
    cache = cache if cache.is_absolute() else home / ".cache"
    return str(cache / "prime-agent-docs" / name.hexdigest())


def project_of(start: Path) -> Path:
    """Return the folder that a copy notes as the project that uses it."""
    root = _git_root(start)
    return _main_checkout(root) or root


def add_fetch_command(source: dict[str, Any], start: Path, home: Path) -> None:
    """Add the folder that keeps a copy of a remote source, and the command for it.

    The command for Git gets only the folders in `paths`. Both commands note the
    project, so that the cleaner of prime-agent-setup can remove copies that no
    project uses any more. The one for Git notes when it succeeded, for docs_search.py:
    the time of .git/FETCH_HEAD is new after a failed fetch too.
    """
    if source["type"] == "url":
        location = source["location"].strip()
        source["copy"] = copy_folder(home, "url", location, *source.get("paths", []))
        command = _quote("python3", str(SEARCH), "--repo", str(start), "--copy")
        if "$q" in command:
            command = f"q=$(python3 -c 'print(chr(39))') && {command}"
        source["fetch_command"] = f"{command} {Path(source['copy']).name}"
    if source["type"] != "git" or "path" in source:
        return
    location, ref = source["location"].strip(), source.get("ref", "HEAD")
    paths = [posixpath.normpath(p.strip("/") or ".") for p in source.get("paths", [])]
    if "." in paths:
        paths = []
    # Each choice of folders has its own copy, or they would replace each other.
    source["copy"] = copy_folder(home, location, ref, *paths)
    key = f"project.{project_of(start)}.read"
    patterns = [f"/{path}" for path in paths] or ["/*"]
    patterns = "; ".join(_quote("echo", pattern) for pattern in patterns)
    steps = [
        _quote("mkdir", "-p", source["copy"]),
        _quote("cd", source["copy"]),
        "git init -q",
        "mkdir -p .git/info",
        _quote("git", "config", "remote.origin.url", location),
        _quote("git", "config", key) + " $(date +%s)",
        "git config core.sparseCheckout true",
        "git config core.sparseCheckoutCone false",
        f"({patterns}) > .git/info/sparse-checkout",
        _quote(
            *("git", "fetch", "-q", "--depth", "1"),
            *["--filter=blob:none"] * bool(paths),
            *("origin", ref),
        ),
        "git checkout -qf FETCH_HEAD",
        "git config copy.fetched $(date +%s)",
        "git rev-parse HEAD",
    ]
    for path in paths:
        listed = _quote("git", "ls-files", "--error-unmatch", "--", path)
        missing = _quote(f"MISSING in the repository: {path}")
        steps.append(f"({listed} >/dev/null 2>&1 || echo {missing})")
    command = " && ".join(steps)
    if "$q" in command:
        command = f"q=$(python3 -c 'print(chr(39))') && {command}"
    source["fetch_command"] = f"({GIT_NEVER_ASKS}; {command})"


def resolve_sources(
    repo_root: str | Path, home: str | Path | None = None
) -> dict[str, Any]:
    """Resolve the documentation sources for a folder of a repository.

    The nearest configuration from that folder up to the Git root wins, then the
    main checkout of a linked worktree. The global one is added to it. `unset` and
    an empty list count as missing. An invalid file stops the search with an error,
    but the valid sources of the project stay next to that of the global file.
    """
    start = Path(repo_root).resolve()
    home_path = Path.home() if home is None else Path(home)
    root = _git_root(start)
    global_config = home_path / CONFIG
    for folder in _config_folders(start, root):
        config = folder / CONFIG
        if config == global_config.resolve() or config == global_config:
            continue
        state, payload, error = _load_config(config)
        if state == "error":
            return _result("repo", config, [], error)
        if state == "ok" and not payload[1]:
            sources = _describe(payload[0], folder, home_path)
            known = [_identity(source) for source in sources]
            state, shared, error = _load_config(global_config)
            if state == "ok":
                sources += [
                    {**source, "scope": "global"}
                    for source in _describe(
                        shared[0], root, home_path, len(sources) + 1
                    )
                    if _identity(source) not in known
                ]
            return _result("repo", config, sources, error)

    state, payload, error = _load_config(global_config)
    if state == "error":
        return _result("global", global_config, [], error)
    if state == "ok" and not payload[1]:
        return _result("global", global_config, _describe(payload[0], root, home_path))
    return _result("none", None, [])


def _run_git(*args: str, **settings: str) -> subprocess.CompletedProcess[str]:
    """Run Git outside every repository and without a way to ask the user."""
    if not shutil.which("git"):
        raise CheckError("cannot be checked: git is not installed")
    env = {k: v for k, v in os.environ.items() if k not in REPOSITORY_ENV}
    env.update(
        settings,
        GIT_TERMINAL_PROMPT="0",
        GIT_ASKPASS="",
        SSH_ASKPASS_REQUIRE="never",
        GIT_ALLOW_PROTOCOL="https:http:ssh:file",
        LC_ALL="C",
    )
    # With `-s KILL`, the timeout of uutils stops only Git and not its helpers.
    command = ["timeout", "-k", "1", str(GIT_STOP_SECONDS)]
    command += ["git", "-c", "credential.interactive=false", *args]
    with subprocess.Popen(  # noqa: S603 - fixed read-only git command, no shell
        command,
        cwd="/",
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        # Without a terminal nothing can prompt, and helpers can be stopped as a group.
        start_new_session=True,
    ) as proc:
        try:
            output, errors = proc.communicate(timeout=GIT_SECONDS)
        except BaseException:  # above all the time limit
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            raise
    return subprocess.CompletedProcess(command, proc.returncode, output, errors)


def _ssh_command() -> str:
    """Return the SSH command that the user configured, in batch mode."""
    command = (
        os.environ.get("GIT_SSH_COMMAND")
        or _run_git("config", "--get", "core.sshCommand").stdout.strip()
        or shlex.quote(os.environ.get("GIT_SSH") or "ssh")
    )
    # PuTTY's plink does not know the option.
    return command if "plink" in command.lower() else f"{command} -oBatchMode=yes"


def _git_message(errors: str) -> str:
    """Return the line that names the failure, without a user name from an address."""
    lines = [
        re.sub(r"^(?:(?:fatal|error|remote): *)+", "", line.strip(), flags=re.I)
        for line in errors.splitlines()
    ]
    lines = [
        line
        for line in lines
        if re.search(r"[^\W\d_]", line)
        and not line.lower().startswith(("warning", "hint"))
    ]
    message = lines[0] if lines else "no message"
    for before, line in pairwise(lines):
        if line.startswith("Could not read from remote repository"):
            message = before  # SSH names the reason last, after the server's banner
    return re.sub(r"//[^/@\s]+@", "//", message)[:160]


def _commit(refs: dict[str, str], ref: str) -> str | None:
    """Return the commit of a tag, branch, HEAD or full name, in Git's own order."""
    for prefix in ("", "refs/tags/", "refs/heads/", "refs/remotes/"):
        for suffix in ("^{}", ""):  # ^{} is what an annotated tag points to
            if prefix + ref + suffix in refs:
                return refs[prefix + ref + suffix]
    return None


def _move_to_ref(source: dict[str, Any], refs: dict[str, str]) -> None:
    """Turn ref "feature" with paths "docs/..." into ref "feature/docs", if it exists.

    A copied link does not show where the name of the branch ends. The first path
    comes from the link; a path configured beside a link to a file stays as it is.
    """
    paths = source.get("paths", [])
    parts = paths[0].split("/") if paths else []
    for size in range(1, len(parts) + 1):
        moved = "/".join(parts[:size])
        ref = f"{source['ref']}/{moved}"
        if _commit(refs, ref):
            source["ref"] = ref
            rest = [
                path[len(moved) :].strip("/")
                if f"{path}/".startswith(f"{moved}/")
                else path
                for path in paths
            ]
            source["paths"] = [path for path in rest if path]
            if not source["paths"]:
                del source["paths"]
            return


def _check_git(source: dict[str, Any]) -> None:
    location = source.get("path") or source["location"].strip()
    proc = _run_git("ls-remote", "--", location, GIT_SSH_COMMAND=_ssh_command())
    if proc.returncode:
        message = _git_message(proc.stderr)
        raise CheckError(f"repository not found or no access: {message}")
    rows = (line.partition("\t") for line in proc.stdout.splitlines())
    refs = {name: commit for commit, _, name in rows}
    if "ref" in source and not _commit(refs, source["ref"]):
        _move_to_ref(source, refs)
    ref = source.get("ref")
    commit = _commit(refs, ref) if ref else refs.get("HEAD")
    if commit:
        source["revision"] = commit
    elif ref is None:
        raise CheckError("the repository has no default branch; set 'ref'")
    elif not COMMIT_RE.fullmatch(ref):  # the list does not show commit IDs
        raise CheckError(f"no branch or tag named {ref}")


def _ascii_url(location: str) -> str:
    """Encode a host or path with other letters, and leave out a user name."""
    parts = urlsplit(location)
    host = (parts.hostname or "").encode("idna").decode("ascii")
    host = f"[{host}]" if ":" in host else host
    port = f":{parts.port}" if parts.port else ""
    path = quote(parts.path, safe="/%:@!$&'()*+,;=~")
    query = quote(parts.query, safe="/%:@!$&'()*+,;=~?")
    return urlunsplit((parts.scheme, host + port, path, query, ""))


def web_opener(
    redirects: type[urllib.request.HTTPRedirectHandler],
) -> urllib.request.OpenerDirector:
    """Return an opener for only http and https, also after a redirect."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler,
        urllib.request.HTTPHandler,
        urllib.request.HTTPSHandler,
        redirects,
        urllib.request.HTTPDefaultErrorHandler,
        urllib.request.HTTPErrorProcessor,
        urllib.request.UnknownHandler,
    ):
        opener.add_handler(handler())
    return opener


def _get(url: str) -> tuple[str, str, bytes]:
    """Return the content type, the final address and the first bytes of a page."""
    opener = web_opener(urllib.request.HTTPRedirectHandler)
    request = urllib.request.Request(  # noqa: S310 - the opener has no other schemes
        url, headers={"User-Agent": "project-docs-check"}
    )
    with opener.open(request, timeout=URL_SECONDS) as reply:
        return reply.headers.get_content_type(), reply.url, reply.read(5)


def _get_in_time(url: str, seconds: float) -> tuple[str, str, bytes]:
    answer: Future[tuple[str, str, bytes]] = Future()

    def get() -> None:
        try:
            answer.set_result(_get(url))
        except Exception as exc:  # handed to the waiting caller
            answer.set_exception(exc)

    # A socket timeout alone does not stop a server that sends very slowly.
    threading.Thread(target=get, daemon=True).start()
    return answer.result(timeout=seconds)


def _page_list(page: str) -> str | None:
    """Return the address of the llms.txt beside a page or at the root of its host."""
    for url in dict.fromkeys(urljoin(page, name) for name in ("llms.txt", "/llms.txt")):
        try:
            content_type, final, start = _get_in_time(url, LIST_SECONDS)
        except urllib.error.HTTPError as exc:
            exc.close()
            continue
        except (OSError, ValueError, http.client.HTTPException):
            continue
        text = content_type in ("text/plain", "text/markdown")
        same = urlsplit(final).hostname == urlsplit(page).hostname
        if text and same and not start.lstrip().startswith(b"<"):
            return final
    return None


def _check_url(source: dict[str, Any]) -> None:
    url = _ascii_url(source["location"].strip())
    content_type, final, start = _get_in_time(url, URL_SECONDS)
    source["content_type"] = content_type
    host = urlsplit(final).hostname
    if host and host != urlsplit(url).hostname:
        source["redirected_to"] = host
    elif content_type == "text/html" and (pages := _page_list(final)):
        source["index"] = pages
    if content_type == "application/pdf" or start == b"%PDF-":
        source["hint"] = _pdf_hint()


def check_source(source: dict[str, Any]) -> None:
    """Contact a source at its own address, read-only and without its token.

    Adds `revision`, or `content_type` and `redirected_to` or `index`, or a `problem`.
    """
    if "problem" in source or source["type"] == "path":
        return
    try:
        if source["type"] == "git":
            _check_git(source)
        else:
            _check_url(source)
        return
    except CheckError as exc:
        problem = str(exc)
    except urllib.error.HTTPError as exc:
        exc.close()
        problem = f"cannot be read: HTTP {exc.code}"
        if exc.code in REFUSED:
            problem += (
                "; the server refused this simple request, "
                "so try the page once with the normal reading tools"
            )
    except (TimeoutError, subprocess.TimeoutExpired):
        problem = "cannot be read: no answer in time"
    except (OSError, ValueError, http.client.HTTPException) as exc:
        problem = f"cannot be read: {str(getattr(exc, 'reason', exc))[:160]}"
    if "auth_env" in source:
        problem += f" (tried without the token in {source['auth_env']})"
    source["problem"] = problem


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Resolve project documentation sources."
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Repository or a folder in it (default: current directory)",
    )
    parser.add_argument(
        "--home",
        default=None,
        help="Home directory (default: $HOME)",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit JSON (default and only output format)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Also contact each Git and URL source once and report whether it answers",
    )
    args = parser.parse_args(argv)
    repo_root = Path(args.repo) if args.repo is not None else Path.cwd()
    result = resolve_sources(repo_root, home=args.home)
    if args.check and result["sources"]:
        with ThreadPoolExecutor() as pool:
            try:
                list(pool.map(check_source, result["sources"]))
            except KeyboardInterrupt:
                os._exit(130)  # a normal exit would wait for the other checks
    home = Path.home() if args.home is None else Path(args.home)
    for source in result["sources"]:
        add_fetch_command(source, repo_root.resolve(), home)
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
