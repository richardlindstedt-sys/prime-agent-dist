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
also the commit messages and binary files, and its lock files for packages. With
`--worktree` it is the files as they are now, committed or not, and the history; a
repository without a commit is checked like that by itself. The list of vulnerabilities
is downloaded and compared here, so nothing about the project leaves the computer;
`--online` asks osv.dev instead, which is faster and sends the names and versions of
all packages. When the download fails, the list of the last download that worked is
used for up to 7 days, and the output says from when it is.

Every package that a project file asks for must have been found in a lock file, so
that an unreadable or missing one is not taken for a clean result. Maven and many
Gradle projects have no lock file: check what they build with `--artifact`, and
accept the project file with `--unlocked-ok`. Beside a lock file, the settings of the
package manager have to keep out versions that are only hours old, and install scripts
where it would run them: that is how malicious packages arrive before they are known.

A file or folder that is given with `--artifact` is also searched for secrets. A built
web page contains the values that the build got, and Git never saw those: also the
values of the .env files here that look like secrets. An image is searched layer by
layer when it is given as a file, docker-archive:FILE from `docker save -o FILE NAME`
or oci-archive:FILE; an image by name, docker:NAME, is not.

Each run also plants a random token and packages that are known to be vulnerable or
malicious, and fails when a scanner misses them: a scanner that finds nothing may be
broken. The planted package of a Linux distribution has to show the fixes that its
release has, and with an image in a file, a token in a layer has to be found.

`look npm:NAME` asks the registry about a package before its first install: is there one
of this name, how old is it and how much is it used. A name can be invented.

Exceptions belong in the repository, each for one finding: .betterleaksignore has
fingerprints, and osv-scanner.toml has [[IgnoredVulns]] entries with id, reason and
ignoreUntil. An entry without a reason or after its date does not count.

In a pre-push hook, `--commit SHA --outgoing REMOTE` looks for secrets, and only in the
commits that the remote does not have yet. When Git pushes to other addresses than the
one it fetches from, these are the commits that one of them lacks, and what was fetched
does not count. When these commits change a file that names packages, it also checks the
packages, so that no push brings in one that is known to be vulnerable or malicious. A
vulnerability then stops the push only in a version that the remote does not have yet,
and malware in any. `--worktree` compares the same way with the last commit. So a new
vulnerability in an old package does not stop other work, and the command that releases
or deploys runs the full check first and stops when it fails. A vulnerability in a
package of a Linux distribution that has no fix for it yet is listed but does not stop a
check: no image can avoid it.

A project that wants only the secret scan has the line `Not wanted: vulnerability scan`
in its ENVIRONMENT.md. Of its packages, only known malware then stops a check.

`setup --github` also writes a workflow for GitHub, for a user who wants it, and says
that ENVIRONMENT.md then needs the line `Wanted: hosted CI`. `setup --hook` writes a hook
that does this check, then runs all checks of the project, `scripts/check --full`, and
lets Git LFS upload its files.

Exit code: 0 nothing found, 1 something to fix, 2 the check could not run.
To update a scanner, change its version and take the new SHA-256 values from the
release page.
"""

from __future__ import annotations

import argparse
import ast
import base64
import codecs
import configparser
import hashlib
import io
import json
import mmap
import os
import platform
import re
import secrets
import shlex
import shutil
import string
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import warnings
from collections import Counter, deque
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import IO, Any
from urllib.parse import quote, unquote

GITHUB = "https://github.com"
HERE = Path(__file__).resolve().parent
MAX_DOWNLOAD = 200 * 1024 * 1024
TIMEOUT_SECONDS = 1800
BINARY_MAX = 20_000_000  # bytes of a binary file that is searched for secrets
BINARY_PORTION = 200_000_000  # bytes of such files that are on the disk at one time
# Betterleaks leaves these out of every scan.
PICTURES = {".bmp", ".gif", ".jpeg", ".jpg", ".png", ".tif", ".tiff"}
PICTURES |= {".eot", ".otf", ".ttf", ".woff", ".woff2"}
# The first bytes of a program: ELF, and Mach-O of 32 and 64 bits in both byte orders.
PROGRAMS = {b"\x7fELF": "ELF"}
PROGRAMS |= dict.fromkeys(
    (
        b"\xfe\xed\xfa\xce",
        b"\xfe\xed\xfa\xcf",
        b"\xce\xfa\xed\xfe",
        b"\xcf\xfa\xed\xfe",
    ),
    "Mach-O",
)
ASK_SECONDS = 60
FETCH_SECONDS = 600
PUSH_SECONDS = 300  # for the packages of a push, with the download of the list
LIST_SECONDS = 7 * 24 * 3600  # how old a kept list of vulnerabilities may be
LINES_MAX = 60
LEFT_OUT_MAX = 20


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
    # The scanner names these without the distribution, and only with it in `distro`.
    "apk": "pkg:apk/alpine/openssl@3.0.7-r0?distro=alpine-3.17",
    "deb": "pkg:deb/debian/openssl@3.0.11-1~deb12u1?distro=debian-12",
    "rpm": "pkg:rpm/almalinux/openssl@3.0.7-25.el9_3?arch=x86_64"
    "&distro=almalinux-9.3&epoch=1&upstream=openssl-3.0.7-25.el9_3.src.rpm",
}
# Packages of a Linux distribution. The advisories name their source package.
DISTRIBUTIONS = ("apk", "deb", "rpm")
# Malicious versions. One of them is enough: an advisory can be withdrawn.
KNOWN_MALWARE = {
    "npm": (
        "pkg:npm/chalk@5.6.1",
        "pkg:npm/flatmap-stream@0.1.1",
        "pkg:npm/plain-crypto-js@4.2.1",
    ),
    "pypi": (
        "pkg:pypi/lightning@2.6.2",
        "pkg:pypi/litellm@1.82.7",
        "pkg:pypi/num2words@0.5.15",
    ),
}
# Where the exact versions of the packages come from that a project file asks for.
LOCKS = {
    "package.json": (
        "package-lock.json, npm-shrinkwrap.json, yarn.lock, pnpm-lock.yaml or bun.lock"
    ),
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
SETUP_FILES = ("setup.py", "setup.cfg")
# These files are not read in detail, only whether they ask for packages at all.
_GRADLE = r"\b(implementation|api|compileOnly|runtimeOnly|testImplementation)\b"
ASKS = {
    "Gemfile": r"^\s*gem\b",
    "pubspec.yaml": r"^(dev_)?dependencies:",
    "mix.exs": r"\{:\w+,",
    "build.gradle": _GRADLE,
    "build.gradle.kts": _GRADLE,
    ".csproj": r"<PackageReference\b",
    ".fsproj": r"<PackageReference\b",
    ".vbproj": r"<PackageReference\b",
}
# Names of other files that decide which packages a project gets.
NAMES_PACKAGES = r"(?i)(.*[.-])?lock(file|\.json|\.yaml)?|go\.(mod|sum)|pom\.xml"
NAMES_PACKAGES += r"|Package\.resolved|npm-shrinkwrap\.json"
# How a package with an install script gets into a project with strict-allow-scripts.
DECIDE_SCRIPTS = (
    "Add packages with `npm install --ignore-scripts <name>`, or install those of the "
    "lock file with `npm ci --ignore-scripts`. Then `npm install-scripts ls` lists the "
    "install scripts that are not decided yet: `npm install-scripts deny <name>` for "
    "each, or `approve <name>` and `npm rebuild <name>` when the package does not work "
    "without it. Never use --dangerously-allow-all-scripts"
)
# What an install needs, by lock file: the file that holds a setting, the setting, its
# value, and what to do. Malicious versions are mostly found within hours, so a version
# has to be some days old. npm and Yarn 4 also run the install scripts of all packages,
# or did so until lately. pnpm and Yarn wait one day in new versions, but the lock file
# does not tell the version, and pnpm then still takes a package that has only newer ones.
GUARDS = {
    "package-lock.json": (
        (
            ".npmrc",
            "min-release-age",
            "[1-9]",
            "set `min-release-age=3` in {}.npmrc (needs npm 11.10)",
        ),
        (
            ".npmrc",
            "(strict-allow-scripts|ignore-scripts)",
            "true",
            "set `strict-allow-scripts=true` in {}.npmrc (needs npm 11.16). "
            f"{DECIDE_SCRIPTS}",
        ),
        # Without these, an older npm ignores the two settings above without a word.
        (
            ".npmrc",
            "engine-strict",
            "true",
            "set `engine-strict=true` in {}.npmrc",
        ),
        (
            "package.json",
            r"engines\.npm",
            r">=\s*(1[1-9]\.(1[6-9]|[2-9]\d)|(1[2-9]|[2-9]\d))",
            'set `"engines": {{"npm": ">=11.16"}}` in {}package.json. An older npm '
            "then stops; `npm install -g npm@11` updates it",
        ),
    ),
    "pnpm-lock.yaml": (
        (
            "pnpm-workspace.yaml",
            "minimumReleaseAge",
            "[1-9]",
            "set `minimumReleaseAge: 4320` in {}pnpm-workspace.yaml (needs pnpm 10.16)",
        ),
        # An older pnpm ignores that setting without a word.
        (
            "package.json",
            r"engines\.pnpm",
            r">=\s*(10\.(1[6-9]|[2-9]\d)|(1[1-9]|[2-9]\d))",
            'set `"engines": {{"pnpm": ">=10.16"}}` in {}package.json. An older pnpm '
            "then stops",
        ),
    ),
    "yarn.lock": (
        (
            ".yarnrc.yml",
            "npmMinimalAgeGate",
            "[1-9]",
            "set `npmMinimalAgeGate: 3d` in {}.yarnrc.yml (needs Yarn 4.10)",
        ),
        (
            ".yarnrc.yml",
            "enableScripts",
            "false",
            "set `enableScripts: false` in {}.yarnrc.yml",
        ),
    ),
    "bun.lock": (
        (
            "bunfig.toml",
            r"install\.minimumReleaseAge",
            "[1-9]",
            "set `minimumReleaseAge = 259200` below `[install]` in {}bunfig.toml "
            "(needs Bun 1.3)",
        ),
    ),
    # uv writes the setting into the lock file, wherever it stands.
    "uv.lock": (
        (
            "uv.lock",
            "exclude-newer(-span)?",
            r"(P\D*)?[1-9]",
            'set `exclude-newer = "3 days"` below `[tool.uv]` in {}pyproject.toml, '
            "then run `uv lock` (needs uv 0.9.17). Does it fail for a package whose "
            "version is younger than three days? Then `uv remove <name> && uv add "
            "<name>` takes the one before: keep its extras, such as `'<name>[<extra>]'`, "
            "and its `--dev` or `--group`, but no version",
        ),
    ),
    "poetry.lock": (
        (
            "poetry.toml",
            r"solver\.min-release-age",
            "[1-9]",
            "set `min-release-age = 3` below `[solver]` in {}poetry.toml "
            "(needs Poetry 2.4)",
        ),
    ),
    "Cargo.lock": (
        (
            ".cargo/config.toml",
            r"registry\.global-min-publish-age",
            "[1-9]",
            'set `global-min-publish-age = "3 days"` below `[registry]` in '
            "{}.cargo/config.toml (needs Cargo 1.100)",
        ),
    ),
    "composer.lock": (
        (
            "composer.json",
            r"config\.policy\.cooldown\.period",
            "[1-9]",
            'set `"policy": {{"cooldown": {{"period": "3 days"}}}}` below "config" in '
            "{}composer.json (needs Composer 2.11)",
        ),
    ),
}
# These also count in a folder above the lock file, when this is in them.
ABOVE = {
    ".yarnrc.yml": ".",
    ".cargo/config.toml": ".",
    "pnpm-workspace.yaml": "packages:",
}
# One lock file in the folder of the workspace also covers these projects below it.
SHARED_LOCK = ("pubspec.yaml", "mix.exs")
LOCAL = ("file:", "link:", "portal:", "workspace:", "npm:", ".", "/", "~")
# What the first bytes of a text say about its encoding.
BYTE_ORDER_MARKS = {
    codecs.BOM_UTF8: "utf-8-sig",
    codecs.BOM_UTF16_LE: "utf-16",
    codecs.BOM_UTF16_BE: "utf-16",
}
# Syft reads requirements/base.txt only under a name with "requirements" in it.
RENAMED = ".as-requirements.txt"
# The other images that Syft reads: by name, and a file of Singularity.
IMAGES = ("docker", "podman", "containerd", "registry", "singularity")
# An image in a file or folder, such as the file of `docker save`. Its layers are tar
# files, which the secret scan opens.
SAVED_IMAGES = ("docker-archive", "oci-archive", "oci-dir")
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
# SHA-256 of the hooks that released versions wrote, with CHECK for the command, so that
# `setup --update` replaces them: v0.9.0 to v0.10.2, and v0.11.0 to v0.15.0. When HOOK
# changes, add the released one here.
OLD_HOOKS = {
    "42f66d5205cdc65d9d9ef457bb0ac840d1730275a16dca2613540cd152146d14",
    "fc62ba210752bc866c40a8afc5caebab5e281448c05a1fd5eb3810042630a640",
}
HOOK = """\
#!/bin/sh
# Before a push: look for secrets in the commits that the remote does not have yet, and
# run all checks of the project, unless these commits change only documentation. When
# they change a file that names packages, the packages are also checked for known
# vulnerabilities and malware. That takes some seconds, and minutes when their list has
# to be downloaded over a slow connection. Each clone turns this hook on once with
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

theirs=--remotes
[ -z "$(git for-each-ref --count=1 "refs/remotes/$1/")" ] || theirs="--remotes=$1"
# A file of the pushed commits that is not documentation, by the rule of next_step.py of
# Prime Agent; of a merge, what it brings into its first parent. Without one, the checks
# of the project do not run.
# shellcheck disable=SC2086
names=$(git -c core.quotePath=false log --format= --name-only --no-renames \\
    --diff-merges=first-parent $tips --not "$theirs" --) ||
    stop "cannot list the files of the pushed commits"
code=
while IFS= read -r name; do
    case $name in
    AGENTS.md | */AGENTS.md | CLAUDE.md | */CLAUDE.md | SKILL.md | */SKILL.md) ;;
    skills/*/*.md | */skills/*/*.md | skills/*/*.markdown | */skills/*/*.markdown) ;;
    "" | *.md | *.markdown | *.rst | *.adoc | *.png | *.jpg | *.jpeg | *.gif) continue ;;
    LICENSE | */LICENSE | COPYING | */COPYING | NOTICE | */NOTICE) continue ;;
    AUTHORS | */AUTHORS | CHANGELOG | */CHANGELOG) continue ;;
    .prime/agent/docs-source.json) continue ;;
    .prime/agent/contracts/[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]-*.json) continue ;;
    esac
    code=$name
    break
done <<END
$names
END

# The checks run on the files as they are here. That proves nothing about a file that is
# in the pushed commits and has changed since.
changed() {
    git diff -z --no-renames --name-only --ignore-submodules=dirty HEAD
}
# shellcheck disable=SC2086
if [ -z "$code" ]; then
    echo "pre-push: the pushed commits change no file besides documentation, so the" \\
        "checks of the project do not run"
elif [ -n "$(changed | tr '\\0' ' ')" ] && [ -n "$(changed | xargs -0 \\
    git --literal-pathspecs log -1 --format=%h $tips --not "$theirs" --)" ]; then
    changed | tr '\\0' '\\n'
    stop "commit or stash these first: the checks would see other files than you push"
fi
[ -z "$code" ] || (
    # In a linked worktree, Git commands of a test would work on this repository.
    # shellcheck disable=SC2046
    unset $(git rev-parse --local-env-vars)
    CHECK
) </dev/null || stop "CHECK failed"
if [ -n "$code" ] && { [ "$tips" != "$(git rev-parse HEAD)" ] ||
    [ -n "$(git status --porcelain)" ]; }; then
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
# A script of such a name is a helper, not the command for all checks, unless it runs
# checks, knows --full, or the hook names it. scripts/check itself is always one.
RUNS_CHECKS = re.compile(
    r"(?<![\w-])(?:ruff|eslint|biome|oxlint|prettier|v?tsc|svelte-check|mypy|pyright"
    r"|pylint|flake8|black|pytest|unittest|tox|nox|vitest|jest|mocha|playwright|cypress"
    r"|gofmt|golangci-lint|go\s+(?:test|vet)|cargo|clippy|make|just|gradlew?|mvnw?"
    r"|dotnet\s+test|phpunit|phpstan|rspec|rubocop|shellcheck|lint\w*|tests"
    r"|Invoke-Pester|Invoke-ScriptAnalyzer|hadolint|bicep\s+(?:lint|build)"
    r"|blood\s+(?:check|lint|test)"
    r"|(?:npm|pnpm|yarn|bun|composer)\s+(?:run\s+)?(?:test|check|typecheck)\w*"
    r"|scripts/[\w.-]+|--full|-Full)(?![\w-])"
)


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
    env |= _allowed_folders(env)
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
    pipe = subprocess.PIPE
    try:
        with subprocess.Popen(  # noqa: S603 - fixed commands, no shell
            command,
            cwd=cwd,
            env=env,
            stdin=pipe,
            stdout=pipe,
            stderr=pipe,
            text=True,
            errors="replace",
        ) as process:
            try:
                out, err = process.communicate(stdin, timeout)
            except BaseException:
                # An ssh that Git started and that still asks for a password would go on
                # reading the terminal.
                with suppress(OSError):
                    children = ["pkill", "-P", str(process.pid)]
                    subprocess.run(children, check=False)  # noqa: S603 - fixed command
                process.kill()
                raise
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckError(f"{Path(command[0]).name} did not run: {exc}") from None
    return subprocess.CompletedProcess(command, process.returncode, out, err)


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


def _users_own(env: dict[str, str]) -> dict[str, str]:
    """The environment with the user's own settings, such as a credential helper."""
    kept = ("GIT_ASKPASS", "GIT_CONFIG", "GIT_SSH", "GIT_SSL")
    own = {k: v for k, v in env.items() if not k.startswith("GIT_CONFIG")}
    return own | {k: v for k, v in os.environ.items() if k.startswith(kept)}


def _allowed_folders(env: dict[str, str]) -> dict[str, str]:
    """The setting with the folders of other owners in which the user lets Git work,
    such as a checkout in a container. Git stops there without it."""
    listed = ("config", "-z", "--get-all", "safe.directory")
    try:
        # Not from inside a repository: its own settings must not allow anything.
        folders = _git(Path(os.sep), _users_own(env), *listed).split("\0")[:-1]
    except CheckError:
        return {}  # There is no such setting.
    found = {"GIT_CONFIG_COUNT": str(len(folders))}
    for number, folder in enumerate(folders):
        found[f"GIT_CONFIG_KEY_{number}"] = "safe.directory"
        found[f"GIT_CONFIG_VALUE_{number}"] = folder
    return found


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
# Where a finding of a generic rule with low or medium confidence is left out: test data,
# the words of a translation, and samples. A finding of another rule, such as a token,
# counts everywhere.
LEFT_OUT = re.compile(
    r"(?i)(^|/)(tests?|__tests__|specs?|e2e|cypress|playwright|testdata|fixtures"
    r"|__fixtures__|__mocks__)/"
    r"|(^|/)(test_[^/]*|[^/]*_test\.\w+|[^/]*\.(test|spec|cy)\.\w+|tests\.py"
    r"|conftest\.py)$"
    r"|(^|/)(locales?|i18n|l10n|lang|translations|messages)/([^/]+/)*[^/]+\."
    r"(json|po|pot|ya?ml|properties|xlf|xliff|arb|ftl|strings|resx|toml)$"
    # In these folders, a program in code form too; messages/ can hold any code.
    r"|(^|/)(locales?|i18n|l10n|lang|translations)/([^/]+/)*[^/]+\.([cm]?[jt]s|php)$"
    r"|\.(example|sample|template|dist)$|\.(example|sample)\.\w+$"
    r"|(^|/)(example|sample)\.env$"
)
# A value of an .env file in an artifact: a variable of such a name can hold a secret.
MAY_BE_SECRET = re.compile(
    r"(?i)secret|passw|pwd|token|key|private|credential|auth|dsn"
)
# It holds one when it is an address with a password, or a random value whose name says
# secret. A value of a form that only public keys have never does. Otherwise the name
# decides: a public one, or one that does not say secret, holds none.
STRONG_NAME = re.compile(r"(?i)secret|private|passw|pwd|credential|token")
SECRET_NAME = re.compile(
    r"(?i)secret|passw|pwd|token|private|credential|auth_?(token|key|secret)"
    r"|(?<!public_)(?<!site_)(?<!anon_)(?<!publishable_)key"
)
PUBLIC_NAME = re.compile(
    r"(?i)(anon|publishable|public|site)_?key|_url$|_dsn$|_domain$|_id$"
)
WITH_PASSWORD = re.compile(r"://[^/@\s:]*:[^/@\s]+@")
PUBLIC_VALUES = {
    r"https://[0-9a-f]{32}@[\w.-]+\.sentry\.io/\d+": "a Sentry DSN, which is public",
    r"phc_\w{20,}": "a PostHog project key, which is public",
    r"(pk_(live|test)|sb_publishable)_\w+": "a publishable key",
    r"pk\.eyJ[\w.-]+": "a Mapbox public token",
}
# A Google API key is public only for the browser: Gemini and server keys look the same.
GOOGLE_KEY = r"AIza[\w-]{35}"
# Not "public": frameworks put it into the name of every variable for the browser.
FOR_BROWSERS = re.compile(r"(?i)firebase|maps|places|recaptcha")
ENV_LINE = re.compile(r"(?m)^\s*(?:export\s+)?([A-Za-z_]\w*)\s*=\s*(.*?)\s*$")


def _leaks(
    tool: str,
    place: Path,
    revision: str | None,
    options: list[str],
    env: dict[str, str],
    only: str = ".",
) -> list[dict[str, Any]]:
    """What the scanner finds in commits of a repository, or in (a part of) a folder."""
    with tempfile.TemporaryDirectory(dir=env["TMPDIR"]) as folder:
        output = Path(folder) / "leaks.json"
        # From inside a folder, no exception for a path can match the one above it.
        command = [tool, "git", str(place)] if revision else [tool, "fs", only]
        command += options
        if revision:
            command += ["--revision", revision, "--include", "merges,commit-messages"]
            # A linked worktree keeps its Git storage in the main one.
            command += ["--allow-external-objects"]
        # Not --redact: it also changes names that contain the value. Nothing here shows
        # a value, and --silent keeps the scanner from showing it.
        command += ["--silent", "--no-allow-signatures", "--no-banner", "--no-color"]
        cwd = Path(folder) if revision else place
        result = _run([*command, "--output", str(output)], cwd, env)
        try:
            data = json.loads(output.read_text(encoding="utf-8"))
            complete = data["scan"]["state"] == "complete"
            findings = [_without_value(item) for item in data["findings"] or []]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            complete, findings = False, []
        if not complete or result.returncode not in (0, 1):
            raise CheckError(f"the secret scan failed: {result.stderr.strip()[-600:]}")
        return findings


def _without_value(item: dict[str, Any]) -> dict[str, Any]:
    """A finding without the secret: only what is shown and compared is kept."""
    names = ("rule_id", "confidence", "location", "attributes")
    kept = {name: item[name] for name in names if name in item}
    match = item.get("match") or {}
    kept["match"] = (
        {"fingerprint": match["fingerprint"]} if "fingerprint" in match else {}
    )
    value = str(match.get("value") or "")
    kept["public"] = _public_value(value)
    if item.get("rule_id") == "jwt":
        kept["role"] = _jwt_role(value)
    return kept


def _jwt_role(token: str) -> str:
    """The role in a JSON Web Token: Supabase gives the browser one with `anon`."""
    try:
        body = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (IndexError, ValueError):
        return ""
    return str(data.get("role") or "") if isinstance(data, dict) else ""


def _present(root: Path, env: dict[str, str], shas: list[str]) -> set[str]:
    """Those that are in this repository; a partial clone would download the others."""
    ask = ("cat-file", "--batch-check")
    names = "".join(f"{sha}\n" for sha in shas)
    # Git before 2.45 does not know the first of these, and with the second it stops at
    # a name of a file that the clone lacks.
    offline = env | {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}
    try:
        listed = _git(root, offline, *ask, stdin=names)
    except CheckError:
        listed = _git(root, env, *ask, stdin=names)
    lines = listed.splitlines()
    return {line.split()[0] for line in lines if not line.endswith(" missing")}


def _known(
    root: Path, env: dict[str, str], remote: str, commit: str
) -> tuple[list[str], str]:
    """Commits that the remote has, as far as they are here, and a note. Git runs the
    hook once for each address that it pushes to. When these are other than the one
    that fetch uses, nothing fetched counts, and the result is where `commit` begins
    to be new to one of them: commits that each of them has."""
    fetched = f"refs/remotes/{remote}/"
    own = _users_own(env)
    url = ("remote", "get-url", "--", remote)
    try:
        listed = _git(root, own, *url[:2], "--push", "--all", *url[2:])
        addresses = [address for address in listed.split("\n") if address]
        fetch_url = _git(root, own, *url).strip()
    except CheckError:
        addresses, fetch_url = [remote], remote  # It is an address, not a name.
    if addresses == [fetch_url]:
        refs = _git(root, env, "for-each-ref", "--format=%(refname)", fetched)
        return _address_has(root, env, own, remote, refs.split("\n"), fetched)
    lacked, edges, note = set(), set(), ""
    for address in addresses:
        tips, failed = _address_has(root, env, own, address, [], fetched)
        if failed:
            note = "  a push address did not answer, so all commits count as new to it"
        _, new, edge = _outgoing(root, env, commit, tips)
        lacked |= new
        edges |= set(edge) if new else {commit}
    return sorted(edges - lacked), note


def _address_has(
    root: Path,
    env: dict[str, str],
    own: dict[str, str],
    address: str,
    refs: list[str],
    fetched: str,
) -> tuple[list[str], str]:
    """Commits that one address has, as far as they are here, and a note when that is
    not sure. `refs`: what was last fetched from it, below `fetched`."""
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
    # With none of its branches here, only these say where the new commits begin: a tag
    # that is here can be old.
    branch_here = any(sha in here and "refs/heads/" in ref for sha, ref in tips)
    wanted = moved or ([] if branch_here else absent)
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
) -> tuple[str, set[str], list[str]]:
    """What to scan before a push, the commits in it that the remote lacks, and those
    that the remote has where they begin."""
    without = "".join(f"^{name}\n" for name in known)
    newer = ("rev-list", "--boundary", "--stdin", commit)
    lines = _git(root, env, *newer, stdin=without).split()
    new = {line for line in lines if not line.startswith("-")}
    edge = [line[1:] for line in lines if line.startswith("-")]
    if not edge:
        return commit, new, edge
    # The scanner takes one range. It can hold commits that the remote has.
    newest = ("rev-list", "--no-walk=sorted", "--max-count=1")
    return f"{_git(root, env, *newest, *edge).strip()}..{commit}", new, edge


def _before_rename(
    root: Path, env: dict[str, str], parent: str, sha: str, path: str
) -> list[str]:
    """The lines that a file of this commit has in a parent under another name."""
    renamed = ("diff-tree", "-r", "-z", "--name-status", "--diff-filter=R")
    renamed += ("--find-renames=10%", parent, sha)
    try:
        rows = _git(root, env, *renamed).split("\0")  # similarity, old, new, and so on
        old = dict(zip(rows[2::3], rows[1::3], strict=False)).get(path)
        return _git(root, env, "show", f"{parent}:{old}").split("\n") if old else []
    except CheckError:  # A shallow clone can lack the parent.
        return []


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
        except CheckError:  # This one has no such file, or under another name.
            texts.append(_before_rename(root, env, commit, sha, path))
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


def _public_value(value: str) -> str:
    """Why a value is given to every browser, or nothing."""
    found = (why for form, why in PUBLIC_VALUES.items() if re.fullmatch(form, value))
    return next(found, "")


def _verdict(variable: str, value: str) -> tuple[str, bool]:
    """Why a value of an .env file is no secret ("": it is one), and whether that is so
    whatever the scanner says: a public key by its form."""
    if WITH_PASSWORD.search(value):
        return "", False
    if why := _public_value(value):
        return why, True
    # A word such as `password` is in many pages by chance; a password has more.
    random = bool(re.search(r"[A-Za-z]", value)) and (
        len(value) >= 16 or bool(re.search(r"[\d\W_]", value))
    )
    if STRONG_NAME.search(variable):
        return ("" if random else "a word, not a random value"), False
    if re.fullmatch(GOOGLE_KEY, value):
        if not FOR_BROWSERS.search(variable):
            return "", False
        return (
            "a Google API key for the browser, public when it is limited to your web "
            "site"
        ), True
    if PUBLIC_NAME.search(variable):
        return "its name says that it is public", False
    if not SECRET_NAME.search(variable):
        return "its name does not say that it is a secret", False
    return ("" if random else "a word, not a random value"), False


def _env_secrets(root: Path) -> dict[str, tuple[str, str, bool]]:
    """The values in the .env files of the project that can be secrets: what they are,
    with name and file, why one is no secret, and whether that is so whatever the
    scanner says. A build reads these files also when Git ignores them."""
    found = {}
    for path in _files(root):
        name = path.relative_to(root).as_posix()
        if not re.fullmatch(r"\.env(\.[\w.-]+)?", path.name) or LEFT_OUT.search(name):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for variable, value in ENV_LINE.findall(text):
            value = value.strip("'\"")
            if len(value) < 8 or not (
                MAY_BE_SECRET.search(variable) or WITH_PASSWORD.search(value)
            ):
                continue
            found.setdefault(
                value, (f"{variable} of {name}", *_verdict(variable, value))
            )
    return found


def _env_leaks(root: Path, folder: Path, only: str) -> list[dict[str, Any]]:
    """Findings for the values of the .env files that are in these files, which the
    scanner can miss: it does not know the name of the variable."""
    values = _env_secrets(root)
    if not values:
        return []
    place = folder / only
    files = [place] if place.is_file() else [p for p in _files(place) if p.is_file()]
    findings = []
    for path in files:
        if not path.stat().st_size:
            continue
        with (
            path.open("rb") as data,
            mmap.mmap(data.fileno(), 0, access=mmap.ACCESS_READ) as text,
        ):
            for value, (what, why, surely) in values.items():
                if text.find(value.encode()) >= 0:
                    fingerprint = hashlib.sha256(value.encode()).hexdigest()
                    findings.append(
                        {
                            "rule_id": what,
                            "location": {"path": path.relative_to(folder).as_posix()},
                            "match": {"fingerprint": fingerprint},
                            "public": why,
                            "surely": surely,
                            "google": bool(re.fullmatch(GOOGLE_KEY, value)),
                        }
                    )
    return findings


def _artifact_path(artifact: str) -> Path:
    """The file or folder of an artifact. One with an image is named with its kind, such
    as docker-archive:FILE."""
    kind, _, path = artifact.partition(":")
    return Path(path if kind in SAVED_IMAGES else artifact)


def _layers_searched(
    tool: str, options: list[str], token: str, env: dict[str, str]
) -> None:
    """Fail unless the scan finds a token in a layer of an image: a compressed tar in a
    tar, as `docker save` writes it."""
    layer = io.BytesIO()
    with tarfile.open(fileobj=layer, mode="w:gz") as tar:
        _add(tar, "app/settings.py", f'TOKEN = "{token}"\n'.encode())
    with tempfile.TemporaryDirectory(dir=env["TMPDIR"]) as name:
        with tarfile.open(Path(name) / "image.tar", "w") as tar:
            _add(tar, f"blobs/sha256/{'0' * 64}", layer.getvalue())
        if not _leaks(tool, Path(name), None, options, env, "./image.tar"):
            raise CheckError(
                "the secret scan did not find a token in a layer of an image"
            )


def _program(folder: Path, file: str) -> str:
    """The kind of program that a file is by its first bytes: ELF, Mach-O, PE or none.
    Also of a file in a tar such as an image: image.tar!blobs/sha256/ID!usr/lib/libx.so
    is a file in a layer of image.tar."""
    outer, *inner = file.split("!")
    try:
        with ExitStack() as files:
            data: IO[bytes] | None = files.enter_context((folder / outer).open("rb"))
            for name in inner:
                if data is None:
                    break
                data = files.enter_context(tarfile.open(fileobj=data)).extractfile(name)
            head = data.read(8000) if data else b""
    except (OSError, EOFError, KeyError, tarfile.TarError):
        return ""  # The finding counts then.
    if head[:4] in PROGRAMS:
        return PROGRAMS[head[:4]]
    start = int.from_bytes(head[60:64], "little")  # of the header of a PE file
    return "PE" if head[:2] == b"MZ" and head[start : start + 4] == b"PE\0\0" else ""


def _add(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


def _artifact_leaks(
    tool: str,
    root: Path,
    artifact: str,
    options: list[str],
    accepted: set[str],
    token: str,
    env: dict[str, str],
) -> Report:
    """Secrets in what is delivered, such as a value that the build put into a page."""
    kind, path = artifact.partition(":")[0], _artifact_path(artifact)
    if not path.exists():
        said = "is no file or folder, so not searched for secrets"
        if kind in IMAGES:
            said = (
                "is not searched for secrets. Only an image in a file is: `docker save "
                "-o FILE NAME`, then --artifact docker-archive:FILE"
            )
        return Report([f"  {artifact} {said}"])
    place = path.resolve()
    # From inside a folder, as above. A build can repeat one secret in many files.
    folder, only = (place, ".") if place.is_dir() else (place.parent, f"./{place.name}")
    places: dict[str, list[str]] = {}
    # A build makes new keys for its own use, and a program contains text that looks like
    # one, so only what is surely a secret counts here, and the values of the .env files.
    options = [*options, "--confidence=high"]
    if kind in SAVED_IMAGES:
        _layers_searched(tool, options, token, env)
    scanned = _leaks(tool, folder, None, options, env, only)
    values = _env_leaks(root, folder, only)
    # A value of an .env file is named by its variable. A public key by its form is no
    # secret, also when the scanner finds it; otherwise the scanner's finding counts.
    by_value = {_fingerprint(item): item for item in values}
    found = []
    for item in scanned:
        mine = by_value.get(_fingerprint(item), {})
        if mine.get("surely"):
            item["public"] = mine["public"]
        elif mine and not mine["public"]:
            continue
        found.append(item)
    seen = {_fingerprint(item) for item in scanned}
    found += [x for x in values if not (x["public"] and _fingerprint(x) in seen)]
    # A web server gives such a file to everyone who asks for it.
    place = folder / only
    inside = [place] if place.is_file() else [p for p in _files(place) if p.is_file()]
    found += [
        {
            "rule_id": "an .env file",
            "location": {"path": path.relative_to(folder).as_posix()},
        }
        for path in inside
        if re.fullmatch(r"\.env(\.[\w.-]+)?", path.name)
        and not LEFT_OUT.search(path.name)
    ]
    left: dict[tuple[str, str], str] = {}
    google = False
    programs: dict[str, str] = {}
    for item in found:
        where = item.get("location", {})
        file = str(where.get("path", "?")).removeprefix("./")
        on_disk = folder / file
        rule = item.get("rule_id")
        line = f":{where['start_line']}" if where.get("start_line") else ""
        if item.get("public"):
            # Two keys in one line are two lines here.
            key = (f"{rule} in {file}{line}", _fingerprint(item))
            left.setdefault(key, item["public"])
            continue
        if rule == "jwt" and item.get("role") == "anon":
            continue  # Supabase gives this key to every browser.
        if rule == "jwt" and item.get("role") == "service_role":
            rule = "jwt (a Supabase service_role key: it must never reach the browser)"
        # A program that can read keys contains the lines around a key.
        if rule == "private-key":
            if file not in programs:
                programs[file] = _program(folder, file)
            if programs[file]:
                why = f"a program ({programs[file]}), which has the lines around a key"
                left.setdefault((f"{rule} in {file}", ""), why)
                continue
        if not on_disk.is_file():
            on_disk = folder / file.partition("!")[0]  # an archive
        known = _fingerprint(item)
        if not known:
            known = _git(root, env, "hash-object", "--no-filters", str(on_disk)).strip()
        places.setdefault(known, []).append(f"{rule} in {file}{line}")
        if known not in accepted:
            google |= rule == "gcp-api-key" or bool(item.get("google"))
    report = Report()
    for known in places.keys() - accepted:
        first, *others = places[known]
        more = f" and {len(others)} more places" if others else ""
        report.failures.append(
            f"secret in the artifact: {first}{more}, fingerprint {known}"
        )
    report.failures.sort()
    report.lines.append(f"Secrets in {artifact}: {len(report.failures)} found")
    report.lines += [
        f"  left out: {place}: {why}"
        for (place, _), why in list(left.items())[:LEFT_OUT_MAX]
    ]
    if len(left) > LEFT_OUT_MAX:
        report.lines.append(f"  ... {len(left) - LEFT_OUT_MAX} more left out")
    if report.failures:
        report.lines.append(
            "  Everyone who gets this artifact can read them. A secret stays on the "
            "server: take it out of what the build gets, such as a variable that begins "
            "with VITE_ or NEXT_PUBLIC_, and build again. Was it delivered before? Then "
            "also replace it where it was issued. Is it meant to be public, such as a "
            "publishable key? Then add its fingerprint to .betterleaksignore, with the "
            "reason in a comment above it. That counts for the value, also when the next "
            "build gives the file another name."
        )
    if google:
        report.lines.append(
            "  A Google key for Firebase or Maps that is limited to your web site is "
            "public: add its fingerprint with that reason. A Gemini key never belongs "
            "in the browser."
        )
    return report


def _where(item: dict[str, Any]) -> str:
    place = item.get("location", {})
    if not place.get("path"):
        return "the commit message"
    line = place.get("start_line")
    return f"{place['path']}:{line}" if line else str(place["path"])


def _left_out(item: dict[str, Any]) -> bool:
    """A finding of a generic rule, which is not sure, in a test, translation or sample.
    A saved login, such as Playwright's .auth folder, has real tokens."""
    path = str(item.get("location", {}).get("path") or "")
    return (
        str(item.get("rule_id")).startswith("generic-")
        and item.get("confidence") in ("low", "medium")
        and bool(LEFT_OUT.search(path))
        and "/.auth/" not in f"/{path}"
    )


def check_secrets(
    root: Path,
    tree: Path,
    commit: str,
    known: tuple[list[str], str],
    options: argparse.Namespace,
    scratch: Path,
    env: dict[str, str],
    uncommitted: tuple[str, ...] = (),
) -> Report:
    """`known`: commits that the remote has, and a note about them, before a push.
    `uncommitted`: the commits that stand for the files as they are, and for what is
    staged if that differs."""
    report = Report()
    revision = f"{options.since}..{commit}" if options.since else commit
    new, wanted = None, [revision]
    if options.outgoing is not None:
        wanted = [commit, *(f"^{name}" for name in known[0])]
        report.lines += [known[1]] if known[1] else []
        revision, new, _ = _outgoing(root, env, commit, known[0])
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
    accepted = _accepted(tree / ".betterleaksignore")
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
        findings = [item for item in findings if _fingerprint(item) not in accepted]
        if large:
            report.lines.append(
                f"  {large} files over {BINARY_MAX // 1_000_000} MB were searched only "
                "if they are text"
            )
    left = [item for item in findings if _left_out(item)]
    findings = [item for item in findings if not _left_out(item)]
    here, staged = 0, 0
    for item in findings:
        sha = str(item.get("attributes", {}).get("git.sha", ""))
        when = f"commit {sha[:12]}"
        if sha in uncommitted[1:]:
            when, staged = "staged with `git add`, not committed", staged + 1
        elif sha in uncommitted:
            when = "not committed"
        here += sha in uncommitted
        report.failures.append(
            f"secret: {item.get('rule_id')} in {_where(item)}, {when}, "
            f"fingerprint {_fingerprint(item)}"
        )
    if marked := sum(_marked(root, env, item) for item in findings):
        report.lines.append(
            f"  {marked} of these have a comment such as `betterleaks:allow` in their "
            "line. That does not count here."
        )
    searched = f"{commits} commits"
    if options.worktree:
        searched = f"{commits - len(uncommitted)} commits and the files as they are now"
    report.lines.insert(0, f"Secrets: {len(findings)} found in {searched}")
    if left:
        report.lines.append(
            f"  {len(left)} left out: findings of a general rule that are not sure, in "
            "tests, translations and samples"
        )
        report.lines += [
            f"  left out: {item.get('rule_id')} in {_where(item)}, fingerprint "
            f"{_fingerprint(item)}"
            for item in left[:LEFT_OUT_MAX]
        ]
        if len(left) > LEFT_OUT_MAX:
            report.lines.append(f"  ... {len(left) - LEFT_OUT_MAX} more")
    if here:
        report.lines.append(
            "  Take a secret that is not committed out of the file before you commit, "
            f"for example into a file that .gitignore names. {IF_NONE}"
        )
    if staged:
        report.lines.append(
            "  A commit takes what `git add` staged, also when the file changed since. "
            "So stage the file again with `git add <file>`, or unstage it with "
            "`git restore --staged <file>`."
        )
    if findings and new is not None:
        report.lines.append(
            "  Do not push these commits. Removing a secret in one more commit is not "
            "enough: it has to leave the commits that have it, or be replaced where it "
            f"was issued. {IF_NONE}"
        )
    elif len(findings) > here:
        report.lines.append(
            "  A secret in the history is leaked, also when a later commit removes "
            "it: replace it where it was issued, then add its fingerprint to "
            f".betterleaksignore. {IF_NONE}"
        )
    if options.artifact:
        built = _artifact_leaks(
            tool, root, options.artifact, exceptions, accepted, token, env
        )
        report.lines += built.lines
        report.failures += built.failures
    if report.failures and not options.worktree:  # `tree` has the files of the commit
        report.lines.append(
            "  An entry in .betterleaksignore counts only after you commit that file."
        )
    return report


# Packages


OF_OTHERS = {"node_modules", "vendor", ".venv"}  # folders with installed packages


def _files(tree: Path) -> Iterator[Path]:
    for folder, folders, names in os.walk(tree):
        folders[:] = sorted(set(folders) - OF_OTHERS - {".git"})
        for name in sorted(names):
            path = Path(folder) / name
            if not path.is_symlink():
                yield path


def _load(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
        is_json = path.name.endswith((".json", "composer.lock", "Pipfile.lock"))
        data = json.loads(text) if is_json else tomllib.loads(text)
    except (OSError, ValueError, RecursionError):  # also nested too deep to be read
        return {}
    return data if isinstance(data, dict) else {}


def _table(data: Any, *names: str) -> dict[str, Any]:
    for name in names:
        data = data.get(name) if isinstance(data, dict) else None
    return data if isinstance(data, dict) else {}


def _python_name(text: str) -> str:
    match = re.match(r"\s*([A-Za-z0-9][\w.-]*)", text)
    return re.sub(r"[-_.]+", "-", match.group(1)).lower() if match else ""


def _python_rows(data: dict[str, Any]) -> list[str]:
    """The requirements in [project] and [dependency-groups] of a pyproject.toml."""
    project = _table(data, "project")
    lists = [project.get("dependencies")]
    lists += _table(project, "optional-dependencies").values()
    lists += _table(data, "dependency-groups").values()
    rows = [row for rows in lists if isinstance(rows, list) for row in rows]
    return [row for row in rows if isinstance(row, str)]


def _setup_file(path: Path) -> dict[str, Any]:
    """What stands in a setup.py or setup.cfg, such as `name` and `install_requires`.
    What a program computes is left out."""
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".cfg":
        settings = configparser.RawConfigParser()
        try:
            settings.read_string(text)
        except configparser.Error:
            return {}

        def rows(value: str) -> list[str]:
            return value.split("\n" if "\n" in value else ";")

        tables = {name: dict(settings[name]) for name in settings.sections()}
        found: dict[str, Any] = tables.get("metadata", {}) | tables.get("options", {})
        if "install_requires" in found:
            found["install_requires"] = rows(found["install_requires"])
        if extras := tables.get("options.extras_require"):
            found["extras_require"] = {k: rows(v) for k, v in extras.items()}
        return found
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # about the code of the project
            module = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return {}
    nodes, found = list(ast.walk(module)), {}
    used = Counter(node.id for node in nodes if isinstance(node, ast.Name))
    given = {
        node.targets[0].id: node.value
        for node in module.body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
    }
    for call in nodes:
        if not isinstance(call, ast.Call):
            continue
        # `setup(...)` or `setuptools.setup(...)`
        if "setup" not in (getattr(call.func, x, "") for x in ("id", "attr")):
            continue
        for keyword in call.keywords:
            value = keyword.value
            # A list with a name counts when nothing else changes or uses it.
            if isinstance(value, ast.Name) and used[value.id] == 2:
                value = given.get(value.id, value)
            with suppress(ValueError, TypeError):
                found[str(keyword.arg)] = ast.literal_eval(value)
    return found


def _setup_rows(path: Path) -> list[str] | None:
    """The requirements in a setup.py or setup.cfg. None: a program computes some."""
    text = path.read_text(encoding="utf-8", errors="replace")
    found = _setup_file(path)
    rows: list[str] = []
    for name in ("install_requires", "extras_require"):
        value = found.get(name, None if re.search(rf"\b{name}\b", text) else [])
        for some in value.values() if isinstance(value, dict) else [value]:
            some = some.split("\n") if isinstance(some, str) else some
            if not isinstance(some, (list, tuple, set)):
                return None
            rows += map(str, some)
    return None if any(row.lstrip().startswith("file:") for row in rows) else rows


def _python_names(data: dict[str, Any]) -> set[str]:
    project, poetry = _table(data, "project"), _table(data, "tool", "poetry")
    names = {_python_name(row) for row in _python_rows(data)}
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
    if key in SETUP_FILES:
        rows = _setup_rows(path)
        return None if rows is None else {_python_name(row) for row in rows} - {""}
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
    elif key == "Pipfile":
        for kind in ("packages", "dev-packages"):
            for name, value in _table(data, kind).items():
                if not (
                    isinstance(value, dict) and {"path", "file", "git"} & value.keys()
                ):
                    names.add(_python_name(name))
    elif key == "Cargo.toml":
        above = (_load(folder / "Cargo.toml") for folder in path.parents)
        workspace = next((x for x in above if "workspace" in x), {})
        shared = _table(workspace, "workspace", "dependencies")
        for kind in ("dependencies", "dev-dependencies", "build-dependencies"):
            for name, value in _table(data, kind).items():
                detail = value if isinstance(value, dict) else {}
                if detail.get("workspace"):  # which can give it another name
                    detail = _table(shared, name)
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
    if part.version == "0.0.0-use.local":  # Yarn, for each package of the workspace
        return True
    name = part.name.rsplit("/", 1)[-1] if part.kind == "maven" else part.name
    versions = {v for kind, n, v in own if (kind, n) == (part.kind, name)}
    return bool(versions) and (not part.version or bool(versions & {part.version, "*"}))


def _is_requirements(path: Path) -> bool:
    folder = path.parent.name == "requirements"
    return path.suffix == ".txt" and (folder or "requirements" in path.name)


def _lists_packages(text: str) -> bool:
    """Whether a file with a name for requirements holds some, and no prose. Prose has a
    sentence, and no line with a version, a source or a condition. Any other line that
    pip cannot read is a mistake, which the check has to name."""
    rows = [re.sub(r"(^|\s)#.*", "", row).strip() for row in text.splitlines()]
    name = r"[\w.-]+(\s*\[[^]]*\])?\s*"
    version = r"\(?((===?|[<>!~]=|[<>])\s*[\w.*+!-]+[\s,]*)+\)?(;.*|--\w.*|\\)?"
    # conda writes `numpy=1.21.2=py39h20f2e39_0`, or the same in columns.
    conda = r"=.*|\d[\w.]*\s+\S*\d\S*(\s+\S+)?"
    surely = rf"{name}({version}|{conda}|--\w.*|@\s.*|;.*)|-{{1,2}}[a-zA-Z].*"
    sentence = r"(\S+\s+){3,}\S+"
    return any(re.fullmatch(surely, row) for row in rows) or not any(
        re.fullmatch(sentence, re.sub(r"[,;]\s+", ",", row)) for row in rows
    )


def make_readable(tree: Path) -> None:
    """Give the files of this copy of the project names that Syft reads."""
    for path in list(_files(tree)):
        if _is_requirements(path):
            raw = path.read_bytes()
            # PowerShell writes these, and pip reads them.
            for mark, code in BYTE_ORDER_MARKS.items():
                if raw.startswith(mark):
                    path.write_text(raw.decode(code, errors="replace"), "utf-8")
            if "requirements" not in path.name:
                path.rename(path.with_name(path.name + RENAMED))
        # npm takes this one instead of package-lock.json, which has the same form.
        if path.name == "npm-shrinkwrap.json":
            shutil.copyfile(path, path.with_name("package-lock.json"))
        # Syft reads only "packages", not those for the development.
        if path.name == "composer.lock" and (data := _load(path)).get("packages-dev"):
            data["packages"] = [*(data.get("packages") or []), *data["packages-dev"]]
            path.write_text(json.dumps(data), encoding="utf-8")
        if path.name == "Pipfile.lock" and (data := _load(path)).get("develop"):
            data["default"] = _table(data, "develop") | _table(data, "default")
            path.write_text(json.dumps(data), encoding="utf-8")


def not_checked(
    tree: Path, parts: Iterable[Part], accepted: Iterable[str]
) -> list[str]:
    """What project files ask for and no scan could check, because it was not read."""
    parts, allowed = list(parts), [Path(path) for path in accepted]
    own, found = _own_packages(tree), []
    own_names = {(kind, name) for kind, name, _ in own}
    setups = [x for x in _files(tree) if x.name in SETUP_FILES]
    own_names |= {
        ("pypi", _python_name(str(_setup_file(x).get("name") or ""))) for x in setups
    }
    for path in _files(tree):
        name = Path(str(path.relative_to(tree)).removesuffix(RENAMED))
        if any(name.is_relative_to(prefix) for prefix in allowed):
            continue
        key = path.name if path.name in LOCKS else path.suffix
        if _is_requirements(path):
            text = path.read_text(encoding="utf-8", errors="replace")
            if not _lists_packages(text):
                continue
            rows = text.replace("\\\n", " ").splitlines()
            wanted: set[str] | None = {_python_name(row) for row in rows} - {""}
            kind, folders, need = "pypi", [], "needs an exact version (`==`)"
        elif key in LOCKS:
            wanted, need = _wanted(path), f"needs {LOCKS[key]}"
            kind, folders = KINDS.get(key, "pypi"), [name.parent]
            beside = re.findall(r"[\w-]+\.[\w.]+", LOCKS[key])
            if lock := next((x for x in beside if (path.parent / x).is_file()), ""):
                need = (
                    f"not in {lock}: add them with the package manager, so that "
                    f"{lock} has them"
                )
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
        if missing and "not in requirements.txt" in need:
            setup_file = key in SETUP_FILES
            asked = _setup_rows(path) if setup_file else _python_rows(_load(path))
            # pip-compile leaves out what this system or this Python does not need.
            some = {_python_name(row) for row in asked or [] if ";" in row}
            if some & set(missing):
                lock = shlex.quote(str(name.with_name("requirements.txt")))
                this = shlex.quote(str(name))
                need = (
                    "not in requirements.txt. Is it for other systems or versions of "
                    f"Python? `uv pip compile --universal {this} -o {lock}` writes the "
                    f"packages of all; `--unlocked-ok {this}` accepts it as it is"
                )
        if missing:
            more = f" and {len(missing) - 5} more" if len(missing) > 5 else ""
            found.append(f"{name}: {', '.join(missing[:5])}{more}; {need}")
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


def _settings(path: Path) -> str:
    """The settings in a file, one in each line; of TOML and JSON with their tables."""
    if path.suffix not in {".json", ".toml"}:
        return path.read_text("utf-8", errors="replace") if path.is_file() else ""
    lines, left = [], [("", _load(path))]
    while left:
        before, table = left.pop()
        for name, value in table.items():
            if isinstance(value, dict):
                left.append((f"{before}{name}.", value))
            else:
                lines.append(f"{before}{name} = {value}")
    return "\n".join(lines)


def unguarded(
    tree: Path, parts: Iterable[Part], accepted: Iterable[str]
) -> tuple[list[str], list[str]]:
    """The settings for safe installs that are missing beside the lock files with these
    packages, and a note for each package manager that has no such setting."""
    own = _own_packages(tree)
    locks = {file for part in parts if not _is_own(part, own) for file in part.files}
    return _missing_settings(tree, map(Path, locks), accepted)


def _undecided_builds(root: Path, locks: Iterable[Path]) -> list[str]:
    """Installed packages that npm builds from their binding.gyp at `npm ci`, also with
    strict-allow-scripts, while allowScripts in package.json does not decide on them."""
    found = []
    for lock in sorted(lock for lock in locks if lock.name == "package-lock.json"):
        folder = root / lock.parent
        decided = _decided(folder / "package.json")
        for key in sorted(_table(_load(root / lock), "packages")):
            name = key.rpartition("node_modules/")[2]
            if (
                not name
                or name in decided
                or not (folder / key / "binding.gyp").is_file()
            ):
                continue
            # npm runs an install script instead, and strict-allow-scripts stops that.
            scripts = _table(_load(folder / key / "package.json"), "scripts")
            if not {"install", "preinstall"} & scripts.keys():
                shown = shlex.quote(name)
                found.append(
                    f"{lock}: {name} builds native code at `npm ci` without asking, "
                    "also with strict-allow-scripts: `npm install-scripts deny "
                    f"{shown}`, or `approve {shown}` and `npm rebuild {shown}` when it "
                    "does not work without it"
                )
    return found


def _missing_settings(
    tree: Path, locks: Iterable[Path], accepted: Iterable[str]
) -> tuple[list[str], list[str]]:
    """The settings for safe installs that these lock files lack, and notes."""
    allowed = [Path(path) for path in accepted]
    missing, notes = [], []
    for name in sorted(locks):
        if any(name.is_relative_to(prefix) for prefix in allowed):
            continue
        if OF_OTHERS & set(name.parts):
            continue
        if name.name == "yarn.lock" and "\n__metadata:" not in _settings(tree / name):
            notes.append(
                f"  {name}: Yarn 1 has no setting that keeps out versions which are only "
                "hours old; Yarn 4, npm and pnpm have one"
            )
            continue
        for file, setting, value, todo in GUARDS.get(name.name, ()):
            texts = {name.parent: _settings(tree / name.parent / file)}
            for folder in name.parents if file in ABOVE else ():
                text = _settings(tree / folder / file)
                if re.search(f"^{ABOVE[file]}", text, re.M):
                    texts[folder] = text
            line = rf"^{setting}\s*[=:]\s*[\"']?{value}"
            if not any(re.search(line, text, re.M) for text in texts.values()):
                place = next((f for f, text in texts.items() if text), name.parent)
                before = "" if place == Path() else f"{place}/"
                missing.append(f"{name}: {todo.format(before)}")
        here, elsewhere = (
            _undecided(tree, name) if name.name == "package-lock.json" else ([], [])
        )
        if here:
            missing.append(
                f"{name}: allowScripts in package.json does not decide on the install "
                f"scripts of {', '.join(here[:5])}, so `npm ci` stops. {DECIDE_SCRIPTS}"
            )
        if elsewhere:
            commands = (shlex.quote(f"allowScripts.{x}=false") for x in elsewhere)
            notes.append(
                f"  {name}: npm installs {', '.join(elsewhere[:5])} only on other "
                "systems, and `npm ci` stops there until allowScripts decides on them: "
                + ", ".join(f"`npm pkg set {x} --json`" for x in commands)
            )
    return missing, notes


def _undecided(tree: Path, lock: Path) -> tuple[list[str], list[str]]:
    """The packages of this lock file with install scripts that allowScripts in the
    package.json beside it does not name: those that npm installs here, and those only
    for other systems, such as fsevents. With ignore-scripts, none run."""
    folder = tree / lock.parent
    if re.search(r"(?m)^ignore-scripts\s*=\s*true", _settings(folder / ".npmrc")):
        return [], []
    decided = _decided(folder / "package.json")
    found: tuple[set[str], set[str]] = (set(), set())
    for key, entry in _table(_load(tree / lock), "packages").items():
        name = key.rpartition("node_modules/")[2]
        if isinstance(entry, dict) and entry.get("hasInstallScript") and name:
            found[not _installs_here(entry)].add(name)
    return sorted(found[0] - decided), sorted(found[1] - decided)


# The system and processor as npm names them, for the "os" and "cpu" of a package.
NODE_OS = {"win32": "win32", "cygwin": "win32"}.get(sys.platform, sys.platform)
NODE_OS = re.sub(r"\d+$", "", NODE_OS)  # freebsd14
CPUS = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "i386": "ia32"}
CPUS |= {"i686": "ia32", "armv7l": "arm", "armv6l": "arm", "ppc64le": "ppc64"}
NODE_CPU = CPUS.get(platform.machine().lower(), platform.machine().lower())


def _installs_here(entry: dict[str, Any]) -> bool:
    """Whether npm installs a package of the lock file on this computer."""
    for key, here in (("os", NODE_OS), ("cpu", NODE_CPU)):
        values = entry.get(key) or []
        values = [
            str(value) for value in ([values] if isinstance(values, str) else values)
        ]
        allowed = [value for value in values if not value.startswith("!")]
        if f"!{here}" in values or (allowed and here not in allowed):
            return False
    return True


def _decided(manifest: Path) -> set[str]:
    """The names in allowScripts of a package.json, without their versions."""
    return {
        "@" * key.startswith("@") + key.removeprefix("@").partition("@")[0]
        for key in _table(_load(manifest), "allowScripts")
    }


def _package_files(
    root: Path, env: dict[str, str], commit: str, known: list[str]
) -> list[str]:
    """Files that name packages, if the commits that the remote lacks change them."""
    without = "".join(f"^{name}\n" for name in known)
    changed = ("log", "--format=", "--name-only", "--no-renames", "-z")
    changed += ("--diff-merges=combined", "--stdin", commit)
    names = {Path(x) for x in _git(root, env, *changed, stdin=without).split("\0") if x}
    return sorted(
        str(path)
        for path in names
        if {path.name, path.suffix} & LOCKS.keys()
        or _is_requirements(path)
        or re.fullmatch(NAMES_PACKAGES, path.name)
    )


def _source(purl: str) -> str:
    """For a package of a Linux distribution, the source package, which the advisories
    name: openssl for libssl3. Debian names no point release there: debian-12. An rpm
    purl keeps its binary name and version: its upstream qualifier is a source-rpm
    filename, and the OSV lockfile uses the binary package."""
    kind = purl.removeprefix("pkg:").partition("/")[0]
    if kind == "rpm":
        return purl
    head, _, rest = purl.partition("?")
    if kind not in DISTRIBUTIONS or not rest or "@" not in head:
        return purl
    query, hash_mark, subpath = rest.partition("#")
    pairs = [pair.partition("=") for pair in query.split("&")]
    qualifiers = {key: value for key, _, value in pairs}
    upstream = unquote(qualifiers.pop("upstream", ""))
    qualifiers.pop("arch", None)  # The binary packages of one source can differ in it.
    distro = qualifiers.get("distro", "")
    qualifiers["distro"] = re.sub(r"^(debian-\d+)\.\d+$", r"\1", distro)
    if not distro:
        del qualifiers["distro"]
    path, _, version = head.rpartition("@")
    if upstream:
        name, _, own = upstream.partition("@")
        namespace = path.rpartition("/")[0]
        path = f"{namespace}/{quote(name, safe='')}"
        version = quote(own, safe="") if own else version
    query = "&".join(f"{key}={value}" for key, value in qualifiers.items())
    return f"{path}@{version}{'?' * bool(query)}{query}{hash_mark}{subpath}"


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


NO_FIX = "no fix yet"
MALWARE = "malware: "
# What a Linux distribution has not fixed yet, no image of it can avoid.
DISTRIBUTION_LISTS = (
    "AlmaLinux",
    "Alpine",
    "Chainguard",
    "Debian",
    "Rocky Linux",
    "Ubuntu",
    "Wolfi",
)
# The rpm namespaces of syft purls whose OSV ecosystem can be derived. Fedora has no OSV
# ecosystem, and Red Hat advisories need a repository-qualified ecosystem (such as
# Red Hat:enterprise_linux:8::baseos) that a syft purl does not carry: those purls are
# skipped instead of failing the scan.
RPM_ECOSYSTEMS = {"almalinux": "AlmaLinux", "rocky": "Rocky Linux"}


def _rpm_package(purl: str) -> dict[str, str] | None:
    """The OSV-scanner JSON package of an rpm purl, or None when OSV has no list for
    its distribution. The version gets the epoch from the purl's epoch qualifier."""
    kind, _, rest = purl.removeprefix("pkg:").partition("/")
    if kind != "rpm":
        return None
    head, _, query = rest.partition("?")
    namespace, slash, path = head.partition("/")
    if not slash or "@" not in path:
        return None
    name, _, version = path.rpartition("@")
    if not name or not version:
        return None
    qualifiers = {}
    for pair in query.partition("#")[0].split("&"):
        key, equal, value = pair.partition("=")
        if equal:
            qualifiers[key] = unquote(value)
    distro_id, _, release = qualifiers.get("distro", "").partition("-")
    ecosystem = RPM_ECOSYSTEMS.get(namespace.lower())
    if not ecosystem or distro_id.lower() != namespace.lower():
        return None
    major = release.partition(".")[0]
    if not major.isdigit():
        return None
    version = unquote(version)
    if ":" not in version and qualifiers.get("epoch"):
        version = f"{qualifiers['epoch']}:{version}"
    return {
        "name": unquote(name),
        "version": version,
        "ecosystem": f"{ecosystem}:{major}",
    }


def _write_osv(path: Path, purls: Iterable[str]) -> bool:
    """Write the rpm purls as an OSV-scanner custom JSON lockfile, when any convert."""
    packages = [
        {"package": package, "purl": purl}
        for purl in purls
        if (package := _rpm_package(purl))
    ]
    if not packages:
        return False
    payload = {
        "results": [
            {
                "source": {"path": path.name, "type": "lockfile"},
                "packages": packages,
            }
        ]
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return True


@dataclass(frozen=True)
class Vulnerability:
    severity: float | None  # None: unknown
    ids: frozenset[str]
    text: str
    old: bool  # A package of this name had it before.
    system: bool  # Its package is of a Linux distribution,
    waits: bool  # which has no fix for it yet.
    package: tuple[str, str, str] = ("", "", "")  # ecosystem, name and version
    fixes: tuple[str, ...] = ()  # versions with a fix


def _fixed_in(package: dict[str, Any], ids: list[str]) -> list[str]:
    """The versions with a fix. Only those of the package's own ecosystem count: for a
    Linux distribution that is its release, such as Debian:12."""
    own = (package["package"]["name"].lower(), package["package"]["ecosystem"].lower())
    versions = {
        event["fixed"]
        for item in package.get("vulnerabilities", [])
        if item.get("id") in ids
        for affected in item.get("affected", [])
        if (
            str(affected.get("package", {}).get("name", "")).lower(),
            str(affected.get("package", {}).get("ecosystem", "")).lower(),
        )
        == own
        for part in affected.get("ranges", [])
        if part.get("type") != "GIT"
        for event in part.get("events", [])
        if "fixed" in event
    }
    return sorted(versions)


def _control_name(purl: str) -> str:
    """The name of a planted package as the scanner gives it."""
    kind, name = _kind_and_name(purl)
    return name.rsplit("/", 1)[-1] if kind in DISTRIBUTIONS else name


def _vulnerability(package: dict[str, Any], group: dict[str, Any]) -> Vulnerability:
    """A vulnerability that the scanner found in a package, with its IDs in `group`."""
    info, ids = package["package"], group["ids"]
    score = group.get("max_severity") or ""
    severity = float(score) if re.fullmatch(r"[\d.]+", score) else None
    shown = "unknown severity" if severity is None else f"{severity}"
    fixes = _fixed_in(package, ids)
    fixed = f"fixed in {' / '.join(fixes[:4])}" if fixes else NO_FIX
    text = f"{info['name']} {info['version']} ({info['ecosystem']}): "
    if any(name.startswith("MAL-") for name in ids):
        severity = 10.0
        known = [*ids, *([fixed] if fixed != NO_FIX else [])]
        text = (
            f"{MALWARE}{text}{', '.join(known)}. Remove it. Was it installed on a "
            "computer? Then replace every secret that this computer could read"
        )
    else:
        text += f"{shown}, {', '.join(ids)}, {fixed}"
    system = info["ecosystem"].split(":")[0] in DISTRIBUTION_LISTS
    return Vulnerability(
        severity,
        frozenset({*ids, *(group.get("aliases") or [])}),
        text,
        False,
        system,
        system and fixed == NO_FIX,
        package=(info["ecosystem"], info["name"], info["version"]),
        fixes=tuple(fixes),
    )


def _lists(log: str) -> list[str]:
    """The files with the lists of vulnerabilities that a run of the scanner used."""
    return re.findall(r"Loaded .+? local db from (.+?all\.zip)", log)


def _stamp(path: str) -> Path:
    """The file with the time of the last download of this list that worked."""
    return Path(f"{path}.downloaded")


def _downloaded(path: str) -> float:
    """When this list was downloaded last. Without a stamp, the time of the file:
    osv-scanner does not write it again when the list did not change."""
    try:
        text = _stamp(path).read_text(encoding="utf-8")
        return datetime.fromisoformat(text).timestamp()
    except (OSError, ValueError):
        return Path(path).stat().st_mtime


def _osv(
    command: list[str], scratch: Path, env: dict[str, str], limit: int
) -> subprocess.CompletedProcess[str] | None:
    """The run of the vulnerability scanner, or None when it took too long."""
    try:
        return _run(command, scratch, env, timeout=limit)
    except CheckError as exc:
        if "timed out" not in str(exc):
            raise
        return None


def _vulnerabilities(
    purls: list[str],
    before: set[str],
    scratch: Path,
    env: dict[str, str],
    online: bool,
    push: bool,
) -> tuple[list[Vulnerability], str]:
    """Each known vulnerability, and a note about the list of vulnerabilities.
    `before`: the packages that were there before. A vulnerability counts as old when
    a package of the same name had it then, also in another version."""
    tool = find_tool("osv-scanner", scratch, env)
    kinds = {_kind_and_name(purl)[0] for purl in purls}
    command = [tool, "scan", "source", "--format", "json"]
    # By file: the packages in it, and whether they were there before. rpm packages go
    # into an OSV-scanner custom JSON lockfile; all other packages keep their CDX file.
    sources = {
        "packages": [purl for purl in purls if purl not in before],
        "before": [purl for purl in purls if purl in before],
        "gone": sorted(before - set(purls)),  # only for what they had
    }
    for role, wanted in sources.items():
        if wanted:
            cdx = [p for p in wanted if _kind_and_name(p)[0] != "rpm"]
            if cdx:
                path = scratch / f"{role}.cdx.json"
                _write_bom(path, cdx)
                command += ["--lockfile", str(path)]
            path = scratch / f"{role}.osv.json"
            if _write_osv(path, wanted):
                command += [f"--lockfile=osv-scanner:{path}"]
    bad = [KNOWN_BAD[kind] for kind in sorted(kinds & set(KNOWN_BAD))]
    malware = {purl for kind in kinds for purl in KNOWN_MALWARE.get(kind, ())}
    planted = [*bad, *sorted(malware)]
    cdx = [p for p in planted if _kind_and_name(p)[0] != "rpm"]
    if cdx:
        path = scratch / "planted.cdx.json"
        _write_bom(path, cdx)
        command += ["--lockfile", str(path)]
    path = scratch / "planted.osv.json"
    if _write_osv(path, planted):
        command += [f"--lockfile=osv-scanner:{path}"]
    limit, note = PUSH_SECONDS if push else TIMEOUT_SECONDS, ""
    if online:
        result = _osv(command, scratch, env, limit)
    else:
        (_cache() / "osv").mkdir(parents=True, exist_ok=True)
        command += ["--offline-vulnerabilities"]
        started = datetime.now(timezone.utc).isoformat()
        result = _osv([*command, "--download-offline-databases"], scratch, env, limit)
        if result is None or "unable to fetch OSV database" in result.stderr:
            # The network can reach the remote but not the list: the last one can do.
            kept = _osv(command, scratch, env, limit)
            used = _lists(kept.stderr) if kept else []
            if kept and kept.returncode in (0, 1) and used:
                saved = min(_downloaded(path) for path in used)
                if time.time() - saved < LIST_SECONDS:
                    result = kept
                    day = time.strftime("%Y-%m-%d %H:%M", time.localtime(saved))
                    note = (
                        f"  the list of vulnerabilities is from {day}; it could not be "
                        "updated"
                    )
        elif result.returncode in (0, 1):
            for path in _lists(result.stderr):
                _stamp(path).write_text(started, encoding="utf-8")
    if result is None:
        hint = "Repeat this with a better connection to the network"
        if push:
            hint = (
                "Run this check once without `--outgoing`: it waits longer for the list "
                "of vulnerabilities and keeps it. Then push again"
            )
        raise CheckError(
            f"the packages were not checked after {limit // 60} minutes. {hint}"
        )
    try:
        results = json.loads(result.stdout)["results"] or []
        if result.returncode not in (0, 1):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        lines = [x for x in result.stderr.splitlines() if "Neither CPE" not in x]
        text, hint = " ".join(lines), ""
        if "could not load db" in text or "unable to fetch OSV database" in text:
            text = lines[-1]
            hint = (
                ". The list of vulnerabilities could not be loaded: see that this "
                "computer reaches osv-vulnerabilities.storage.googleapis.com, then "
                "repeat this"
            )
        raise CheckError(
            f"the vulnerability check failed: {text[-600:]}{hint}"
        ) from None
    pending, proven, had = [], set(), set()
    roles = {
        f"{role}.{kind}.json": role
        for role in ("packages", "before", "gone", "planted")
        for kind in ("cdx", "osv")
    }
    for source in results:
        file = Path(source["source"]["path"]).name
        role = roles.get(file, "")
        control = role == "planted"
        for package in source["packages"]:
            info = package["package"]
            where = (info["ecosystem"], info["name"].lower())
            items = [_vulnerability(package, x) for x in package.get("groups", [])]
            if control:
                name = info["name"].lower().replace(":", "/")
                proven.add(name)
                if any(item.text.startswith(MALWARE) for item in items):
                    proven.add(f"malware {name}")
                # Its release fixed some of them. Do all look unfixed? So would others.
                if any(not item.waits for item in items):
                    proven.add(f"fixed {name}")
                continue
            if role != "packages":
                had |= {(*where, name) for item in items for name in item.ids}
            if role != "gone":
                pending += [(where, item) for item in items]
    found = [
        replace(item, old=any((*where, name) in had for name in item.ids))
        for where, item in pending
    ]
    for kind in sorted(kinds & set(KNOWN_BAD)):
        name = _control_name(KNOWN_BAD[kind])
        if name not in proven:
            raise CheckError(f"the vulnerability check missed {KNOWN_BAD[kind]}")
        if kind in DISTRIBUTIONS and f"fixed {name}" not in proven:
            raise CheckError(
                f"the vulnerability check found no fix for {KNOWN_BAD[kind]}, although "
                "its distribution has fixes: then each vulnerability of a Linux "
                "distribution would look unfixed and stop nothing"
            )
    for kind in sorted(kinds & set(KNOWN_MALWARE)):
        names = {f"malware {_kind_and_name(p)[1]}" for p in KNOWN_MALWARE[kind]}
        if not names & proven:
            raise CheckError(
                f"the vulnerability check missed known malware ({kind}): "
                + ", ".join(KNOWN_MALWARE[kind])
            )
    found.sort(key=lambda x: (x.severity is not None, -(x.severity or 0), x.text))
    return found, note


def _exceptions(tree: Path) -> tuple[dict[str, str], list[str]]:
    """Accepted vulnerability IDs with their reasons, and entries that do not count."""
    path = tree / "osv-scanner.toml"
    if not path.is_file():
        return {}, []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError):
        data = {"IgnoredVulns": None}
    entries = data.get("IgnoredVulns", [])
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise CheckError("osv-scanner.toml has no readable [[IgnoredVulns]] entries")
    accepted, unused = {}, []
    if "PackageOverrides" in data:
        unused.append(
            "  osv-scanner.toml: [[PackageOverrides]] does not count here: name each "
            "ID in an [[IgnoredVulns]] entry"
        )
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


# How to give a package that another one brings the version with a fix, by lock file.
OVERRIDES = {
    "package-lock.json": '"overrides": {{"{0}": "^{1}"}} in package.json, then `npm install`',
    "pnpm-lock.yaml": (
        '"pnpm": {{"overrides": {{"{0}": "^{1}"}}}} in package.json, then `pnpm install`'
    ),
    "yarn.lock": '"resolutions": {{"{0}": "^{1}"}} in package.json, then `yarn install`',
    "bun.lock": '"overrides": {{"{0}": "^{1}"}} in package.json, then `bun install`',
    "uv.lock": (
        'override-dependencies = ["{0}>={1}"] below `[tool.uv]` in pyproject.toml, then '
        "`uv lock`"
    ),
}


def _override(
    tree: Path, item: Vulnerability, lock_files: dict[tuple[str, str], set[str]]
) -> list[str]:
    """How to give a vulnerable package that another one brings a version with a fix."""
    kind = {"npm": "npm", "PyPI": "pypi"}.get(item.package[0])
    if not kind or not item.fixes:
        return []
    name = item.package[1].lower()
    if kind == "pypi":
        name = re.sub(r"[-_.]+", "-", name)
    asked = set()
    for path in _files(tree):
        if path.name in ("package.json", "pyproject.toml"):
            asked |= _wanted(path) or set()
    if name in asked:
        return []  # The project asks for it itself.

    def number(version: str) -> tuple[int, ...]:
        return tuple(int(x) for x in re.findall(r"\d+", version))

    newer = [v for v in item.fixes if number(v) > number(item.package[2])]
    fix = min(newer or item.fixes, key=number)
    lines = []
    for lock in sorted(lock_files.get((kind, name), ())):
        if Path(lock).name not in OVERRIDES:
            continue
        parent, chain = "another package", _brought_by(tree / lock, name)
        if chain:
            parent = chain[-1]
            if len(chain) > 1:
                parent += f" (from {' > '.join(chain[:-1])})"
        that = chain[-1] if chain else "that one"
        lines.append(
            f"  {name} comes with {parent}. Does a newer version of {that} not bring "
            f"the fix? Then add {OVERRIDES[Path(lock).name].format(name, fix)}, and "
            f"run the checks again ({lock})."
        )
    return lines


def _brought_by(lock: Path, name: str) -> list[str]:
    """The packages from one that the project asks for down to the one that brings
    this package, by package-lock.json or uv.lock; empty when they do not say."""
    data = _load(lock)
    edges: dict[str, set[str]] = {}
    if lock.name == "package-lock.json":
        for key, entry in _table(data, "packages").items():
            if not isinstance(entry, dict):
                continue
            kinds = ("dependencies", "optionalDependencies")
            kinds += ("devDependencies",) * (key == "")
            here = edges.setdefault(key.rpartition("node_modules/")[2], set())
            here.update(n for kind in kinds for n in _table(entry, kind))
    elif lock.name == "uv.lock":
        for entry in _rows(data.get("package")):
            if not isinstance(entry, dict):
                continue
            source = _table(entry, "source")
            key = "" if {"editable", "virtual"} & source.keys() else entry.get("name")
            groups = _table(entry, "dev-dependencies").values()
            rows = [*_rows(entry.get("dependencies"))]
            rows += [row for group in groups for row in _rows(group)]
            edges.setdefault(_python_name(str(key or "")), set()).update(
                _python_name(str(row.get("name", "")))
                for row in rows
                if isinstance(row, dict)
            )
    # The shortest way from the project to the package.
    paths = deque([child] for child in sorted(edges.get("", ())))
    seen: set[str] = set()
    while paths:
        path = paths.popleft()
        if path[-1] in seen:
            continue
        seen.add(path[-1])
        if name in edges.get(path[-1], ()):
            return path
        paths.extend([*path, child] for child in sorted(edges.get(path[-1], ())))
    return []


def _rows(value: Any) -> list[Any]:
    """A list from a file of others, or an empty one when it is something else."""
    return value if isinstance(value, list) else []


def _named_only(tree: Path) -> list[str]:
    """A note for each requirements file that names none, or may not name all."""
    lines = []
    for path in _files(tree):
        if not _is_requirements(path):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        name = str(path.relative_to(tree)).removesuffix(RENAMED)
        if not _lists_packages(text):
            lines.append(f"  {name}: this text lists no packages, so it was left out")
        # pip-compile and `uv export` write these into a file of all packages.
        elif "--hash" not in text and "# via" not in text:
            lines.append(
                f"  {name}: only the packages that it names were checked, not those "
                "that they bring along"
            )
    return lines


def _checked_before(
    root: Path, before: list[Path], scratch: Path, env: dict[str, str]
) -> set[str]:
    """The packages in these copies of earlier commits."""
    known = set()
    for number, folder in enumerate(before):
        make_readable(folder)
        output = scratch / f"before-{number}.cdx.json"
        own = _own_packages(folder)
        parts = make_sbom(f"dir:{folder}", root.name, "before", output, env)
        known |= {_source(p.purl) for p in parts if p.version and not _is_own(p, own)}
        known |= _pins(folder, parts)
    return known


def _pins(tree: Path, parts: Iterable[Part]) -> set[str]:
    """Exact versions that package.json and pyproject.toml files name, of packages that
    no lock file gave. So a known bad version is found without a lock file too."""
    read = {(part.kind, part.name) for part in parts if part.version}
    read |= {(kind, name) for kind, name, _ in _own_packages(tree)}
    found = set()
    for path in _files(tree):
        if path.name == "package.json":
            data = _load(path)
            for kind in ("dependencies", "devDependencies", "optionalDependencies"):
                for name, version in _table(data, kind).items():
                    exact = re.fullmatch(r"=?v?(\d+\.\d+\.\d+(-[\w.]+)?)", str(version))
                    if exact and ("npm", name.lower()) not in read:
                        found.add(f"pkg:npm/{quote(name.lower())}@{exact[1]}")
        elif path.name == "pyproject.toml":
            for row in _python_rows(_load(path)):
                exact = re.fullmatch(
                    r"\s*([\w.-]+)\s*(\[[^]]*\])?\s*==\s*([\w.+!]+)\s*", row
                )
                name = _python_name(exact[1]) if exact else ""
                if exact and ("pypi", name) not in read:
                    found.add(f"pkg:pypi/{name}@{exact[3]}")
    return found


SETUP_HINT = (
    "`python3 ~/.prime/agent/skills/delivery-pipeline/supply_chain.py setup` adds this "
    "check to the project, when the user wants it."
)


def check_packages(
    root: Path,
    tree: Path,
    commit: str,
    scratch: Path,
    env: dict[str, str],
    options: argparse.Namespace,
    before: list[Path] | None = None,
    changed: Iterable[str] = (),
    malware_only: bool = False,
) -> Report:
    """`before`: copies of the commits whose packages are known. A vulnerability then
    fails only in the others, and malware in any. `changed`: the files that a push
    changes. `malware_only`: the project does not want the vulnerability scan, so what
    it could not check is only named."""
    report, push = Report(), options.outgoing is not None
    # A project without this check gets no lines about what only this check does.
    pipeline_here = (tree / "scripts/supply_chain.py").is_file()
    make_readable(tree)
    sources = [f"dir:{tree}"]
    if options.artifact:
        kind = options.artifact.partition(":")[0]
        path = _artifact_path(options.artifact)
        if path.exists():
            # With the whole path: Syft runs in another folder.
            if kind not in SAVED_IMAGES:
                kind = "dir" if path.is_dir() else "file"
            sources.append(f"{kind}:{path.resolve()}")
        elif kind in IMAGES:
            sources.append(options.artifact)
        else:
            # Syft would look for an image of this name in public registries.
            hint = "" if kind in SAVED_IMAGES else "; write an image as docker:NAME"
            raise CheckError(f"there is no {path}{hint}")
    accepted, notes = _exceptions(tree)
    own = _own_packages(tree)
    purls: set[str] = set()
    for number, source in enumerate(sources):
        output = scratch / f"sbom-{number}.cdx.json"
        version = "not committed" if options.worktree else commit
        parts = make_sbom(source, root.name, version, output, env)
        what = "the files" if options.worktree else "the commit"
        what = "the artifact" if number else what
        kinds = Counter(kind for kind, _ in {(p.kind, p.purl) for p in parts})
        text = ", ".join(f"{count} {kind}" for kind, count in sorted(kinds.items()))
        report.lines.append(f"SBOM of {what}: {text or 'no packages'}")
        purls |= {_source(p.purl) for p in parts if p.version and not _is_own(p, own)}
        if number == 0:
            lock_files = {(p.kind, p.name): set(p.files) for p in parts}
            missing = not_checked(tree, parts, options.unlocked_ok)
            unsafe, without = unguarded(tree, parts, options.unlocked_ok)
            if options.worktree:  # what is installed here
                locks = {Path(file) for part in parts for file in part.files}
                unsafe += _undecided_builds(root, locks)
            report.lines += without + _named_only(tree)
            problems = [f"packages not checked: {line}" for line in missing]
            problems += [f"unsafe installs: {line}" for line in unsafe]
            if malware_only:
                report.lines += [f"  {x}" for x in problems]
            elif not push:
                report.failures += problems
            # Only a known bad package stops a push: a project can have no lock file,
            # and the exact versions in its project files are checked then.
            elif pipeline_here:
                report.lines += [
                    f"  the check without --outgoing stops on this: {x}"
                    for x in problems
                ]
            elif problems:
                report.lines.append(
                    "  Lock files or settings for safe installs are missing; "
                    f"{SETUP_HINT}"
                )
            purls |= _pins(tree, parts)
            if unsafe and not push and not malware_only:
                report.lines.append(
                    "  Unsafe installs: without these settings, a version gets here "
                    "before anybody can know that it is malicious, or runs its scripts."
                )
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
    known = _checked_before(root, before or [], scratch, env)
    found, note = _vulnerabilities(
        sorted(purls), known, scratch, env, options.online, push
    )
    notes += [note] if note else []
    if malware_only:
        vulnerabilities = [item for item in found if not item.text.startswith(MALWARE)]
        found = [item for item in found if item.text.startswith(MALWARE)]
        notes.append(f"  {len(vulnerabilities)} known vulnerabilities are not shown")
    blocking, others, older, waiting, used = [], [], [], [], set()
    system, hints = False, []
    for item in found:
        if match := sorted(item.ids & accepted.keys()):
            used.update(match)
            notes.append(f"  accepted: {item.text}: {accepted[match[0]]}")
        # An unknown severity may be a high one.
        elif item.severity is not None and item.severity < options.fail_on:
            others.append(item.text)
        elif item.text.startswith(MALWARE):
            blocking.append(item.text)
        elif item.waits:
            waiting.append(item.text)
        else:
            (older if item.old else blocking).append(f"vulnerable: {item.text}")
            system |= item.system and not item.old
            if not item.old:
                hints += _override(tree, item, lock_files)
    notes += [
        f"  osv-scanner.toml: {name} is no longer needed"
        for name in sorted(accepted.keys() - used)
        if not malware_only
    ]
    report.lines.append(
        f"Vulnerabilities: {len(blocking)} to fix and {len(others)} below "
        f"{options.fail_on:g} in {len(purls)} packages"
    )
    where, option = ("the remote", "--outgoing") if push else ("HEAD", "--worktree")
    if push and older and not pipeline_here:
        report.lines.append(
            f"  {len(older)} more that the remote has already. They do not stop the "
            "push."
        )
        if not any(SETUP_HINT in line for line in report.lines):
            report.lines.append(f"  {SETUP_HINT[0].upper()}{SETUP_HINT[1:]}")
        older = []
    for some, said in (
        (
            older,
            f"more that {where} has already. They do not stop this. The check "
            f"without {option} stops on them:",
        ),
        (
            waiting,
            "more in packages of a Linux distribution that has no fix for them yet. "
            "They do not stop this. A newer image takes the fix when there is one:",
        ),
    ):
        if some:
            report.lines.append(f"  {len(some)} {said}")
            report.lines += [f"    {text}" for text in some[:LINES_MAX]]
            if len(some) > LINES_MAX:
                report.lines.append(f"    ... {len(some) - LINES_MAX} more")
    unproven = {_kind_and_name(purl)[0] for purl in purls} - set(KNOWN_BAD)
    if unproven:
        kinds_text = ", ".join(sorted(unproven))
        report.lines.append(f"  not known to work for this kind: {kinds_text}")
    report.lines += [*notes, *(f"  {text}" for text in others[:LINES_MAX])]
    if len(others) > LINES_MAX:
        report.lines.append(f"  ... {len(others) - LINES_MAX} more")
    report.failures += sorted(blocking, key=lambda text: not text.startswith(MALWARE))
    if any(not text.startswith(MALWARE) for text in blocking):
        report.lines.append(
            "  Update what is vulnerable. Is there no fix, or can it not be used now? "
            "Then ask the user about an exception for that one ID: an [[IgnoredVulns]] "
            "entry with id, reason and ignoreUntil in osv-scanner.toml."
        )
    report.lines += sorted(set(hints))
    if system:
        report.lines.append(
            "  The Linux distribution of the image has these fixes: build on the newest "
            "image of its release, or update its packages in the Dockerfile, such as "
            "`apk upgrade --no-cache` or `apt-get update && apt-get upgrade -y`."
        )
    return report


def _root(env: dict[str, str]) -> Path:
    try:
        top = _git(Path.cwd(), env, "rev-parse", "--show-toplevel")
    except CheckError as exc:
        if "not a git repository" not in str(exc):
            raise
        raise CheckError(
            f"{Path.cwd()} is in no Git repository. Go to the folder of the project, or "
            "make it a repository with `git init`, then repeat this"
        ) from None
    return Path(top.rstrip("\n"))


def _commit(root: Path, env: dict[str, str], name: str) -> str:
    resolve = ("rev-parse", "--verify", "--end-of-options", f"{name}^{{commit}}")
    try:
        return _git(root, env, *resolve).strip()
    except CheckError:
        raise CheckError(
            f"this repository has no commit {name}; `git log --all --oneline` lists the "
            "commits that it has"
        ) from None


def _no_commit_yet(root: Path, env: dict[str, str]) -> bool:
    try:
        return not _git(root, env, "rev-parse", "--verify", "HEAD")
    except CheckError:
        return True


def _snapshot(
    root: Path, env: dict[str, str], folder: Path, parents: list[str]
) -> tuple[list[str], dict[str, str]]:
    """Commits with what is staged, if that differs from the last commit, and with the
    files as they are now, the last one first; and the environment in which Git finds
    them. The index is a copy and new objects go to `folder`, so nothing changes here."""

    def place(name: str) -> str:
        where = ("rev-parse", "--path-format=absolute", "--git-path", name)
        return _git(root, env, *where).rstrip("\n")

    (folder / "objects").mkdir(parents=True)
    index, copy = Path(place("index")), folder / "index"
    if index.is_file():
        # With the time stamp, which Git compares with those of the files.
        shutil.copy2(index, copy)
    # Quoted, because Git splits this list at colons.
    env = env | {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": json.dumps(
            place("objects"), ensure_ascii=False
        ),
        "GIT_OBJECT_DIRECTORY": str(folder / "objects"),
    }
    # What the user lets Git ignore everywhere is no file of this project.
    ignored = ("config", "--type=path", "--default=", "core.excludesFile")
    file = _git(root, _users_own(env), *ignored).rstrip("\n")
    options = ("-c", f"core.excludesFile={file}") if file else ()
    temporary = env | {"GIT_INDEX_FILE": str(copy)}
    options += ("-c", "core.splitIndex=false")
    author = ("-c", "user.name=check", "-c", "user.email=check@example.invalid")
    made = []
    try:
        # A plain `git commit` takes what is staged, also when the file changed since.
        staged = _git(root, temporary, *options, "write-tree").strip()
    except CheckError:
        staged = ""  # The index has a conflict; adding the files below resolves it.
    if parents:
        last = _git(root, env, "rev-parse", f"{parents[0]}^{{tree}}").strip()
    else:
        last = _git(root, env, "mktree", stdin="").strip()  # the empty tree
    if staged and staged != last:
        before = [word for parent in parents for word in ("-p", parent)]
        message = ("-m", "Staged files")
        made.append(
            _git(root, env, *author, "commit-tree", staged, *before, *message).strip()
        )
        parents = made[:]
    try:
        _git(root, temporary, *options, "add", "--all")
    except CheckError as exc:
        text = str(exc).partition(" failed: ")[2]
        raise CheckError(
            f"Git cannot read the files as they are now: {text}. Correct that, or name "
            "what is no part of the project in .gitignore, then repeat this"
        ) from None
    tree = _git(root, temporary, "write-tree").strip()
    message = ("-m", "Files that are not committed")
    before = [word for parent in parents for word in ("-p", parent)]
    made.append(
        _git(root, env, *author, "commit-tree", tree, *before, *message).strip()
    )
    return made[::-1], env


def _copy(root: Path, env: dict[str, str], commit: str, target: Path) -> None:
    """Write the files of a commit into an empty folder."""
    index = env | {"GIT_INDEX_FILE": f"{target}.index"}
    target.mkdir()
    _git(root, index, "read-tree", commit)
    _git(root, index, "checkout-index", f"--prefix={target}/", "--all")


def _declined(tree: Path, name: str) -> bool:
    """Whether a "Not wanted:" line of ENVIRONMENT.md names this check. A reason in
    parentheses does not count."""
    path = tree / "ENVIRONMENT.md"
    text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    lines = re.findall(r"(?im)^[^\w\n]*not wanted\b(.*)$", text)
    said = re.sub(r"\([^()]*\)", "", " ".join(lines))
    return bool(re.search(rf"(?i)(?<!\w){re.escape(name)}s?(?!\w| for | in )", said))


def check(options: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="prime-supply-chain-") as folder:
        scratch = Path(folder).resolve()
        env = _environment(scratch)
        root, push = _root(env), options.outgoing is not None
        parents = []
        if options.commit == "HEAD" and _no_commit_yet(root, env):
            if push:
                raise CheckError(
                    "there is no commit yet, so nothing to push: commit first"
                )
            said = "There is no commit yet, so this checks the files as they are now."
            print(said, flush=True)
            options.worktree = True
        else:
            parents = [_commit(root, env, options.commit)]
        if options.since:
            options.since = _commit(root, env, options.since)
        uncommitted: tuple[str, ...] = ()
        # The commits with the packages that are known already: none for the full check.
        before: list[str] | None = None
        if options.worktree:
            made, env = _snapshot(root, env, scratch / "now", parents)
            commit, uncommitted, before = made[0], tuple(made), parents
        else:
            commit = parents[0]
        known: tuple[list[str], str] = ([], "")
        changed: list[str] = []
        if push:
            known = _known(root, env, options.outgoing, commit)
            changed = _package_files(root, env, commit, known[0])
            before = _outgoing(root, env, commit, known[0])[2]
        tree = scratch / "tree"
        tree.mkdir()
        index = env | {"GIT_INDEX_FILE": str(scratch / "index")}
        _git(root, index, "read-tree", commit)
        files = ["--all"]
        if push and not changed:  # it needs only the exceptions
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
        # A project can decline the vulnerability scan, but not the one for malware.
        malware_only = _declined(tree, "vulnerability scan")
        if malware_only and not push:
            print(
                "ENVIRONMENT.md says Not wanted: vulnerability scan, so the packages "
                "are checked for malware only.",
                flush=True,
            )
        if changed:
            more = f" and {len(changed) - 3} more files" if len(changed) > 3 else ""
            what = "checked too"
            if malware_only:
                what = (
                    "checked for malware, not for vulnerabilities: ENVIRONMENT.md says "
                    "Not wanted: vulnerability scan"
                )
            print(
                f"These commits change {', '.join(changed[:3])}{more}, so the packages "
                f"are {what}. This can take some minutes.",
                flush=True,
            )
        copies = None
        if before is not None and (changed or not push):
            copies = [scratch / f"before-{n}" for n in range(len(before))]
            for sha, copy in zip(before, copies, strict=True):
                _copy(root, env, sha, copy)
        folders = [scratch / "secrets", scratch / "packages"]
        for path in folders:
            path.mkdir()
        with ThreadPoolExecutor(2) as pool:
            secret = (root, tree, commit, known, options, folders[0], env, uncommitted)
            jobs = [pool.submit(check_secrets, *secret)]
            if changed or not push:
                package = (root, tree, commit, folders[1], env, options, copies)
                jobs.append(
                    pool.submit(check_packages, *package, changed, malware_only)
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
        # A finding counts first: after 2, "could not look", some pushes go on.
        if broken and not failures:
            return 2
        what = "the files as they are now" if options.worktree else f"commit {commit}"
        print(f"{'NOT OK' if failures else 'OK'}: {what}")
        return 1 if failures else 0


# The form of a name in each registry.
REGISTRIES = {
    "npm": r"(@[\w.~-]+/)?[\w.~-]+",
    "pypi": r"[\w.-]+",
    "cargo": r"[\w-]+",
    "composer": r"[\w.-]+/[\w.-]+",
}
YOUNG_DAYS = 90
FEW_DOWNLOADS = 1000  # in a month
# A package that so many use is known without a link to its source.
MANY_DOWNLOADS = 100_000
OLD_DAYS = 3 * 365  # since the newest version of a package on PyPI
HOLDERS = ("npm/security-holder", "npm/deprecate-holder")
# A name one letter away from a package with this many times the downloads is a doubt.
TYPO_FACTOR = 100
# On PyPI, the module names of these packages are the names of other packages.
IMPORT_NAMES = {
    "bs4": "beautifulsoup4",
    "cv2": "opencv-python",
    "dotenv": "python-dotenv",
    "jwt": "PyJWT",
    "pil": "Pillow",
    "sklearn": "scikit-learn",
    "yaml": "PyYAML",
}


def _ask(url: str) -> dict[str, Any]:
    """The answer of a registry, empty when it does not know the package. It is asked
    once more after it says that there were too many questions."""
    request = urllib.request.Request(  # noqa: S310 - only the addresses in _facts
        url, headers={"User-Agent": "supply-chain-check"}
    )
    for again in (True, False):
        try:
            with urllib.request.urlopen(request, timeout=ASK_SECONDS) as reply:  # noqa: S310
                data = json.loads(reply.read(MAX_DOWNLOAD))
            break
        except (OSError, ValueError) as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
                if exc.code == 404:
                    return {}
                if exc.code == 429 and again:
                    wait = (
                        str(exc.headers.get("Retry-After", "")) if exc.headers else ""
                    )
                    time.sleep(min(int(wait) if wait.isdigit() else 5, ASK_SECONDS))
                    continue
            host = url.split("/")[2]
            raise CheckError(
                f"{host} did not answer: {exc}. Nothing is known about this package, so "
                "do not install it yet: look at the network connection and repeat this "
                "later"
            ) from None
    return data if isinstance(data, dict) else {}


def _downloads(url: str, names: list[str]) -> dict[str, int | None]:
    """Downloads in the last month by name, from one question for all of them. None:
    not known, which a busy counter is no reason to stop for."""
    try:
        data = _ask(f"{url}{','.join(names)}")
    except CheckError:
        return dict.fromkeys(names)
    if len(names) == 1:
        data = {names[0]: data}
    found: dict[str, int | None] = {}
    for name in names:
        entry = data.get(name)  # nothing for a package without downloads
        found[name] = entry.get("downloads", 0) if isinstance(entry, dict) else 0
    return found


@dataclass
class Facts:
    first: str  # the first release
    downloads: int | None  # in a month; None: not known
    source: str  # the address of the source, as the registry gives it
    doubts: list[str] = field(default_factory=list)


def _facts(kind: str, name: str, downloads: dict[str, int | None]) -> Facts | None:
    """What a registry says about a package, or None when it has none of this name.
    `downloads`: of npm packages, asked for before."""
    if kind == "npm":
        data = _ask(f"https://registry.npmjs.org/{quote(name, safe='@')}")
        if not data.get("versions"):
            return None
        source = data.get("repository")
        source = source.get("url") if isinstance(source, dict) else source
        if name not in downloads:
            api = "https://api.npmjs.org/downloads/point/last-month/"
            downloads |= _downloads(api, [name])
        facts = Facts(data["time"]["created"], downloads[name], source or "")
        latest = data["versions"].get(data.get("dist-tags", {}).get("latest"), {})
        if latest.get("deprecated"):
            # Its text is not shown: anybody can write it.
            facts.doubts.append(
                "npm marks its newest version as deprecated; its page on npmjs.com "
                "often names the package to take instead"
            )
        return facts
    if kind == "pypi":
        data = _ask(f"https://pypi.org/pypi/{name}/json")
        releases = data.get("releases", {}).values()
        days = [file["upload_time_iso_8601"] for files in releases for file in files]
        if not days:
            return None
        info = data["info"]
        links = info.get("project_urls") or {}
        links = [f"{name} {link}" for name, link in links.items()]
        links.sort(key=lambda text: not re.search("(?i)source|repo|git(hub|lab)", text))
        source = links[0].split()[-1] if links else info.get("home_page")
        api = f"https://pypistats.org/api/packages/{name.lower()}/recent"
        try:
            month = _ask(api).get("data", {}).get("last_month")
        except CheckError:
            month = None
        facts = Facts(
            min(days), month if isinstance(month, int) else None, source or ""
        )
        newest = datetime.now(timezone.utc) - datetime.fromisoformat(max(days))
        if newest.days > OLD_DAYS:
            facts.doubts.append(f"its newest version is {newest.days // 365} years old")
        if re.search(r"(?i)deprecated|do not use", str(info.get("summary") or "")):
            facts.doubts.append("PyPI calls it deprecated")
        if "Development Status :: 7 - Inactive" in (info.get("classifiers") or []):
            facts.doubts.append("PyPI marks it as inactive")
        if other := IMPORT_NAMES.get(name.lower()):
            facts.doubts.append(f"`import {name}` is the module of the package {other}")
        return facts
    if kind == "cargo":
        data = _ask(f"https://crates.io/api/v1/crates/{name}").get("crate")
        if not data:
            return None
        recent = data.get("recent_downloads") or 0  # in 90 days
        return Facts(data["created_at"], recent // 3, data.get("repository") or "")
    data = _ask(f"https://packagist.org/packages/{name}.json").get("package")
    if not data:
        return None
    facts = Facts(
        data["time"], data["downloads"]["monthly"], data.get("repository") or ""
    )
    if data.get("abandoned"):
        facts.doubts.append("Packagist marks it as abandoned")
    return facts


def _neighbors(name: str) -> list[str]:
    """npm names one letter away: one left out, added, changed or swapped."""
    letters, found = "abcdefghijklmnopqrstuvwxyz0123456789-", set()
    for n in range(len(name) + 1):
        start, end = name[:n], name[n:]
        found |= {start + letter + end for letter in letters}
        if end:
            found.add(start + end[1:])
            found |= {start + letter + end[1:] for letter in letters}
        if len(end) > 1:
            found.add(start + end[1] + end[0] + end[2:])
    return sorted(x for x in found - {name} if x and x[0] not in "-." and x[-1] != "-")


def _mistaken(name: str, downloads: int | None) -> str:
    """A much more used npm package whose name is one letter away, or nothing."""
    if "/" in name or downloads is None or downloads >= MANY_DOWNLOADS * 10:
        return ""
    api, names = "https://api.npmjs.org/downloads/point/last-month/", _neighbors(name)
    counts: dict[str, int | None] = {}
    for start in range(0, len(names), 128):
        counts |= _downloads(api, names[start : start + 128])
    other, most = max(counts.items(), key=lambda x: x[1] or 0, default=("", 0))
    return other if (most or 0) >= TYPO_FACTOR * max(downloads, 1) else ""


def look(options: argparse.Namespace) -> int:
    """Ask the registries about packages before their first install."""
    code = 0
    for item in options.packages:
        kind, _, name = item.partition(":")
        if not re.fullmatch(REGISTRIES.get(kind, "(?!)"), name, re.ASCII):
            raise CheckError(
                f"{item} is no KIND:NAME. Write it like npm:express, pypi:requests, "
                "cargo:serde or composer:symfony/yaml, without a version"
            )
    # The download counter of npm answers for many names at once, and only so often.
    plain = [item[4:] for item in options.packages if re.fullmatch(r"npm:[^@]+", item)]
    downloads: dict[str, int | None] = {}
    api = "https://api.npmjs.org/downloads/point/last-month/"
    for start in range(0, len(plain), 128):
        downloads |= _downloads(api, sorted(set(plain))[start : start + 128])
    for item in options.packages:
        kind, _, name = item.partition(":")
        try:
            facts = _facts(kind, name, downloads)
            if not facts:
                code = 1
                print(
                    f"NO: {item}: the public registry has no such package. Do not install "
                    "it: take the name from the documentation of the library."
                )
                continue
            age = datetime.now(timezone.utc) - datetime.fromisoformat(facts.first)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise CheckError(f"cannot read what is known about {item}: {exc}") from None
        if any(holder in facts.source for holder in HOLDERS):
            code = 1
            print(
                f"NO: {item}: npm took this package out or keeps its name, because it was "
                "malicious or could be mistaken for another. Do not install it: take the "
                "name from the documentation of the library."
            )
            continue
        downloads_now = facts.downloads
        used = f"{downloads_now} downloads in a month"
        if downloads_now is None:
            used = "downloads not known"
        # The registry shows any text there. Only an address is shown to an agent.
        link = re.search(r"[\w-]+[./][\w.~/-]{1,80}", facts.source, re.ASCII)
        doubts = [f"only {age.days} days old"] if age.days < YOUNG_DAYS else []
        if downloads_now is not None and downloads_now < FEW_DOWNLOADS:
            doubts.append(f"only {used}")
        if not link and (downloads_now or 0) < MANY_DOWNLOADS:
            doubts.append("names no repository or home page")
        doubts += facts.doubts
        if kind == "npm" and (other := _mistaken(name, downloads_now)):
            doubts.append(f"one letter away from `{other}`, which is used much more")
        if doubts:
            code = 1
            print(
                f"ASK: {item}: {', '.join(doubts)}. Compare the name with the "
                "documentation of the library, and ask the user before you install it."
            )
        else:
            where = f"from {link[0]}" if link else "names no repository"
            print(f"OK: {item}: {age.days} days old, {used}, {where}")
    return code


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


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _check_files(root: Path) -> list[str]:
    """The files of CHECKS here that hold the project's command for all checks. A helper
    of such a name does not, and this script runs on Linux and macOS, so check.ps1 only
    counts alone."""
    hook = _read(root / HOOK_FILE)
    found = [
        name
        for name in CHECKS
        if (root / name).is_file()
        and (
            name == "scripts/check"
            or re.search(rf"{re.escape(name)}(?![\w.-])", hook)
            # A command can be a list in a program: ["go", "vet"].
            or RUNS_CHECKS.search(re.sub(r"[\"',\s]+", " ", _read(root / name)))
        )
    ]
    return [name for name in found if name != "scripts/check.ps1"] or found


def _check_command(root: Path) -> tuple[str, str]:
    """The project's command for all checks, or else what is missing for it."""
    found = _check_files(root)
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


def _ours(name: str, text: str) -> bool:
    """Whether `setup --update` may replace this file: the script, or a hook exactly as
    this script or an earlier version wrote it. A hook with lines of the project stays."""
    if name.endswith(".py"):
        return True
    command = re.compile(r'(?m)^    (.+)\n\) </dev/null \|\| stop "\1 failed"$')
    template = command.sub(
        lambda _: '    CHECK\n) </dev/null || stop "CHECK failed"', text
    )
    digest = hashlib.sha256(template.encode()).hexdigest()
    return name == HOOK_FILE and (template == HOOK or digest in OLD_HOOKS)


def setup(options: argparse.Namespace) -> int:
    """Put this check into the repository. Never overwrites a different file, except an
    older version of its own with `--update`."""
    env = _environment(Path(tempfile.gettempdir()))
    root = _root(env)
    files = {"scripts/supply_chain.py": Path(__file__).read_text(encoding="utf-8")}
    if options.github or (root / WORKFLOW_FILE).exists():
        branch = _default_branch(root, env)
        files[WORKFLOW_FILE] = WORKFLOW.replace("BRANCH", branch)
    old_hook = _read(root / HOOK_FILE)
    # --update also renews a hook that runs this check, unless the project changed it.
    renew = options.update and "scripts/supply_chain.py" in old_hook
    command, missing = _check_command(root) if options.hook or renew else ("", "")
    if options.hook and missing:
        if "there is no command" in missing and (HERE / "pipeline.py").is_file():
            missing += (
                ", then repeat this. Or run `python3 ~/.prime/agent/skills/"
                "delivery-pipeline/pipeline.py setup`: it writes scripts/check, this "
                "hook and the settings of the project"
            )
        else:
            missing += ", then repeat this"
        print(f"nothing written: {missing}")
        return 1
    hint = ""
    if command:
        files[HOOK_FILE] = HOOK.replace("CHECK", command)
        rules, hint = _for_clones(root, env)
        files |= rules
    code, written = 0, False
    script, *others = files
    for name, content in files.items():
        path = root / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise CheckError(f"{name} is not a normal file")
        text = _read(path) if path.is_file() else None
        # Git leaves out a hook that is not executable.
        if text == content and (name != HOOK_FILE or os.access(path, os.X_OK)):
            print(f"unchanged: {name}")
        elif text not in (None, content) and not (options.update and _ours(name, text)):
            if name == HOOK_FILE and not options.hook:
                print(
                    f"kept: {name} has lines of this project. It works with this "
                    "version as it is."
                )
                continue
            how = "compare it with this version yourself"
            if name == HOOK_FILE:
                how = "to get this version, remove yours and repeat this"
            if name.endswith(".py"):
                how = "for an older copy of this check, run `setup --update`"
            if name.endswith(".gitattributes"):
                how = f"add the line `{content.strip()}` to it"
            print(f"kept: {name} already exists and is different; {how}")
            code = 1
        elif not path.parent.resolve().is_relative_to(root.resolve()):
            print(
                f"not written: {name}: a link leads out of this repository there. Put "
                "a folder of the repository in the place of the link, then repeat this"
            )
            code = 1
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            if name == HOOK_FILE:
                path.chmod(0o755)
            print(f"written: {name}")
            written = True
        if name == script and code and others and "--outgoing" not in (text or ""):
            print(f"not written: {', '.join(others)}, which would run {script}")
            if text is not None:
                print(
                    "Is it a script of your own? Give it another name, then repeat this"
                )
            return code
    if options.github:
        print(
            "The workflow runs on GitHub only where the user wants hosted CI: unless "
            "ENVIRONMENT.md says `Wanted: hosted CI`, add that line. It replaces a line "
            "`Not wanted: hosted CI`; then `gh workflow enable <file>` switches on again "
            "the workflows that were switched off."
        )
    if not written:
        return code
    if options.no_next:
        print(hint.strip()) if hint else None
        return code
    hook = (
        "In the pre-push hook of this repository, use `python3 scripts/supply_chain.py "
        "--commit <pushed commit> --outgoing <remote>`, which looks for secrets and for "
        "bad packages that the push brings in. "
    )
    if "--outgoing" in old_hook:
        hook = hint and f"{hint.strip()} "
    elif HOOK_FILE in files:
        hook = (
            f"Each clone, also this one, turns the hook on with `{HOOK_ON}`; write that "
            f"into ENVIRONMENT.md as `Once after cloning: {HOOK_ON}`.{hint} "
        )
    print(
        "Next: leave scripts/supply_chain.py out of the formatter, linter and type "
        "checker of the project (ruff: `extend-exclude`), so that `setup --update` can "
        "replace it. These files belong to the project. "
        f"{hook}Run the full check when dependencies change, and let the command that "
        "releases or deploys run it first and stop when it fails."
    )
    locks = [path.relative_to(root) for path in _files(root) if path.name in GUARDS]
    settings = _missing_settings(root, locks, [])[0]
    if settings and not _declined(root, "vulnerability scan"):
        print(
            "This version also checks the settings for safe installs. Correct these:\n"
            + "\n".join(f"  {line}" for line in settings)
        )
    place = "" if Path.cwd() == root else f" in '{root}'"
    print(
        f"Then run `python3 scripts/supply_chain.py --worktree`{place}, which checks the "
        "files as they are now."
    )
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n")[0],
        epilog=(
            "A vulnerability in a package of a Linux distribution that has no fix for "
            "it yet is listed but does not stop. When the list of vulnerabilities "
            "cannot be downloaded, the list of the last download that worked is used "
            f"if it is up to {LIST_SECONDS // 86400} days old. Exit code: 0 nothing "
            "found, 1 something to fix, 2 could not run."
        ),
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
        help=f"Also write {HOOK_FILE}: the check with --outgoing and scripts/check --full",
    )
    # For pipeline.py, which gives the steps after it in its own list.
    into.add_argument("--no-next", action="store_true", help=argparse.SUPPRESS)
    ask = sub.add_parser("look", help="Ask about packages before their first install")
    ask.add_argument(
        "packages",
        nargs="+",
        metavar="KIND:NAME",
        help="KIND is npm, pypi, cargo or composer. Only that registry is asked",
    )
    parser.add_argument("--commit", default="HEAD", help="What to check (HEAD)")
    part = parser.add_mutually_exclusive_group()
    part.add_argument("--since", help="Look for secrets only in the commits after it")
    part.add_argument(
        "--outgoing",
        metavar="REMOTE",
        help="Look for secrets in the commits that this remote does not have, and check "
        "the packages if these commits change a file that names packages. A "
        "vulnerability fails only in a version that the remote does not have yet",
    )
    parser.add_argument(
        "--worktree",
        action="store_true",
        help="Check the files as they are now, committed or not, and the history. A "
        "vulnerability fails only in a package version that HEAD does not have",
    )
    parser.add_argument("--sbom", type=Path, help="Write the CycloneDX SBOM here")
    parser.add_argument(
        "--artifact",
        help="Also check this file, folder or image: docker:NAME, or docker-archive:FILE "
        "that `docker save -o FILE NAME` wrote. A file or folder, such as a built web "
        "page, is also searched for secrets, and so are the layers of an image in a file",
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
        help="Accept a file or folder, such as samples, without exact versions and "
        "without the settings for safe installs; repeatable",
    )
    options = parser.parse_args(argv)
    if options.worktree and (options.commit != "HEAD" or options.outgoing is not None):
        parser.error(
            "--worktree is about the files here; --commit and --outgoing are not"
        )
    try:
        return {"setup": setup, "look": look}.get(options.command, check)(options)
    except (CheckError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
