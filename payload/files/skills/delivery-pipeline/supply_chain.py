#!/usr/bin/env python3
# MIT License, for this file, and the workflow and the hook that it writes
#
# Copyright (c) 2026 richardlindstedt-sys (https://github.com/richardlindstedt-sys)
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
"""Check a commit for leaked secrets and vulnerable packages, and write its SBOM.

    python3 scripts/supply_chain.py --sbom sbom.cdx.json

`setup` copies this file into a repository, so that its gate, its CI and everyone
who works on it run the same check. It needs Python 3.11 or later and git, and it
runs on Linux and macOS. Three scanners do the work: Betterleaks (MIT) for secrets,
Syft (Apache-2.0) for the SBOM and OSV-Scanner (Apache-2.0) for known
vulnerabilities. An installed scanner of the pinned version is used; otherwise the
official release is downloaded once, checked against the SHA-256 below and kept in
~/.cache/supply-chain.

What is checked is the commit, not the working files: its whole history for secrets,
also the commit messages and binary files, and its lock files for packages. The list
of vulnerabilities is downloaded and compared here, so nothing about the project leaves
the computer; `--online` asks osv.dev instead, which is faster and sends the names and
versions of all packages.

Every package that a project file asks for must have been found in a lock file, so
that an unreadable or missing one is not taken for a clean result. Maven and many
Gradle projects have no lock file: check what they build with `--artifact`, and
accept the project file with `--unlocked-ok`.

Each run also plants a random token and a package with known vulnerabilities, and
fails when a scanner misses them: a scanner that finds nothing may be broken.

Exceptions belong in the repository, each for one finding: .betterleaksignore has
fingerprints, and osv-scanner.toml has [[IgnoredVulns]] entries with id, reason and
ignoreUntil. An entry without a reason or after its date does not count.

In a pre-push hook, `--commit SHA --outgoing REMOTE` looks only for secrets, and only
in the commits that the remote does not have yet. A leaked secret has to be stopped
there. A new vulnerability in an old package does not, so the command that releases or
deploys runs the full check first and stops when it fails. `setup --github` also writes
a workflow for GitHub, for a user who wants it. `setup --hook` writes a hook that looks for secrets like this, then runs
all checks of the project, `scripts/check --full`, and lets Git LFS upload its files.

Exit code: 0 nothing found, 1 something to fix, 2 the check could not run.
To update a scanner, change its version and take the new SHA-256 values from the
release page.
"""

from __future__ import annotations

import argparse
import codecs
import hashlib
import io
import json
import os
import platform
import re
import secrets
import shutil
import string
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
from collections import Counter
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

GITHUB = "https://github.com"
MAX_DOWNLOAD = 200 * 1024 * 1024
TIMEOUT_SECONDS = 1800
BINARY_MAX = 20_000_000  # bytes of a binary file that is searched for secrets
BINARY_PORTION = 200_000_000  # bytes of such files that are on the disk at one time
# Betterleaks leaves these out of every scan.
PICTURES = {".bmp", ".gif", ".jpeg", ".jpg", ".png", ".tif", ".tiff"}
PICTURES |= {".eot", ".otf", ".ttf", ".woff", ".woff2"}
ASK_SECONDS = 60
FETCH_SECONDS = 600
LINES_MAX = 60


@dataclass(frozen=True)
class Tool:
    version: str
    url: str
    version_args: tuple[str, ...]
    # By system and processor: name in the release and SHA-256.
    assets: dict[str, tuple[str, str]]


TOOLS = {
    "betterleaks": Tool(
        "2.0.3",
        "betterleaks/betterleaks/releases/download/v2.0.3",
        ("version",),
        {
            "linux-x64": (
                "betterleaks_2.0.3_linux_x64.tar.gz",
                "08300905d9c526a19712779ba05084a734ed9fdcc633da72a8ec4a708a6ba2ac",
            ),
            "linux-arm64": (
                "betterleaks_2.0.3_linux_arm64.tar.gz",
                "8790663ed57553f56aa8b750773c745fc900a5bf88055a224317fea37f096927",
            ),
            "darwin-x64": (
                "betterleaks_2.0.3_darwin_x64.tar.gz",
                "3a6dd8b2ccef0d6afedb5cffa32b5fcdafd19dda249f4df6a7366ab3f3c364a4",
            ),
            "darwin-arm64": (
                "betterleaks_2.0.3_darwin_arm64.tar.gz",
                "66b4ee570aeb0a8183503c89f39c5f619a526756ddc07ceaf67e7903754b7fce",
            ),
        },
    ),
    "syft": Tool(
        "1.58.0",
        "anchore/syft/releases/download/v1.58.0",
        ("version",),
        {
            "linux-x64": (
                "syft_1.58.0_linux_amd64.tar.gz",
                "8bf6b1b9f1cd0b9eaca595f8f4b45f5d2815850a5b0f78d31fac0023772d24e8",
            ),
            "linux-arm64": (
                "syft_1.58.0_linux_arm64.tar.gz",
                "3d9c44f7ce58599d3bd81461dfec1db79d0df5590485376831b079896448b1e2",
            ),
            "darwin-x64": (
                "syft_1.58.0_darwin_amd64.tar.gz",
                "2c9a9b71cc4437e3cf32a4f1ff05867cb4afc8a8f7fa93ee1dc4dcd6de632cc4",
            ),
            "darwin-arm64": (
                "syft_1.58.0_darwin_arm64.tar.gz",
                "24818be31c9473ad791e80802412e0942da8a2747facb53432b0c3053a699053",
            ),
        },
    ),
    "osv-scanner": Tool(
        "2.8.1",
        "google/osv-scanner/releases/download/v2.8.1",
        ("--version",),
        {
            "linux-x64": (
                "osv-scanner_linux_amd64",
                "57f5f728d1d2e5fe74c38e9e900d3ce707316b206360cfc3a798eb997d183b1f",
            ),
            "linux-arm64": (
                "osv-scanner_linux_arm64",
                "883a9bd165b837e92a745ec87d7a307d663420009f553d1a78415a399a7d63fc",
            ),
            "darwin-x64": (
                "osv-scanner_darwin_amd64",
                "a4c9f489224ef5e0696fb7bb4d85bacdf24b668107af0c072f91298d68662c45",
            ),
            "darwin-arm64": (
                "osv-scanner_darwin_arm64",
                "93c32a5854767fe0d99a5065ee082d9d9f62a20499b3dae2d0d7d21e62d84fe5",
            ),
        },
    ),
}
# A version with known vulnerabilities for each kind of package.
KNOWN_BAD = {
    "cargo": "pkg:cargo/time@0.1.42",
    "composer": "pkg:composer/guzzlehttp/psr7@1.8.0",
    "gem": "pkg:gem/nokogiri@1.10.0",
    "golang": "pkg:golang/golang.org/x/text@v0.3.0",
    "hex": "pkg:hex/plug@1.3.0",
    "maven": "pkg:maven/org.apache.logging.log4j/log4j-core@2.14.1",
    "npm": "pkg:npm/lodash@4.17.15",
    "nuget": "pkg:nuget/Newtonsoft.Json@12.0.1",
    "pub": "pkg:pub/http@0.12.0",
    "pypi": "pkg:pypi/jinja2@2.4.1",
    "swift": "pkg:swift/github.com/vapor/vapor@4.0.0",
}
# Where the exact versions of the packages come from that a project file asks for.
LOCKS = {
    "package.json": "package-lock.json, yarn.lock, pnpm-lock.yaml or bun.lock",
    "composer.json": "composer.lock",
    "Cargo.toml": "Cargo.lock",
    "pyproject.toml": "uv.lock, poetry.lock, pdm.lock or requirements.txt with `==`",
    "setup.py": "requirements.txt with `==`",
    "setup.cfg": "requirements.txt with `==`",
    "Pipfile": "Pipfile.lock",
    "Gemfile": "Gemfile.lock",
    "pubspec.yaml": "pubspec.lock",
    "mix.exs": "mix.lock",
    "build.gradle": "gradle.lockfile",
    "build.gradle.kts": "gradle.lockfile",
    ".csproj": "packages.lock.json",
    ".fsproj": "packages.lock.json",
    ".vbproj": "packages.lock.json",
}
KINDS = {
    "package.json": "npm",
    "composer.json": "composer",
    "Cargo.toml": "cargo",
    "Gemfile": "gem",
    "pubspec.yaml": "pub",
    "mix.exs": "hex",
    "build.gradle": "maven",
    "build.gradle.kts": "maven",
    ".csproj": "nuget",
    ".fsproj": "nuget",
    ".vbproj": "nuget",
}
# These files are not read in detail, only whether they ask for packages at all.
_GRADLE = r"\b(implementation|api|compileOnly|runtimeOnly|testImplementation)\b"
ASKS = {
    "setup.py": r"\b(install|extras)_require",
    "setup.cfg": r"\b(install|extras)_require",
    "Pipfile": r"^\[(dev-)?packages\]\s*\n+\s*[^\[\s]",
    "Gemfile": r"^\s*gem\b",
    "pubspec.yaml": r"^(dev_)?dependencies:",
    "mix.exs": r"\{:\w+,",
    "build.gradle": _GRADLE,
    "build.gradle.kts": _GRADLE,
    ".csproj": r"<PackageReference\b",
    ".fsproj": r"<PackageReference\b",
    ".vbproj": r"<PackageReference\b",
}
# One lock file in the folder of the workspace also covers these projects below it.
SHARED_LOCK = ("pubspec.yaml", "mix.exs")
LOCAL = ("file:", "link:", "portal:", "workspace:", "npm:", ".", "/", "~")
# Syft reads requirements/base.txt only under a name with "requirements" in it.
RENAMED = ".as-requirements.txt"
IMAGES = ("docker", "podman", "containerd", "registry", "singularity")
IMAGES += ("docker-archive", "oci-archive", "oci-dir")
WORKFLOW = """\
name: Supply chain

on:
  push:
    branches: [BRANCH]
  pull_request:
  schedule:
    # New vulnerabilities become known without a change here.
    - cron: "23 5 * * 1"
  workflow_dispatch:

permissions:
  contents: read

jobs:
  check:
    runs-on: ubuntu-24.04
    timeout-minutes: 20
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          fetch-depth: 0
          persist-credentials: false
      - run: python3 scripts/supply_chain.py --sbom sbom.cdx.json
      - uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        if: ${{ !cancelled() }}
        with:
          name: sbom
          path: sbom.cdx.json
          if-no-files-found: ignore
"""
# The options of the secret scanner for the files of a project with exceptions.
EXCEPTIONS = {"--config": ".betterleaks.toml", "--ignore-file": ".betterleaksignore"}
SCAN_OFF = "correct .betterleaks.toml: its exceptions switch the secret scan off"
# The other file that these settings begin with.
EXTENDS = re.compile(
    r"""(?ms)^(\[extend\](?:(?!^\[).)*?^\s*path\s*=\s*)(["']+)(.+?)\2"""
)
WORKFLOW_FILE = ".github/workflows/supply-chain.yml"
HOOK_FILE = ".githooks/pre-push"
HOOK_ON = "git config --local core.hooksPath .githooks"
HOOK = """\
#!/bin/sh
# Before a push: look for secrets in the commits that the remote does not have yet, and
# run all checks of the project. Each clone turns this on once with
# git config --local core.hooksPath .githooks
exec >&2

stop() {
    echo "pre-push: stopped the push: $1"
    exit 1
}

# Git gives the list of pushed refs once. Another command that wants it gets it as Git
# LFS does below: printf '%s\\n' "$refs" | command "$@"
refs=$(cat)
commits=
while IFS= read -r line; do
    # Name and commit here, name and commit there. Only the first can have spaces.
    line=${line% * *}
    sha=${line##* }
    case $sha in
    *[!0]*) ;;
    *) continue ;; # It deletes a branch or tag.
    esac
    sha=$(git rev-parse --verify "$sha^{commit}") || stop "${line% *} is no commit"
    commits="$commits $sha"
done <<END
$refs
END
[ -n "$commits" ] || exit 0

# The scan of a commit covers all before it, with the exceptions in that commit.
# shellcheck disable=SC2086
tips=$(git --no-replace-objects merge-base --independent $commits) ||
    stop "cannot compare the pushed commits"
for sha in $tips; do
    python3 scripts/supply_chain.py --commit "$sha" --outgoing "$1" </dev/null ||
        stop "scripts/supply_chain.py failed for commit $sha"
done

# The checks run on the files as they are here. That proves nothing about a file that is
# in the pushed commits and has changed since.
theirs=--remotes
[ -z "$(git for-each-ref --count=1 "refs/remotes/$1/")" ] || theirs="--remotes=$1"
changed() {
    git diff -z --no-renames --name-only --ignore-submodules=dirty HEAD
}
# shellcheck disable=SC2086
if [ -n "$(changed | tr '\\0' ' ')" ] && [ -n "$(changed | xargs -0 \\
    git --literal-pathspecs log -1 --format=%h $tips --not "$theirs" --)" ]; then
    changed | tr '\\0' '\\n'
    stop "commit or stash these first: the checks would see other files than you push"
fi
(
    # In a linked worktree, Git commands of a test would work on this repository.
    # shellcheck disable=SC2046
    unset $(git rev-parse --local-env-vars)
    CHECK
) </dev/null || stop "CHECK failed"
if [ "$tips" != "$(git rev-parse HEAD)" ] || [ -n "$(git status --porcelain)" ]; then
    echo "pre-push: the checks passed with the files that are here now. The push does not" \\
        "send all of them:"
    [ "$tips" = "$(git rev-parse HEAD)" ] || echo "it sends another commit than HEAD"
    git status --short
fi

# The rule for LFS can be in the files here, in a pushed commit or in one before that.
# shellcheck disable=SC2086
if git grep -qG '^[^#].*filter=lfs' $commits -- ':(glob)**/.gitattributes' ||
    git grep -qG '^[^#].*filter=lfs' -- ':(glob)**/.gitattributes' ||
    [ -n "$(git log -1 --format=%h -G'^[^#].*filter=lfs' $tips --not "$theirs" -- \\
        ':(glob)**/.gitattributes')" ]; then
    printf '%s\\n' "$refs" | git lfs pre-push "$@" ||
        stop "Git LFS did not upload the files of this repository. Is git-lfs installed?"
fi
"""
# The project's command for all checks, by the file that holds it.
CHECKS = {
    "scripts/check": "./scripts/check --full",
    "scripts/check.sh": "sh scripts/check.sh --full",
    "scripts/check.py": "python3 scripts/check.py --full",
    "scripts/check.ps1": "pwsh -NoProfile -File scripts/check.ps1 -Full",
    "scripts/check.mjs": "node scripts/check.mjs --full",
    "scripts/check.js": "node scripts/check.js --full",
}


class CheckError(Exception):
    """The check could not run, which is not the same as finding nothing."""


class SettingsError(CheckError):
    """The settings of the project are the reason, so only the project can correct it."""


@dataclass(frozen=True)
class Part:
    """A package in an SBOM."""

    purl: str
    kind: str
    name: str
    version: str  # empty: unknown
    files: tuple[str, ...]  # where it was found


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)


def _environment(scratch: Path) -> dict[str, str]:
    """The caller's environment without settings that change what is checked."""
    dropped = ("GIT_", "BETTERLEAKS_", "GITLEAKS_", "SYFT_", "OSV_")
    env = {k: v for k, v in os.environ.items() if not k.startswith(dropped)}
    return env | {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_LFS_SKIP_SMUDGE": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "SYFT_CHECK_FOR_APP_UPDATE": "false",
        "SYFT_JAVASCRIPT_INCLUDE_DEV_DEPENDENCIES": "true",
        "OSV_SCANNER_LOCAL_DB_CACHE_DIRECTORY": str(_cache() / "osv"),
        "TMPDIR": str(scratch),
    }


def _run(
    command: list[str],
    cwd: Path,
    env: dict[str, str],
    stdin: str = "",
    timeout: int = TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603 - fixed commands, no shell
            command,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            errors="replace",
            input=stdin,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckError(f"{Path(command[0]).name} did not run: {exc}") from None


def _git(
    root: Path,
    env: dict[str, str],
    *args: str,
    stdin: str = "",
    timeout: int = TIMEOUT_SECONDS,
) -> str:
    safe = ("-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false")
    safe += ("-c", "log.showSignature=false")
    result = _run(["git", *safe, *args], root, env, stdin, timeout)
    if result.returncode:
        raise CheckError(f"git {args[0]} failed: {result.stderr.strip()[-300:]}")
    return result.stdout


def _cache() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or ""
    root = Path(base) if os.path.isabs(base) else Path.home() / ".cache"
    return root / "supply-chain"


def _system() -> str:
    processors = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}
    processor = processors.get(platform.machine().lower(), platform.machine())
    return f"{platform.system().lower()}-{processor}"


def _download(name: str, tool: Tool) -> bytes:
    if _system() not in tool.assets:
        raise CheckError(
            f"there is no pinned {name} for {_system()}; install {name} "
            f"{tool.version} so that it is on PATH"
        )
    asset, expected = tool.assets[_system()]
    url = f"{GITHUB}/{tool.url}/{asset}"
    print(f"Downloading {url}", flush=True)
    try:
        with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310
            data = response.read(MAX_DOWNLOAD + 1)
    except OSError as exc:
        raise CheckError(f"cannot download {name}: {exc}") from None
    found = hashlib.sha256(data).hexdigest()
    if found != expected:
        raise CheckError(f"{url} has SHA-256 {found}, expected {expected}")
    if not asset.endswith(".tar.gz"):
        return data
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        member = archive.extractfile(name)
        if member is None:
            raise CheckError(f"{asset} contains no program {name}")
        return member.read()


def find_tool(name: str, scratch: Path, env: dict[str, str]) -> str:
    """The pinned version: installed, downloaded earlier, or downloaded now."""
    tool = TOOLS[name]
    installed = shutil.which(name)
    if installed:
        result = _run([installed, *tool.version_args], scratch, env)
        version = rf"(?<![\w.]){re.escape(tool.version)}(?![\w.])"
        if re.search(version, result.stdout + result.stderr):
            return installed
    target = _cache() / f"{name}-{tool.version}" / name
    if not target.is_file():
        data = _download(name, tool)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as new:
            new.write(data)
        os.chmod(new.name, 0o755)  # noqa: S103 - a program
        os.replace(new.name, target)
    return str(target)


# Secrets

IF_NONE = (
    "If it is none, add its fingerprint to .betterleaksignore, with the reason in a "
    "comment above it."
)


def _leaks(
    tool: str,
    place: Path,
    revision: str | None,
    options: list[str],
    env: dict[str, str],
) -> list[dict[str, Any]]:
    """What the scanner finds in commits of a repository, or in a folder."""
    with tempfile.TemporaryDirectory(dir=env["TMPDIR"]) as folder:
        output = Path(folder) / "leaks.json"
        # From inside a folder, no exception for a path can match the one above it.
        command = [tool, "git", str(place)] if revision else [tool, "fs", "."]
        command += options
        if revision:
            command += ["--revision", revision, "--include", "merges,commit-messages"]
            # A linked worktree keeps its Git storage in the main one.
            command += ["--allow-external-objects"]
        command += ["--redact", "--no-allow-signatures", "--no-banner", "--no-color"]
        cwd = Path(folder) if revision else place
        result = _run([*command, "--output", str(output)], cwd, env)
        try:
            data = json.loads(output.read_text(encoding="utf-8"))
            complete = data["scan"]["state"] == "complete"
            findings = data["findings"] or []
        except (OSError, ValueError, KeyError, TypeError):
            complete, findings = False, []
        if not complete or result.returncode not in (0, 1):
            raise CheckError(f"the secret scan failed: {result.stderr.strip()[-600:]}")
        return findings


def _present(root: Path, env: dict[str, str], shas: list[str]) -> set[str]:
    """Those that are in this repository; a partial clone would download the others."""
    env = env | {"GIT_NO_LAZY_FETCH": "1"}
    names = "".join(f"{sha}\n" for sha in shas)
    lines = _git(root, env, "cat-file", "--batch-check", stdin=names).splitlines()
    return {line.split()[0] for line in lines if not line.endswith(" missing")}


def _known(root: Path, env: dict[str, str], remote: str) -> tuple[list[str], str]:
    """Commits that the remote has, as far as they are here, and a note."""
    fetched = f"refs/remotes/{remote}/"
    refs = _git(root, env, "for-each-ref", "--format=%(refname)", fetched).split("\n")
    # Asking the remote needs the user's own settings, such as a credential helper.
    kept = ("GIT_ASKPASS", "GIT_CONFIG", "GIT_SSH", "GIT_SSL")
    own = {k: v for k, v in env.items() if not k.startswith("GIT_CONFIG")}
    own |= {k: v for k, v in os.environ.items() if k.startswith(kept)}
    address = remote
    try:
        url = ("remote", "get-url", "--", remote)
        push_url = _git(root, own, *url[:2], "--push", *url[2:]).strip()
        if push_url != _git(root, own, *url).strip():
            address = push_url
    except CheckError:
        pass  # It is an address, not a name.
    ask = ("ls-remote", "--heads", "--tags", "--", address)
    try:
        listed = _git(root, own, *ask, timeout=ASK_SECONDS)
    except CheckError:
        note = "  the remote did not answer, so what was last fetched from it counts"
        return [ref for ref in refs if ref], note
    tips = [line.split("\t", 1) for line in listed.splitlines() if "\t" in line]
    here = _present(root, env, [sha for sha, _ in tips])
    absent = [ref for sha, ref in tips if sha not in here and "refs/heads/" in ref]
    old = {ref: fetched + ref.removeprefix("refs/heads/") for ref in absent}
    # The remote's branch went on, or is another one now: a secret may have left it.
    moved = [ref for ref in absent if old[ref] in refs]
    wanted = moved or ([] if here else absent)
    if not wanted:
        return sorted(here), ""
    try:
        # Only gets the commits: no branch, tag or other name changes.
        fetch = ("-c", "gc.auto=0", "-c", "maintenance.auto=false", "fetch", "--quiet")
        fetch += ("--no-tags", "--no-prune", "--no-prune-tags", "--refmap=", "--stdin")
        fetch += ("--no-recurse-submodules", "--no-write-fetch-head", "--", address)
        names = "".join(f"{ref}\n" for ref in wanted)
        _git(root, own, *fetch, stdin=names, timeout=FETCH_SECONDS)
    except CheckError:
        note = (
            "  newer commits of the remote are not here; `git fetch` it and repeat this"
        )
        return [*here, *(old[ref] for ref in moved)], note
    return sorted(_present(root, env, [sha for sha, _ in tips])), ""


def _outgoing(
    root: Path, env: dict[str, str], commit: str, known: list[str]
) -> tuple[str, set[str]]:
    """What to scan before a push, and the commits in it that the remote lacks."""
    without = "".join(f"^{name}\n" for name in known)
    newer = ("rev-list", "--boundary", "--stdin", commit)
    lines = _git(root, env, *newer, stdin=without).split()
    new = {line for line in lines if not line.startswith("-")}
    edge = [line[1:] for line in lines if line.startswith("-")]
    if not edge:
        return commit, new
    # The scanner takes one range. It can hold commits that the remote has.
    newest = ("rev-list", "--no-walk=sorted", "--max-count=1")
    return f"{_git(root, env, *newest, *edge).strip()}..{commit}", new


def _only_merged(root: Path, env: dict[str, str], item: dict[str, Any]) -> bool:
    """Whether a merge commit only took the finding over from one of its parents."""
    place = item.get("location", {})
    sha, path = item.get("attributes", {}).get("git.sha"), place.get("path")
    start, end = place.get("start_line"), place.get("end_line")
    if not (sha and path and start and end):
        return False
    _, *parents = _git(root, env, "rev-list", "--parents", "--max-count=1", sha).split()
    if len(parents) < 2:
        return False
    texts = []
    for commit in (sha, *parents):
        try:
            texts.append(_git(root, env, "show", f"{commit}:{path}").split("\n"))
        except CheckError:  # This one does not have the file.
            texts.append([])
    merged, *before = texts
    found = "\n".join(["", *merged[start - 1 : end], ""])
    return bool(found.strip()) and any(
        found in "\n".join(["", *lines, ""]) for lines in before
    )


def _fingerprint(item: dict[str, Any]) -> str:
    """For a finding that is only about the kind of file, the Git ID of that file."""
    own = item.get("match", {}).get("fingerprint")
    return str(own or item.get("attributes", {}).get("git.blob_sha", ""))


def _marked(root: Path, env: dict[str, str], item: dict[str, Any]) -> bool:
    """Whether the line of a finding says that scanners should allow it."""
    place, sha = item.get("location", {}), item.get("attributes", {}).get("git.sha")
    start, end = place.get("start_line"), place.get("end_line")
    if not (sha and place.get("path") and start and end):
        return False
    try:
        lines = _git(root, env, "show", f"{sha}:{place['path']}").split("\n")
    except CheckError:  # in an archive
        return False
    return any(
        re.search(r"\b(?:better|git)leaks:allow\b", x) for x in lines[start - 1 : end]
    )


def _write_binary(
    root: Path, env: dict[str, str], blobs: dict[str, tuple[str, int]], folder: Path
) -> None:
    """Write those of these files that Git takes for binary, each below its ID."""
    with tempfile.TemporaryFile() as names:
        names.write("".join(f"{sha}\n" for sha in blobs).encode())
        names.seek(0)
        with subprocess.Popen(  # noqa: S603 - fixed command, no shell
            ["git", "cat-file", "--batch"],  # noqa: S607
            cwd=root,
            env=env,
            stdin=names,
            stdout=subprocess.PIPE,
        ) as process:
            assert process.stdout is not None  # noqa: S101 - for the type checker
            for sha, (name, size) in blobs.items():
                process.stdout.readline()
                data = process.stdout.read(size + 1)[:size]
                if len(data) != size:
                    raise CheckError("git cat-file failed")
                if b"\0" not in data[:8000]:
                    continue
                if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
                    data = data.decode("utf-16", errors="replace").encode()
                target = folder / sha / name
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                except OSError:  # a name that this file system does not take
                    (folder / sha).mkdir(exist_ok=True)
                    (folder / sha / "file").write_bytes(data)


def _binary_leaks(
    tool: str,
    root: Path,
    wanted: list[str],
    options: list[str],
    token: str,
    env: dict[str, str],
) -> tuple[list[dict[str, Any]], int]:
    """Secrets in the binary files of these commits, which the other scan leaves out,
    and the number of files that are too large for this."""
    env = env | {"GIT_NO_LAZY_FETCH": "1"}
    which = "".join(f"{name}\n" for name in wanted)
    objects = ("rev-list", "--objects", "--missing=allow-any", "--stdin")
    listed = _git(root, env, *objects, stdin=which).split("\n")
    names = dict(line.split(" ", 1) for line in listed if " " in line)
    form = "--batch-check=%(objecttype) %(objectname) %(objectsize)"
    ids = "".join(f"{sha}\n" for sha in names)
    blobs: dict[str, tuple[str, int]] = {}
    for line in _git(root, env, "cat-file", form, stdin=ids).splitlines():
        kind, sha, size = (*line.split(), "")[:3]
        if kind == "blob" and Path(names[sha]).suffix.lower() not in PICTURES:
            blobs[sha] = (names[sha], int(size))
    small = {sha: blob for sha, blob in blobs.items() if blob[1] <= BINARY_MAX}
    portions: list[dict[str, tuple[str, int]]] = [{}]
    used = 0
    for sha, blob in small.items():
        if used + blob[1] > BINARY_PORTION and portions[-1]:
            portions.append({})
            used = 0
        portions[-1][sha] = blob
        used += blob[1]
    findings = []
    for portion in portions:
        for sha, item in _scan_portion(tool, root, portion, options, token, env):
            find = ("log", "--format=%H", "-m", f"--find-object={sha}", "--stdin")
            commits = _git(root, env, *find, stdin=which).split()
            item["location"] = {"path": names[sha]}
            sent = commits[-1] if commits else ""
            item["attributes"] = {"git.sha": sent, "git.blob_sha": sha}
            findings.append(item)
    return findings, len(blobs) - len(small)


def _scan_portion(
    tool: str,
    root: Path,
    blobs: dict[str, tuple[str, int]],
    options: list[str],
    token: str,
    env: dict[str, str],
) -> list[tuple[str, dict[str, Any]]]:
    """The findings in those of these files that are binary, each with the file's ID."""
    with tempfile.TemporaryDirectory(dir=env["TMPDIR"]) as name:
        folder = Path(name)
        (folder / "planted").mkdir()
        planted = f'\0\nTOKEN = "{token}"\n'.encode()
        (folder / "planted/settings").write_bytes(planted)
        _write_binary(root, env, blobs, folder)
        found = [
            (Path(item.get("location", {}).get("path", "?")).parts[0], item)
            for item in _leaks(tool, folder, None, options, env)
        ]
        works = any(sha == "planted" for sha, _ in found)
        if not works and options and _leaks(tool, folder, None, [], env):
            raise SettingsError(
                f"{SCAN_OFF}: they hide a planted token in a binary file"
            )
    if not works:
        raise CheckError("the secret scan did not find a token in a binary file")
    return [(sha, item) for sha, item in found if sha in blobs]


def _scan_settings(path: Path, tree: Path, scratch: Path, depth: int = 0) -> Path:
    """The settings of the scan, with the whole path of the file that they extend: it
    counts from the project, and the scan runs in another folder."""
    text = path.read_text(encoding="utf-8", errors="replace")
    match = EXTENDS.search(text)
    if not match or depth > 3 or not (tree / match[3]).is_file():
        return path
    other = _scan_settings(tree / match[3], tree, scratch, depth + 1)
    copy = scratch / f"exceptions-{depth}.toml"
    text = f"{text[: match.end(1)]}{json.dumps(str(other))}{text[match.end() :]}"
    copy.write_text(text, encoding="utf-8")
    return copy


def _accepted(path: Path) -> set[str]:
    """The entries of .betterleaksignore."""
    if not path.is_file():
        return set()
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return {line.split()[0] for line in lines if line.strip() and line[0] != "#"}


def check_secrets(
    root: Path,
    tree: Path,
    commit: str,
    options: argparse.Namespace,
    scratch: Path,
    env: dict[str, str],
) -> Report:
    report = Report()
    revision = f"{options.since}..{commit}" if options.since else commit
    new, wanted = None, [revision]
    if options.outgoing is not None:
        known, note = _known(root, env, options.outgoing)
        wanted = [commit, *(f"^{name}" for name in known)]
        report.lines += [note] if note else []
        revision, new = _outgoing(root, env, commit, known)
    shallow = _git(root, env, "rev-parse", "--is-shallow-repository").strip()
    if shallow == "true" and (new is None or (new and revision == commit)):
        raise CheckError(
            "this clone has only a part of the history; run `git fetch --unshallow`, "
            "or set `fetch-depth: 0` in the checkout step"
        )
    tool = find_tool("betterleaks", scratch, env)
    exceptions = []
    for option, name in EXCEPTIONS.items():
        if (tree / name).is_file():
            exceptions += [option, str(_scan_settings(tree / name, tree, scratch))]
            report.lines.append(f"  with the exceptions in {name}")

    planted = scratch / "planted"
    planted.mkdir()
    letters = string.ascii_letters + string.digits
    token = "ghp_" + "".join(secrets.choice(letters) for _ in range(36))
    (planted / "settings.py").write_text(f'TOKEN = "{token}"\n', encoding="utf-8")
    _git(planted, env, "init", "-q")
    _git(planted, env, "add", "settings.py")
    author = ("-c", "user.name=check", "-c", "user.email=check@example.invalid")
    _git(planted, env, *author, "commit", "-q", "--no-gpg-sign", "-m", "planted")
    try:
        works, reason = bool(_leaks(tool, planted, "HEAD", exceptions, env)), ""
    except CheckError as exc:
        works, reason = False, f": {exc}"
    if not works and exceptions and _leaks(tool, planted, "HEAD", [], env):
        raise SettingsError(f"{SCAN_OFF}{reason or ': they hide a planted token'}")
    if not works:
        raise CheckError(f"the secret scan did not find a planted token{reason}")

    if new is None:
        commits = int(_git(root, env, "rev-list", "--count", revision))
    else:
        commits = len(new)
    findings = _leaks(tool, root, revision, exceptions, env) if commits else []
    if new is not None:
        findings = [
            item
            for item in findings
            if item.get("attributes", {}).get("git.sha") in {None, *new}
            and not _only_merged(root, env, item)
        ]
    if commits:
        found = {_fingerprint(item) for item in findings}
        binary, large = [], 0
        try:
            binary, large = _binary_leaks(tool, root, wanted, exceptions, token, env)
        except CheckError as exc:
            if not findings:
                raise
            report.failures.append(str(exc))  # with what the first scan found
        findings += [item for item in binary if _fingerprint(item) not in found]
        accepted = _accepted(tree / ".betterleaksignore")
        findings = [item for item in findings if _fingerprint(item) not in accepted]
        if large:
            report.lines.append(
                f"  {large} files over {BINARY_MAX // 1_000_000} MB were searched only "
                "if they are text"
            )
    for item in findings:
        place = item.get("location", {})
        where = "the commit message"
        if place.get("path"):
            line = place.get("start_line")
            where = f"{place['path']}:{line}" if line else str(place["path"])
        sha = str(item.get("attributes", {}).get("git.sha", ""))[:12]
        report.failures.append(
            f"secret: {item.get('rule_id')} in {where}, commit {sha}, "
            f"fingerprint {_fingerprint(item)}"
        )
    if marked := sum(_marked(root, env, item) for item in findings):
        report.lines.append(
            f"  {marked} of these have a comment such as `betterleaks:allow` in their "
            "line. That does not count here."
        )
    report.lines.insert(0, f"Secrets: {len(findings)} found in {commits} commits")
    if findings and new is not None:
        report.lines.append(
            "  Do not push these commits. Removing a secret in one more commit is not "
            "enough: it has to leave the commits that have it, or be replaced where it "
            f"was issued. {IF_NONE}"
        )
    elif findings:
        report.lines.append(
            "  A secret in the history is leaked, also when a later commit removes "
            "it: replace it where it was issued, then add its fingerprint to "
            f".betterleaksignore. {IF_NONE}"
        )
    return report


# Packages


def _files(tree: Path) -> Iterator[Path]:
    skipped = {"node_modules", "vendor", ".venv"}
    for folder, folders, names in os.walk(tree):
        folders[:] = sorted(set(folders) - skipped)
        for name in sorted(names):
            path = Path(folder) / name
            if not path.is_symlink():
                yield path


def _load(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text) if path.suffix == ".json" else tomllib.loads(text)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _table(data: Any, *names: str) -> dict[str, Any]:
    for name in names:
        data = data.get(name) if isinstance(data, dict) else None
    return data if isinstance(data, dict) else {}


def _python_name(text: str) -> str:
    match = re.match(r"\s*([A-Za-z0-9][\w.-]*)", text)
    return re.sub(r"[-_.]+", "-", match.group(1)).lower() if match else ""


def _python_names(data: dict[str, Any]) -> set[str]:
    project, poetry = _table(data, "project"), _table(data, "tool", "poetry")
    lists = [project.get("dependencies")]
    lists += _table(project, "optional-dependencies").values()
    lists += _table(data, "dependency-groups").values()
    rows = [row for rows in lists if isinstance(rows, list) for row in rows]
    names = {_python_name(row) for row in rows if isinstance(row, str)}
    tables = [_table(poetry, "dependencies"), _table(poetry, "dev-dependencies")]
    tables += [
        _table(poetry, "group", g, "dependencies") for g in _table(poetry, "group")
    ]
    for table in tables:
        local = {n for n, v in table.items() if isinstance(v, dict) and "path" in v}
        names |= {_python_name(name) for name in table.keys() - local - {"python"}}
    sources = _table(data, "tool", "uv", "sources").items()
    here = ("path", "workspace")
    names -= {
        _python_name(name)
        for name, source in sources
        if isinstance(source, dict) and any(key in source for key in here)
    }
    return names - {"", _python_name(str(project.get("name") or ""))}


def _wanted(path: Path) -> set[str] | None:
    """Names of the packages that a project file asks for. None: some, unnamed."""
    key = path.name if path.name in LOCKS else path.suffix
    if key in ASKS:
        text = path.read_text(encoding="utf-8", errors="replace")
        return None if re.search(ASKS[key], text, re.M) else set()
    data = _load(path)
    if key == "pyproject.toml":
        return _python_names(data)
    names = set()
    if key == "package.json":
        for kind in ("dependencies", "devDependencies", "optionalDependencies"):
            for name, version in _table(data, kind).items():
                if not str(version).startswith(LOCAL):
                    names.add(name.lower())
    elif key == "composer.json":
        for kind in ("require", "require-dev"):
            names |= {name.lower() for name in _table(data, kind) if "/" in name}
    elif key == "Cargo.toml":
        for kind in ("dependencies", "dev-dependencies", "build-dependencies"):
            for name, value in _table(data, kind).items():
                detail = value if isinstance(value, dict) else {}
                if "path" not in detail and "git" not in detail:
                    names.add(str(detail.get("package") or name).lower())
    return names


def _own_packages(tree: Path) -> set[tuple[str, str, str]]:
    """Kind, name and version (*: any) of what this repository itself makes."""
    found = set()
    for path in _files(tree):
        if path.name == "package.json":
            data, kind = _load(path), "npm"
            name = str(data.get("name") or "").lower()
        elif path.name == "pyproject.toml":
            data, kind = _load(path), "pypi"
            data = _table(data, "project") or _table(data, "tool", "poetry")
            name = _python_name(str(data.get("name") or ""))
        elif path.name == "Cargo.toml":
            data, kind = _table(_load(path), "package"), "cargo"
            name = str(data.get("name") or "").lower()
        elif path.name == "pom.xml":
            text = path.read_text(encoding="utf-8", errors="replace")
            text = re.sub(
                r"<(parent|dependencies|build)>.*?</\1>", "", text, flags=re.S
            )
            match = re.search(r"<artifactId>\s*([^<\s]+)", text)
            data, kind = {}, "maven"
            name = match.group(1).lower() if match else ""
        else:
            continue
        version = data.get("version")
        found.add((kind, name, version if isinstance(version, str) else "*"))
    return found


def _is_own(part: Part, own: set[tuple[str, str, str]]) -> bool:
    name = part.name.rsplit("/", 1)[-1] if part.kind == "maven" else part.name
    versions = {v for kind, n, v in own if (kind, n) == (part.kind, name)}
    return bool(versions) and (not part.version or bool(versions & {part.version, "*"}))


def _is_requirements(path: Path) -> bool:
    folder = path.parent.name == "requirements"
    return path.suffix == ".txt" and (folder or "requirements" in path.name)


def make_readable(tree: Path) -> None:
    for path in list(_files(tree)):
        if _is_requirements(path) and "requirements" not in path.name:
            path.rename(path.with_name(path.name + RENAMED))


def not_checked(
    tree: Path, parts: Iterable[Part], accepted: Iterable[str]
) -> list[str]:
    """What project files ask for and no scan could check, because it was not read."""
    parts, allowed = list(parts), [Path(path) for path in accepted]
    own, found = _own_packages(tree), []
    own_names = {(kind, name) for kind, name, _ in own}
    for path in _files(tree):
        name = Path(str(path.relative_to(tree)).removesuffix(RENAMED))
        if any(name.is_relative_to(prefix) for prefix in allowed):
            continue
        key = path.name if path.name in LOCKS else path.suffix
        if _is_requirements(path):
            text = path.read_text(encoding="utf-8", errors="replace")
            rows = text.replace("\\\n", " ").splitlines()
            wanted: set[str] | None = {_python_name(row) for row in rows} - {""}
            kind, folders, need = "pypi", [], "an exact version (`==`)"
        elif key in LOCKS:
            wanted, need = _wanted(path), LOCKS[key]
            kind, folders = KINDS.get(key, "pypi"), [name.parent]
            if wanted is not None or key in SHARED_LOCK:
                folders = list(name.parents)
            folders.append(name.parent / "requirements")
        else:
            continue
        read = {
            part.name
            for part in parts
            if part.kind == kind and part.version
            for file in map(Path, part.files)
            if (file.parent in folders if folders else file == name)
        }
        if wanted is None:
            missing = [] if read else ["its packages"]
        else:
            missing = sorted(n for n in wanted - read if (kind, n) not in own_names)
        if missing:
            more = f" and {len(missing) - 5} more" if len(missing) > 5 else ""
            found.append(f"{name}: {', '.join(missing[:5])}{more}; needs {need}")
    # Maven takes versions from a parent that is not in the repository. Elsewhere a
    # missing version is normal: a Go module in another folder, or a Gradle wrapper.
    files = {part.files[0] for part in parts if part.files}
    for file in sorted(file for file in files if Path(file).name == "pom.xml"):
        names = {
            part.name
            for part in parts
            if part.files[:1] == (file,) and not part.version and not _is_own(part, own)
        }
        if names and not any(Path(file).is_relative_to(prefix) for prefix in allowed):
            text = ", ".join(sorted(names)[:5])
            found.append(f"{file}: {len(names)} without a version, such as {text}")
    return found


def _kind_and_name(purl: str) -> tuple[str, str]:
    kind, _, rest = purl.removeprefix("pkg:").partition("/")
    path = re.split(r"[?#]", rest)[0]
    name = unquote(path.rsplit("@", 1)[0] if "@" in path.lstrip("@") else path)
    if kind == "pypi":
        name = re.sub(r"[-_.]+", "-", name)
    return kind, name.lower()


def make_sbom(
    source: str, name: str, version: str, output: Path, env: dict[str, str]
) -> list[Part]:
    """Write a CycloneDX SBOM of `source` and return the packages in it."""
    tool = find_tool("syft", output.parent, env)
    command = [tool, "scan", source, "--quiet", "--source-name", name]
    command += ["--source-version", version, "--output", f"cyclonedx-json={output}"]
    result = _run(command, output.parent, env)
    try:
        text = output.read_text(encoding="utf-8").replace(RENAMED, "")
        output.write_text(text, encoding="utf-8")
        data = json.loads(text)
        if result.returncode or data["bomFormat"] != "CycloneDX":
            raise ValueError
        parts = set()
        for item in data.get("components") or []:
            if purl := item.get("purl"):
                files = tuple(
                    entry["value"].lstrip("/")
                    for entry in item.get("properties") or []
                    if re.fullmatch(r"syft:location:\d+:path", entry["name"])
                )
                known = item.get("version") if "@" in purl.lstrip("@") else ""
                parts.add(Part(purl, *_kind_and_name(purl), known or "", files))
        return sorted(parts, key=lambda part: (part.purl, part.files))
    except (OSError, ValueError, KeyError, TypeError):
        raise CheckError(
            f"no SBOM of {source}: {result.stderr.strip()[-600:]}"
        ) from None


def _write_bom(path: Path, purls: Iterable[str]) -> None:
    parts = []
    for purl in purls:
        before, _, version = re.split(r"[?#]", purl)[0].rpartition("@")
        name = unquote(before.rsplit("/", 1)[-1])
        parts.append({"type": "library", "name": name, "version": unquote(version)})
        parts[-1]["purl"] = purl
    bom = {"bomFormat": "CycloneDX", "specVersion": "1.6", "version": 1}
    path.write_text(json.dumps({**bom, "components": parts}), encoding="utf-8")


def _fixed_in(package: dict[str, Any], ids: list[str]) -> str:
    versions = {
        event["fixed"]
        for item in package.get("vulnerabilities", [])
        if item.get("id") in ids
        for affected in item.get("affected", [])
        if affected.get("package", {}).get("name", "").lower()
        == package["package"]["name"].lower()
        for part in affected.get("ranges", [])
        if part.get("type") != "GIT"
        for event in part.get("events", [])
        if "fixed" in event
    }
    return f"fixed in {' / '.join(sorted(versions)[:4])}" if versions else "no fix yet"


def _vulnerabilities(
    purls: list[str], scratch: Path, env: dict[str, str], online: bool
) -> list[tuple[float | None, set[str], str]]:
    """Severity (None: unknown), IDs and description of each known vulnerability."""
    tool = find_tool("osv-scanner", scratch, env)
    checked, planted = scratch / "packages.cdx.json", scratch / "planted.cdx.json"
    kinds = {_kind_and_name(purl)[0] for purl in purls}
    _write_bom(checked, purls)
    _write_bom(planted, (KNOWN_BAD[kind] for kind in sorted(kinds & set(KNOWN_BAD))))
    command = [tool, "scan", "source", "--format", "json"]
    command += ["--lockfile", str(checked), "--lockfile", str(planted)]
    if not online:
        command += ["--offline-vulnerabilities", "--download-offline-databases"]
        (_cache() / "osv").mkdir(parents=True, exist_ok=True)
    result = _run(command, scratch, env)
    try:
        results = json.loads(result.stdout)["results"] or []
        if result.returncode not in (0, 1):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        lines = [x for x in result.stderr.splitlines() if "Neither CPE" not in x]
        raise CheckError(
            "the vulnerability check failed: " + " ".join(lines)[-600:]
        ) from None
    found, proven = [], set()
    for source in results:
        control = Path(source["source"]["path"]).name == planted.name
        for package in source["packages"]:
            info = package["package"]
            if control:
                proven.add(info["name"].lower().replace(":", "/"))
                continue
            for group in package.get("groups", []):
                ids = group["ids"]
                score = group.get("max_severity") or ""
                severity = float(score) if re.fullmatch(r"[\d.]+", score) else None
                if any(name.startswith("MAL-") for name in ids):
                    severity = 10.0
                shown = "unknown severity" if severity is None else f"{severity}"
                text = f"{info['name']} {info['version']} ({info['ecosystem']}): "
                text += f"{shown}, {', '.join(ids)}, {_fixed_in(package, ids)}"
                found.append((severity, {*ids, *(group.get("aliases") or [])}, text))
    for kind in sorted(kinds & set(KNOWN_BAD)):
        if _kind_and_name(KNOWN_BAD[kind])[1] not in proven:
            raise CheckError(f"the vulnerability check missed {KNOWN_BAD[kind]}")
    found.sort(key=lambda item: (item[0] is not None, -(item[0] or 0), item[2]))
    return found


def _exceptions(tree: Path) -> tuple[dict[str, str], list[str]]:
    """Accepted vulnerability IDs with their reasons, and entries that do not count."""
    path = tree / "osv-scanner.toml"
    if not path.is_file():
        return {}, []
    entries = _load(path).get("IgnoredVulns")
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise CheckError("osv-scanner.toml has no readable [[IgnoredVulns]] entries")
    accepted, unused = {}, []
    for entry in entries:
        name, until = str(entry.get("id")), entry.get("ignoreUntil")
        day = until.date() if isinstance(until, datetime) else until
        reason = str(entry.get("reason") or "").strip()
        if not reason:
            unused.append(f"  osv-scanner.toml: {name} does not count without a reason")
        elif day is not None and not isinstance(day, date):
            unused.append(f"  osv-scanner.toml: ignoreUntil of {name} is not a date")
        elif day is not None and day <= date.today():
            unused.append(
                f"  osv-scanner.toml: the exception for {name} ended on {day}"
            )
        else:
            accepted[name] = f"{reason} (until {day or 'further notice'})"
    return accepted, unused


def check_packages(
    root: Path,
    tree: Path,
    commit: str,
    scratch: Path,
    env: dict[str, str],
    options: argparse.Namespace,
) -> Report:
    report = Report()
    make_readable(tree)
    sources = [f"dir:{tree}"]
    if options.artifact:
        path = Path(options.artifact)
        if path.exists():
            kind = "dir" if path.is_dir() else "file"
            sources.append(f"{kind}:{path.resolve()}")
        elif options.artifact.partition(":")[0] in IMAGES:
            sources.append(options.artifact)
        else:
            # Syft would look for an image of this name in public registries.
            raise CheckError(
                f"there is no {options.artifact}; write an image as docker:NAME"
            )
    accepted, notes = _exceptions(tree)
    own = _own_packages(tree)
    purls: set[str] = set()
    for number, source in enumerate(sources):
        output = scratch / f"sbom-{number}.cdx.json"
        parts = make_sbom(source, root.name, commit, output, env)
        what = "the artifact" if number else "the commit"
        kinds = Counter(kind for kind, _ in {(p.kind, p.purl) for p in parts})
        text = ", ".join(f"{count} {kind}" for kind, count in sorted(kinds.items()))
        report.lines.append(f"SBOM of {what}: {text or 'no packages'}")
        purls |= {p.purl for p in parts if p.version and not _is_own(p, own)}
        if number == 0:
            missing = not_checked(tree, parts, options.unlocked_ok)
            report.failures += [f"packages not checked: {line}" for line in missing]
        unknown = {p.name for p in parts if not p.version and not _is_own(p, own)}
        if unknown:
            text = ", ".join(sorted(unknown)[:5])
            report.lines.append(
                f"  {len(unknown)} without a version, so not checked, such as {text}"
            )
    if options.sbom:
        # The SBOM describes what is delivered: the artifact, if there is one.
        shutil.copyfile(scratch / f"sbom-{len(sources) - 1}.cdx.json", options.sbom)
        report.lines.append(f"  written to {options.sbom}")
    if not purls:
        report.lines += ["Vulnerabilities: no packages to check", *notes]
        return report
    blocking, others, used = [], [], set()
    for score, ids, text in _vulnerabilities(
        sorted(purls), scratch, env, options.online
    ):
        if match := sorted(ids & accepted.keys()):
            used.update(match)
            notes.append(f"  accepted: {text}: {accepted[match[0]]}")
        # An unknown severity may be a high one.
        elif score is None or score >= options.fail_on:
            blocking.append(text)
        else:
            others.append(text)
    notes += [
        f"  osv-scanner.toml: {name} is no longer needed"
        for name in sorted(accepted.keys() - used)
    ]
    report.lines.append(
        f"Vulnerabilities: {len(blocking)} to fix and {len(others)} below "
        f"{options.fail_on:g} in {len(purls)} packages"
    )
    unproven = {_kind_and_name(purl)[0] for purl in purls} - set(KNOWN_BAD)
    if unproven:
        kinds_text = ", ".join(sorted(unproven))
        report.lines.append(f"  not known to work for this kind: {kinds_text}")
    report.lines += [*notes, *(f"  {text}" for text in others[:LINES_MAX])]
    if len(others) > LINES_MAX:
        report.lines.append(f"  ... {len(others) - LINES_MAX} more")
    report.failures += [f"vulnerable: {text}" for text in blocking]
    return report


def _root(env: dict[str, str]) -> Path:
    return Path(_git(Path.cwd(), env, "rev-parse", "--show-toplevel").rstrip("\n"))


def check(options: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="prime-supply-chain-") as folder:
        scratch = Path(folder).resolve()
        env = _environment(scratch)
        root = _root(env)
        resolve = ("rev-parse", "--verify", "--end-of-options")
        commit = _git(root, env, *resolve, f"{options.commit}^{{commit}}").strip()
        if options.since:
            since = f"{options.since}^{{commit}}"
            options.since = _git(root, env, *resolve, since).strip()
        tree = scratch / "tree"
        tree.mkdir()
        index = env | {"GIT_INDEX_FILE": str(scratch / "index")}
        _git(root, index, "read-tree", commit)
        files = ["--all"]
        if options.outgoing is not None:  # it needs only the exceptions
            listed = _git(root, index, "ls-files", "-sz", "--", *EXCEPTIONS.values())
            settings = EXCEPTIONS["--config"]
            text = (
                _git(root, index, "show", f":{settings}") if settings in listed else ""
            )
            # A link needs the file that it names, and settings the one they extend.
            if "120000 " not in listed and not EXTENDS.search(text):
                entries = filter(None, listed.split("\0"))
                files = ["--", *(entry.partition("\t")[2] for entry in entries)]
        _git(root, index, "checkout-index", f"--prefix={tree}/", *files)
        folders = [scratch / "secrets", scratch / "packages"]
        for path in folders:
            path.mkdir()
        with ThreadPoolExecutor(2) as pool:
            jobs = [
                pool.submit(check_secrets, root, tree, commit, options, folders[0], env)
            ]
            if options.outgoing is None:
                jobs.append(
                    pool.submit(
                        check_packages, root, tree, commit, folders[1], env, options
                    )
                )
            failures, broken = [], []
            for job in jobs:
                try:
                    report = job.result()
                except SettingsError as exc:
                    failures.append(str(exc))
                    continue
                except CheckError as exc:
                    broken.append(str(exc))
                    continue
                print("\n".join(report.lines))
                failures += report.failures
        for text in failures:
            print(f"FAILED: {text}")
        for text in broken:
            print(f"ERROR: {text}")
        if broken:
            return 2
        print(f"{'NOT OK' if failures else 'OK'}: commit {commit}")
        return 1 if failures else 0


def _default_branch(root: Path, env: dict[str, str]) -> str:
    try:
        name = _git(root, env, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        name = name.strip().removeprefix("origin/")
    except CheckError:
        refs = ("refs/heads", "refs/remotes/origin")
        known = _git(root, env, "for-each-ref", "--format=%(refname:lstrip=-1)", *refs)
        usual = [n for n in ("main", "master", "trunk") if n in known.split()]
        try:
            head = _git(root, env, "symbolic-ref", "--short", "HEAD").strip()
        except CheckError:
            head = "main"
        name = usual[0] if usual else head
    return name if re.fullmatch(r"[\w./-]+", name) else "main"


def _shell(script: Path) -> str:
    """The shell that the first line names, with its options, or nothing."""
    text = script.read_text(encoding="utf-8", errors="replace")
    match = re.match(r"#!.*\b(\w*sh\b[\w -]*)$", text.partition("\n")[0])
    return match[1].rstrip() if match else ""


def _check_command(root: Path) -> tuple[str, str]:
    """The project's command for all checks, or else what is missing for it."""
    found = [name for name in CHECKS if (root / name).is_file()]
    if not found:
        return "", (
            "there is no command for all checks. Write scripts/check, or the same with "
            "the ending .sh, .py, .ps1, .mjs or .js"
        )
    if len(found) > 1:
        names = ", ".join(found)
        return "", f"there is more than one command for all checks: {names}. Keep one"
    command = CHECKS[found[0]]
    if found[0] == "scripts/check" and not os.access(root / found[0], os.X_OK):
        return "", "scripts/check is not executable. Run `chmod +x scripts/check`"
    if found[0] == "scripts/check.sh":
        # With its options: without `-e`, a script goes on after a failure.
        command = command.replace("sh", _shell(root / found[0]) or "sh", 1)
    return command, ""


def _for_clones(root: Path, env: dict[str, str]) -> tuple[dict[str, str], str]:
    """What the hook needs to start in every clone: files to write, and a hint."""
    files, hint, checks = {}, "", ("scripts/check", "scripts/check.sh")
    scripts = [HOOK_FILE, *(name for name in checks if (root / name).is_file())]
    # Only what the repository says counts, not the user's own file.
    asked = ("-c", f"core.attributesFile={os.devnull}", "check-attr", "eol", "--")
    for name in scripts:
        # With CRLF line ends, a script does not start, and `git push` can hang.
        if _git(root, env, *asked, name).endswith(": lf\n"):
            continue
        folder, _, file = name.rpartition("/")
        rule = f"{file} text eol=lf"
        if name == "scripts/check" and not _shell(root / name):
            hint += (
                f" In a clone with CRLF line ends, {name} does not start without the "
                f"line `{rule}` in {folder}/.gitattributes."
            )
        else:
            files[f"{folder}/.gitattributes"] = f"{rule}\n"
    mode = ("config", "--type=bool", "--default=true", "core.fileMode")
    if _git(root, env, *mode).strip() == "false":
        started = " ".join(name for name in scripts if name != "scripts/check.sh")
        hint += (
            " Git does not record here that a file is executable (core.fileMode), and "
            "other clones would leave out the hook: use `git add --chmod=+x "
            f"{started}`."
        )
    return files, hint


def setup(options: argparse.Namespace) -> int:
    """Put this check into the repository. Never overwrites a different file."""
    env = _environment(Path(tempfile.gettempdir()))
    root = _root(env)
    files = {"scripts/supply_chain.py": Path(__file__).read_text(encoding="utf-8")}
    if options.github or (root / WORKFLOW_FILE).exists():
        branch = _default_branch(root, env)
        files[WORKFLOW_FILE] = WORKFLOW.replace("BRANCH", branch)
    if options.hook:
        command, missing = _check_command(root)
        if missing:
            print(f"nothing written: {missing}, then repeat this")
            return 1
        files[HOOK_FILE] = HOOK.replace("CHECK", command)
        rules, hint = _for_clones(root, env)
        files |= rules
    code, written = 0, False
    for name, content in files.items():
        path = root / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise CheckError(f"{name} is not a normal file")
        same = (
            path.is_file()
            and path.read_text(encoding="utf-8", errors="replace") == content
        )
        # Git leaves out a hook that is not executable.
        if same and (name != HOOK_FILE or os.access(path, os.X_OK)):
            print(f"unchanged: {name}")
        elif path.is_file() and not (same or (options.update and name.endswith(".py"))):
            how = "compare it with this version yourself"
            if name == HOOK_FILE:
                how = "to get this version, remove yours and repeat this"
            if name.endswith(".py"):
                how = "for an older copy of this check, run `setup --update`"
            if name.endswith(".gitattributes"):
                how = f"add the line `{content.strip()}` to it"
            print(f"kept: {name} already exists and is different; {how}")
            code = 1
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            if name == HOOK_FILE:
                path.chmod(0o755)
            print(f"written: {name}")
            written = True
    if not written:
        return code
    hook = (
        "In the pre-push hook of this repository, only look for secrets: `python3 "
        "scripts/supply_chain.py --commit <pushed commit> --outgoing <remote>`."
    )
    if options.hook:
        hook = (
            f"Each clone, also this one, turns the hook on with `{HOOK_ON}`; write that "
            f"into ENVIRONMENT.md as `Once after cloning: {HOOK_ON}`.{hint}"
        )
    print(
        "Next: leave scripts/supply_chain.py out of the formatter, linter and type "
        "checker of the project (ruff: `extend-exclude`), so that `setup --update` can "
        "replace it. Commit these files and run `python3 scripts/supply_chain.py` once. "
        f"{hook} Run the full check when dependencies change, and let the command that "
        "releases or deploys run it first and stop when it fails."
    )
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n")[0],
        epilog="Exit code: 0 nothing found, 1 something to fix, 2 could not run.",
    )
    sub = parser.add_subparsers(dest="command")
    into = sub.add_parser("setup", help="Copy this check into the current repository")
    into.add_argument(
        "--github",
        action="store_true",
        help="Also write a workflow that runs this check on GitHub, each week too",
    )
    into.add_argument(
        "--update", action="store_true", help="Replace an older copy of this script"
    )
    into.add_argument(
        "--hook",
        action="store_true",
        help=f"Also write {HOOK_FILE}: a look for secrets and scripts/check --full",
    )
    parser.add_argument("--commit", default="HEAD", help="What to check (HEAD)")
    part = parser.add_mutually_exclusive_group()
    part.add_argument("--since", help="Look for secrets only in the commits after it")
    part.add_argument(
        "--outgoing",
        metavar="REMOTE",
        help="Only look for secrets, in the commits that this remote does not have",
    )
    parser.add_argument("--sbom", type=Path, help="Write the CycloneDX SBOM here")
    parser.add_argument(
        "--artifact", help="Also check this file, folder or image (docker:NAME)"
    )
    parser.add_argument(
        "--fail-on", type=float, default=7.0, help="Lowest severity that fails (7.0)"
    )
    parser.add_argument(
        "--online", action="store_true", help="Send package names to osv.dev; faster"
    )
    parser.add_argument(
        "--unlocked-ok",
        action="append",
        default=[],
        metavar="PATH",
        help="Accept a project file or folder without exact versions; repeatable",
    )
    options = parser.parse_args(argv)
    try:
        return setup(options) if options.command == "setup" else check(options)
    except (CheckError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
