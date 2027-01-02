#!/usr/bin/env python3
# The files that this script writes into a project are under the MIT License, whose text is
# in supply_chain.py beside it. This script itself is under the license of this setup.
"""Write the pipeline of a project, and prove that its checks stop a mistake.

    python3 ~/.prime/agent/skills/delivery-pipeline/pipeline.py setup
    python3 ~/.prime/agent/skills/delivery-pipeline/pipeline.py prove

`setup` writes what the project does not have: scripts/check with the checks for its
languages, strict settings for their tools, settings that keep brand-new packages out,
scripts/check_text.py for trailing whitespace and broken links in any project, and what
`supply_chain.py setup --hook` adds. A linter, formatter, type checker or test
runner that is there already stays. It never changes a file that exists, but says what to
add to it; only a pyproject.toml without settings for these tools gets them at its end. It
installs nothing: it prints what is left to do. `--language Python` adds a language that
has no file here yet. `setup --update` only replaces a scripts/check that an older
version of this setup wrote, and keeps its table.

`prove` runs the check in a copy of the project. Then it plants one typical mistake at a
time in a new file of that copy, such as a wrong type or a failing test, and expects the
check to fail. The mistakes that .prime/agent/mistakes.json declares, such as a product
bug, follow: a new file or one replacement in a file, each stopped only when the check
that it names fails, and no other. The project itself does not change, and containers that the check starts
with docker compose have names of their own. A database outside the project, such as one
that .env names by its address, is used by each run.

Both leave out what the user does not want: a line `Not wanted: <name>` in ENVIRONMENT.md.

Python 3.11 or later, standard library only, Linux and macOS.

Exit code of `prove`: 0 every mistake was stopped, 1 one got through or the check fails
without a mistake, 2 it could not run. `setup`: 0, or 2 when it could not run.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import io
import json
import os
import re
import runpy
import secrets
import shlex
import shutil
import signal
import string
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Generator
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import Any

HERE = Path(__file__).resolve().parent
SCAN = runpy.run_path(str(HERE.parent / "agentic-code-qa" / "repo_scan.py"))
CHAIN = runpy.run_path(str(HERE / "supply_chain.py"))
LANGUAGE_OF, TEST_DIRS = SCAN["LANGUAGE_OF"], SCAN["TEST_DIRS"]
SKILLS = "~/.prime/agent/skills"
GUIDE = "~/.prime/agent/ENGINEERING.md"
JS, PYTHON, GO, RUST = "JavaScript/TypeScript", "Python", "Go", "Rust"
POWERSHELL, DOCKER, DOTNET, BLOOD = "PowerShell", "Dockerfile", ".NET", "Blood"
MARKDOWN = "Markdown"  # no language of the scan: its checks are those of any text
# Tests by what is in a file, for languages whose test files have no fixed names.
TEST_CODE = {".cs": SCAN["DOTNET_TEST_RE"], ".blood": SCAN["BLOOD_TEST_RE"]}
TOP = PurePosixPath(".")
CHECK_FILE = "scripts/check"
CHECK = r'''#!/usr/bin/env python3
"""All checks of this project; --full adds the slow ones.

Ends with 0 only when every check passed: now, or before with exactly these files and
tools. This file belongs to the project: change the table when its tools change, and leave
no check out to get a green result. Each check that passed is remembered for a day, so
only the others run, and the slow ones wait until the fast ones pass; --again repeats all.
"""

import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from datetime import datetime
from fnmatch import fnmatch
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# FAST checks always run. Only with --full, FULL ones follow, and then LAST ones, such as
# browser tests that need the finished build.
FAST, FULL, LAST = "fast", "full", "last"
# Name, command (no shell reads it), when it runs, and its folder if it is not the root.
# A word such as {*.sh,*.bash} stands for the files of these names that Git knows, also
# new ones; !name leaves some out. A check without such files has nothing to do.
CHECKS = [
@CHECKS@]
INSTALL = "@INSTALL@"  # gets the tools of the table
SILENT = ("gofmt -l",)  # these only print something when they find a mistake
COLORS = r"\x1b(?:\[[0-9;]*m|\]8;.*?(?:\x07|\x1b\\))"  # and links
FILES_RE = re.compile(r"\{([^{}\s]+)\}")
# In the Git directory: when each check passed, by all that it can depend on. What nobody
# sees here, such as a database or a tool outside the lock files, can change, so a pass
# counts for a day.
PASSED, VALID = "prime-agent-check-passed.json", 24 * 3600
# What belongs to it, besides the files that Git knows: ignored settings of this computer
# and generated code, what is installed for the project, the programs, and variables that
# steer them.
LOCAL = (".env*", ".dev.vars*", "*.local", "*.local.*", "local_settings*", "*.gen.*")
LOCAL += ("*.generated.*",)
GENERATED = ("gen", "*generated*")  # folders
INSTALLED = (
    "node_modules/.package-lock.json",
    "node_modules/.pnpm/lock.yaml",
    "node_modules/.yarn-state.yml",
    "node_modules/.yarn-integrity",
    ".venv/pyvenv.cfg",
)
PACKAGES = ("node_modules/*/package.json", "node_modules/@*/*/package.json")
RUNTIMES = ("node", "python3", "go", "cargo", "dotnet", "java", "pwsh")
SWITCHES = ("mise", "volta-shim", "rustup")  # programs that start the chosen version
# Commands that look only at what Git has: `git add` or a commit changes their result.
KNOWN_ONLY = re.compile(r"check_text\.py whitespace|^git |pre-commit|lint-staged")
VARIABLES = re.compile(
    r"(?:GO|CGO_|RUST|CARGO_|DOTNET_|NODE_|PYTEST_|VITEST|JEST_|UV_|LC_|LANG|TZ$)"
    r"|DJANGO_|PYTHON(?!DONTWRITE|UNBUFFERED|PYCACHE)|.*_(?:URL|DSN|SETTINGS)$"
    r"|(?!VIRTUAL_).*_ENV$"
)
LARGE = 20_000_000  # bytes; of a larger file the size and the times count
# What a run of the check through a contract writes; it does not change what is checked.
CONTRACTS = ".prime/agent/contracts/"
# What Prime Agent installed from elsewhere, with the hash of each file.
RECORD = ".prime/agent/project-sources.json"
SKILLS, LICENSES = ".prime/agent/skills/", ".prime/agent/licenses/"
# The folders of Windows that WSL adds to PATH. Their tools see other files and can be
# logged in to live accounts, so no check runs them.
WINDOWS_RE = re.compile(r"/mnt/[a-z](?:/|$)")


def own_path():
    """PATH without the folders of Windows, on WSL."""
    folders = os.environ.get("PATH", os.defpath).split(os.pathsep)
    if "microsoft" in platform.release().lower():
        folders = [folder for folder in folders if not WINDOWS_RE.match(folder)]
    return os.pathsep.join(folders)


def git(folder, *args, **variables):
    """What a Git command prints, or None when it fails."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        done = subprocess.run(
            ["git", *args],
            cwd=folder,
            env={**env, **variables},
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",  # a file name can have any bytes
            check=False,
        )
    except OSError:  # this computer has no Git
        return None
    return done.stdout.rstrip("\n") if done.returncode == 0 else None


def installed():
    """The files of skills from elsewhere, and their licenses, that nobody changed. The
    project does not correct them either."""
    try:
        record = json.loads((ROOT / RECORD).read_text(encoding="utf-8"))["files"]
        places = (SKILLS, LICENSES)
        known = {n: r["sha256"] for n, r in record.items() if n.startswith(places)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return set()  # there are none
    same = set()
    for name, sha256 in known.items():
        path = ROOT / name
        with suppress(OSError, ValueError):
            # With `..` or a link in its name, it is another file of the project.
            if path.is_file() and path.resolve() == path:
                # Git can write the line ends of Windows.
                data = path.read_bytes().replace(b"\r\n", b"\n")
                if hashlib.sha256(data).hexdigest() == sha256:
                    same.add(name)
    return same


def files(folder, patterns, foreign=None):
    """The files below a folder whose names fit the patterns."""
    listed = git(folder, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if listed is None:  # no Git here: the files outside hidden folders and packages
        names, packages = [], ("node_modules", "venv")
        for place, folders, found in os.walk(folder):
            folders[:] = [f for f in folders if f[0] != "." and f not in packages]
            names += [os.path.relpath(os.path.join(place, n), folder) for n in found]
        listed = "\0".join(names)
    wanted = [p for p in patterns if not p.startswith("!")]
    unwanted = [p[1:] for p in patterns if p.startswith("!")]
    foreign = {ROOT / name for name in (installed() if foreign is None else foreign)}
    found = []
    for name in filter(None, listed.split("\0")):
        base = os.path.basename(name)
        if (
            any(fnmatch(base, p) for p in wanted)
            and not any(fnmatch(base, p) for p in unwanted)
            and os.path.isfile(os.path.join(folder, name))
            and folder / name not in foreign
        ):
            found.append(name)
    return sorted(found)


def expand(command, folder):
    """The words of a command with the files of each {...}; None when there are none."""
    words = []
    for word in shlex.split(command):
        found = FILES_RE.fullmatch(word)
        if not found:
            words.append(word)
            continue
        names = files(ROOT / folder, found[1].split(","))
        if not names:
            return None
        words += names
    if folder in ("", ".") and re.search(r"(?:^|[\s/])ruff (?:check|format)\b", command):
        # Each as a pattern, where a sign such as [ would mean something else.
        for name in sorted(not_for_ruff()):
            words += ["--extend-exclude", re.sub(r"[^\w./-]", "?", name)]
    return words


def not_for_ruff():
    """The installed files, or the whole folder of a skill that has no other ones: there
    Ruff would also read settings, and faulty ones stop it."""
    foreign = installed()
    same = {n: "/".join(n.split("/")[:4]) for n in foreign if n.startswith(SKILLS)}
    folders = set(same.values()) - set(same)
    whole = {folder for folder in folders if not files(ROOT / folder, ["*"], foreign)}
    kinds = (".py", ".pyi", ".ipynb")
    return whole | {n for n, f in same.items() if f not in whole and n.endswith(kinds)}


def places(folder):
    """PATH with the tools of the project first."""
    bins = ("node_modules/.bin", ".venv/bin")
    own = [str(base / place) for base in (ROOT / folder, ROOT) for place in bins]
    return os.pathsep.join([*own, os.environ.get("PATH", os.defpath)])


def start(words, folder, output):
    """Start a check with the tools of the project; None when its tool is missing."""
    path = places(folder)
    if not shutil.which(words[0], path=path):
        return None
    # With CI, test runners do not wait for changes and refuse a focused test.
    env = {**os.environ, "PATH": path, "CI": "1"}
    none, both = subprocess.DEVNULL, subprocess.STDOUT
    with suppress(FileNotFoundError):  # a .venv that was moved, without its Python
        return subprocess.Popen(
            words, cwd=ROOT / folder, env=env, stdin=none, stdout=output, stderr=both
        )
    return None


def run(checks):
    """Run these checks side by side and return those that passed."""
    started, passed = [], []
    try:
        for check in checks:
            _, command, _, *folder = check
            output = tempfile.TemporaryFile()
            words = expand(command, "".join(folder))
            process = start(words, "".join(folder), output) if words else None
            started.append((check, words, process, output))
        for check, words, process, output in started:
            name, command = check[:2]
            if words is None:
                print(f"ok      {name}: no files for it", flush=True)
                passed.append(check)
                continue
            code = process.wait() if process else None
            output.seek(0)
            text = output.read().decode(errors="replace").strip()
            text = re.sub(COLORS, "", text)
            if process is None:
                text = f"{words[0]} is not installed. Run `{INSTALL}`; "
                text += "ENVIRONMENT.md names the tools of the computer."
            if code == 0 and not (text and command.startswith(SILENT)):
                print(f"ok      {name}", flush=True)
                passed.append(check)
            else:
                print(f"FAILED  {name}: {command}\n{text}\n", flush=True)
    finally:
        for _, _, process, _ in started:
            if process and process.poll() is None:
                process.terminate()
    return passed


def version(path, seen):
    """What tells this version of a file from another one: its mode and its bytes. `seen`
    spares a second look at a file that nobody touched since the first one."""
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return ""
    times = (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
    if stat.S_ISLNK(info.st_mode):
        there = version(os.path.realpath(path), seen) if os.path.isfile(path) else ""
        return f"{os.readlink(path)} {there}"
    if not stat.S_ISREG(info.st_mode):
        return "no file"
    if seen.get(path, ("",))[0] != times:
        data = repr(times).encode()
        with suppress(PermissionError):  # no check can read it either
            if info.st_size <= LARGE:
                data = Path(path).read_bytes()
        seen[path] = times, hashlib.sha256(data).hexdigest()
    return f"{info.st_mode:o} {seen[path][1]}"


def names(folder):
    """The files of a repository as they are here, also new ones, those of repositories
    inside it, and its LOCAL settings; None when this is no repository."""
    known = git(folder, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    ignored = ("--others", "--ignored", "--exclude-standard", "--directory")
    hidden = git(folder, "ls-files", "-z", *ignored)
    if known is None or hidden is None:
        return None
    found = {name.rstrip("/") for name in known.split("\0") if name}
    for name in filter(None, hidden.split("\0")):
        base = os.path.basename(name.rstrip("/"))
        if name[-1] != "/" and any(fnmatch(base, pattern) for pattern in LOCAL):
            found.add(name)
        elif name[-1] == "/" and any(fnmatch(base, pattern) for pattern in GENERATED):
            for place, _, inside in os.walk(os.path.join(folder, name)):
                found |= {os.path.relpath(os.path.join(place, n), folder) for n in inside}
    for name in list(found):
        inner = os.path.join(folder, name)
        if os.path.lexists(os.path.join(inner, ".git")) and not os.path.islink(inner):
            found |= {os.path.join(name, more) for more in names(inner) or ()}
    return found


def told(name, place, folder):
    """What a program says about its version, when the one in PATH only starts the chosen
    one, as those of mise, pyenv or rustup do. "" for any other one."""
    real, script = os.path.basename(os.path.realpath(place)), False
    with suppress(PermissionError), open(place, "rb") as file:
        script = file.read(2) == b"#!"
    if name not in RUNTIMES:
        switch = real in SWITCHES
    else:
        switch = script or name == "cargo" or not real.startswith(name)
    if not switch:
        return ""
    ask = {"go": "version", "java": "-version"}.get(name, "--version")
    env = {**os.environ, "PATH": places(folder)}
    env |= {"MISE_AUTO_INSTALL": "0", "RUSTUP_AUTO_INSTALL": "0"}  # only ask
    none, both = subprocess.DEVNULL, subprocess.STDOUT
    streams = {"stdin": none, "stdout": subprocess.PIPE, "stderr": both}
    done = subprocess.run([place, ask], cwd=ROOT / folder, env=env, timeout=20, **streams)
    # Without the chosen version the text can be another one each time.
    return "missing" if done.returncode else done.stdout.decode(errors="replace")


def programs(names, folder, seen):
    """These programs as they are for the checks in a folder."""
    found = []
    for name in names:
        if place := shutil.which(name, path=places(folder)):
            info = os.stat(place)
            found += [name, os.path.realpath(place), info.st_size, info.st_mtime_ns]
            if (folder, name) not in seen:  # once in a run: it takes time
                seen[folder, name] = told(name, place, folder)
            found.append(seen[folder, name])
    return found


def packages(folder, seen):
    """What is installed for the checks in a folder."""
    found = []
    for base in {ROOT / folder: 0, ROOT: 0}:
        several = sorted(str(p) for pattern in PACKAGES for p in base.glob(pattern))
        one = [str(base / name) for name in INSTALLED]
        found.append([[name, version(name, seen)] for name in one + several])
        found.append(sorted(p.name for p in base.glob(".venv/lib/*/*/*.dist-info")))
    return found


def digest(data):
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def keys(checks, seen):
    """For each check a hash of all that it can depend on; none outside Git, or when a
    file cannot be read. Any check can read any file, so every file counts."""
    try:
        listed = names(ROOT)
        if listed is None:
            return {}
        here = sorted(n for n in listed if not n.startswith(CONTRACTS))
        known = {name: version(str(ROOT / name), seen) for name in here}
        # Without those that are gone, so that `git add` of a deletion changes nothing.
        seen[""] = {name: text for name, text in known.items() if text}
        steers = sorted(v for v in os.environ.items() if VARIABLES.match(v[0]))
        every = digest([sys.platform, seen[""], steers])
        found, there = {}, {}
        for check in checks:
            folder = "".join(check[3:])
            if folder not in there:
                there[folder] = packages(folder, seen) + programs(RUNTIMES, folder, seen)
            words = expand(check[1], folder)  # None when it has no files
            own = programs(words[:1], folder, seen) if words else []
            added = None
            if KNOWN_ONLY.search(check[1]):
                added = [git(ROOT, "ls-files", "-z")]
                if not re.search(r"check_text\.py|--all-files", check[1]):
                    added += [git(ROOT, "ls-files", "-sz"), git(ROOT, "rev-parse", "HEAD")]
            found[check] = digest([every, folder, words, own, added, there[folder]])
        return found
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"note    nothing is remembered: {exc}")
        return {}


def passes():
    """The file of the passes, and those of them that still count."""
    path = ROOT / git(ROOT, "rev-parse", "--git-path", PASSED)
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))["checks"]
        now = time.time()
        return path, {k: v for k, v in stored.items() if 0 <= now - v < VALID}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return path, {}  # none yet, or damaged: nothing has passed


def remember(ran, passed, before, seen):
    """Keep what passed, and forget what failed. A pass counts for the files of its start,
    and only when they are still the same: a check can change them, and so can you."""
    old = seen.get("", {})
    after = keys(ran, seen)
    new = seen.get("", {})
    if changed := sorted(n for n in {*old, *new} if old.get(n) != new.get(n)):
        more = ", ..." if len(changed) > 3 else ""
        print(f"note    not remembered, {', '.join(changed[:3])}{more} changed meanwhile")
    path, valid = passes()  # again, because another run can have written it
    for check in ran:
        if check not in passed:
            valid.pop(before.get(check), None)
        elif check in before and after.get(check) == before[check]:
            valid[before[check]] = time.time()
    with suppress(OSError):  # then the next run repeats them
        part = path.with_name(f"{path.name}.{os.getpid()}")
        part.write_text(json.dumps({"checks": valid}) + "\n", encoding="utf-8")
        part.replace(path)


def main(options):
    if set(options) - {"--full", "--again"} or len(options) != len(set(options)):
        print("usage: scripts/check [--full] [--again]", file=sys.stderr)
        return 2
    os.environ["PATH"] = own_path()
    levels = (FAST, FULL, LAST) if "--full" in options else (FAST,)
    chosen = [[check for check in CHECKS if check[2] == level] for level in levels]
    if not chosen[0]:
        print("FAILED  the table in scripts/check has no fast check: add one")
        return 1
    # The copies of `pipeline.py prove` have planted mistakes and remember nothing.
    memory = os.environ.get("PRIME_CHECK_NO_MEMORY") != "1"
    seen, every = {}, sum(chosen, [])
    before = keys(every, seen) if memory else {}
    valid = passes()[1] if before and "--again" not in options else {}
    when = {check: valid[key] for check, key in before.items() if key in valid}
    if len(when) == len(every):
        first = datetime.fromtimestamp(min(when.values())).isoformat(" ", "minutes")
        print(f"passed before for exactly these files at {first}; --again repeats it")
        return 0
    if any(check not in when for checks in chosen[2:] for check in checks):
        # They need what the slow ones write, such as a build, and from these files.
        when = {check: then for check, then in when.items() if check[2] != FULL}
    failed = False
    for checks in chosen:
        ran = [check for check in checks if check not in when]
        if failed and before and ran:  # a correction would repeat them anyway
            left = ", ".join(check[0] for check in ran)
            print(f"waits   {left}: correct what failed above first")
            continue
        if old := ", ".join(check[0] for check in checks if check in when):
            print(f"ok      {old}: passed before with exactly these files", flush=True)
        passed = run(ran)
        failed = failed or len(passed) < len(ran)
        if before and ran:
            remember(ran, passed, before, seen)
    now = keys(list(when), seen) if when else {}
    if again := [check for check in when if now.get(check) != before[check]]:
        print("A check changed files, so these run now:")
        passed = run(again)
        failed = failed or len(passed) < len(again)
        remember(again, passed, now, seen)
    return int(failed)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    with suppress(AttributeError, OSError):
        sys.stdout.reconfigure(errors="backslashreplace")  # a name can have any bytes
        os.nice(5)  # so that you can work on beside it
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)
'''

TEXT_CHECK = SCAN["TEXT_CHECK"]  # beside it, for every project
MISTAKES = SCAN["MISTAKES"]  # what the project declares for `prove`
TEXT = r'''#!/usr/bin/env python3
"""Checks of the text in a project of any language.

    python3 scripts/check_text.py whitespace
    python3 scripts/check_text.py links

`whitespace` names spaces at the end of a line and blank lines at the end of a file, in the
files that Git knows, as `git diff --check` sees them. A file that keeps them gets
`<path> -whitespace` in .gitattributes. In Markdown, a line break is a backslash at the end
of the line, not two spaces.

`links` names each relative link in a Markdown file whose file is not there. A link that
stays as it is gets `<!-- link-check: ignore -->` in its line.

In a folder without Git, both look at every file outside of hidden folders, packages,
builds, and what .gitignore names as `<folder>/`.

This file belongs to the project. It needs Python 3.11 or later, and Git in a repository.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
# Other people's files and translations, which the project does not write itself.
FOREIGN = {"vendor", "node_modules", "third_party", "i18n", "locales", "locale"}
# What Prime Agent installed from elsewhere, with the hash of each file.
RECORD = ".prime/agent/project-sources.json"
SKILLS, LICENSES = ".prime/agent/skills/", ".prime/agent/licenses/"
IGNORE = "<!-- link-check: ignore -->"
LINK_RE = re.compile(r"\[[^\]]*\]\(\s*(<[^>\n]*>|[^)\s]+)[^)]*\)")
# Not footnotes, [^1]: text.
REFERENCE_RE = re.compile(r"^ {0,3}\[(?!\^)[^\]]+\]:\s*(<[^>\n]*>|\S+)")
INDENTED_RE = re.compile(r"(?: {4}|\t)")
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
CODE_RE = re.compile(r"(`+).*?\1")
# A folder in no repository. One that Git cannot read still has to fail.
WITHOUT_GIT = not any(os.path.exists(p / ".git") for p in (ROOT, *ROOT.parents))
MADE = {"node_modules", "venv", "vendor", "dist", "build", "target", "__pycache__"}


def git(*args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",  # a name or a line can have any bytes
        check=False,
    )


def installed() -> set[str]:
    """The files of skills from elsewhere, and their licenses, that nobody changed. The
    project does not correct them either."""
    try:
        record = json.loads((ROOT / RECORD).read_text(encoding="utf-8"))["files"]
        places = (SKILLS, LICENSES)
        known = {n: r["sha256"] for n, r in record.items() if n.startswith(places)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return set()  # there are none
    same = set()
    for name, sha256 in known.items():
        path = ROOT / name
        with suppress(OSError, ValueError):
            # With `..` or a link in its name, it is another file of the project.
            if path.is_file() and path.resolve() == path:
                # Git can write the line ends of Windows.
                data = path.read_bytes().replace(b"\r\n", b"\n")
                if hashlib.sha256(data).hexdigest() == sha256:
                    same.add(name)
    return same


def say(text: str) -> None:
    """Print a text that can have the name or the line of a file with any bytes."""
    print(text.encode("utf-8", "backslashreplace").decode())


def lines_of(name: str) -> list[str]:
    path = ROOT / name
    text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    return [line.strip() for line in text.splitlines()]


def files_without_git() -> list[str]:
    """The files outside of hidden folders, packages, builds and the folders in
    .gitignore."""
    left_out = set(MADE)
    for line in lines_of(".gitignore"):
        if line.endswith("/"):  # with a slash before the name too, it is one place
            name = line.rstrip("/")
            left_out.add(f"/{name.lstrip('/')}" if "/" in name else name)
    found = []
    for place, folders, names in os.walk(ROOT):
        inner = os.path.relpath(place, ROOT)
        inner = "" if inner == "." else f"{inner}/"
        folders[:] = [
            folder
            for folder in folders
            if folder[0] != "." and not {folder, f"/{inner}{folder}"} & left_out
        ]
        found += [f"{inner}{name}" for name in names]
    return found


def whitespace_without_git() -> int:
    """Spaces at the end of a line and blank lines at the end of a file, in the words of
    Git and with its exceptions."""
    rows = [line.split() for line in lines_of(".gitattributes")]
    kept = [pattern for pattern, *words in filter(None, rows) if "-whitespace" in words]
    found = []
    for name in sorted({*files_without_git()} - installed()):
        path = ROOT / name
        if path.is_symlink() or not path.is_file():
            continue
        data = path.read_bytes()
        if b"\0" in data[:8000] or any(PurePosixPath("/", name).match(p) for p in kept):
            continue
        lines = data.removesuffix(b"\n").split(b"\n")
        for number, line in enumerate(lines, 1):
            line = line.removesuffix(b"\r")
            if line != line.rstrip(b" \t\r"):
                found.append(f"{name}:{number}: trailing whitespace.")
        end = len(lines)
        while end > 1 and not lines[end - 1].strip(b" \t\r"):
            end -= 1
        if end < len(lines):
            found.append(f"{name}:{end + 1}: new blank line at EOF.")
    say("\n".join(found) or "no trailing whitespace")
    return 1 if found else 0


def whitespace() -> int:
    if WITHOUT_GIT:
        return whitespace_without_git()
    # The empty tree of this repository, also when its objects have SHA-256 names.
    empty = git("hash-object", "-t", "tree", "/dev/null")
    # A file with the line ends of Windows has a CR before each LF: that is no finding.
    check = ("-c", "core.whitespace=cr-at-eol", "diff", "--check")
    foreign = [f":(exclude,literal){name}" for name in sorted(installed())]
    done = git(*check, empty.stdout.strip(), "--", ":/", *foreign)
    say((done.stdout + done.stderr).strip() or "no trailing whitespace")
    return 1 if empty.returncode or done.returncode else 0


def targets(text: str) -> Iterator[tuple[int, str]]:
    """Each link target with its line number, outside code: fenced, indented by four
    spaces after an empty line, or in backticks."""
    fence, indented, after_empty = "", False, True
    for number, line in enumerate(text.splitlines(), 1):
        found = FENCE_RE.match(line)
        if found and (not fence or found[1].startswith(fence)):
            fence = "" if fence else found[1][0] * 3
            continue
        indented = bool(INDENTED_RE.match(line)) and (after_empty or indented)
        after_empty = not line.strip()
        if fence or indented or IGNORE in line:
            continue
        line = CODE_RE.sub("", line)
        for target in [*LINK_RE.findall(line), *REFERENCE_RE.findall(line)]:
            yield number, target.strip("<>")


def links() -> int:
    if WITHOUT_GIT:
        names = files_without_git()
    else:
        done = git("ls-files", "-z", "--cached", "--others", "--exclude-standard")
        if done.returncode:
            print(done.stderr.strip())
            return 1
        names = done.stdout.split("\0")
    missing = 0
    for name in sorted(set(names) - installed()):
        path = PurePosixPath(name)
        if path.suffix.lower() != ".md" or FOREIGN & set(path.parts[:-1]):
            continue
        if not (ROOT / path).is_file():  # deleted
            continue
        text = (ROOT / path).read_text(encoding="utf-8", errors="replace")
        for number, target in targets(text):
            # Addresses, mail and places in the same file are not files here.
            if re.match(r"[A-Za-z][\w+.-]*:|//|#", target):
                continue
            file = unquote(re.split(r"[#?]", target)[0])
            # From the top of the project, as on GitHub, or from the file's folder.
            place = ROOT / (file[1:] if file.startswith("/") else path.parent / file)
            if file and not place.exists():
                say(f"{path}:{number}: {target} is not there")
                missing += 1
    print(f"{missing} broken links" if missing else "no broken links")
    return 1 if missing else 0


if __name__ == "__main__":
    checks = {"whitespace": whitespace, "links": links}
    if sys.argv[1:] not in ([name] for name in checks):
        print("usage: scripts/check_text.py whitespace|links", file=sys.stderr)
        sys.exit(2)
    sys.exit(checks[sys.argv[1]]())
'''


def _rows(text: str) -> list[list[str]]:
    """A table with two or more spaces between its columns."""
    return [re.split(r" {2,}", line) for line in text.strip().splitlines()]


# Lock file, what adds packages for the development, what installs those of the lock file,
# what fails when it does not fit the manifest, what runs a tool or script, and the file
# with the settings below. The first one of a language is for a project that has none.
NODE_MANAGERS = _rows("""
package-lock.json  npm install -D --ignore-scripts  npm ci  npm ci --dry-run  npm run  .npmrc
pnpm-lock.yaml  pnpm add -D  pnpm install --frozen-lockfile  pnpm install --frozen-lockfile --lockfile-only  pnpm run  pnpm-workspace.yaml
yarn.lock  yarn add -D  yarn install --immutable  yarn install --immutable --mode=skip-build  yarn run  .yarnrc.yml
bun.lock  bun add -d  bun install --frozen-lockfile  bun install --frozen-lockfile --dry-run  bun run  bunfig.toml
""")
PYTHON_MANAGERS = _rows("""
uv.lock  uv add --dev  uv sync  uv lock --check  uv run
poetry.lock  poetry add --group dev  poetry install  poetry check --lock  poetry run
pdm.lock  pdm add -d  pdm install  pdm lock --check  pdm run
Pipfile.lock  pipenv install --dev  pipenv sync --dev  pipenv verify  pipenv run
""")
# Language, job, the package or file that shows the tool, its command, and its packages.
# The last one of a job is for a project that has none. Builds of .NET side by side
# fight over bin/ and obj/, so each has a folder of its own, and an earlier build would
# hide the warnings of the files it built. Each check of Blood has a store of its own:
# two in one store stop each other.
TOOLS = _rows(r"""
JavaScript/TypeScript  format  prettier|\.prettierrc.*|prettier\.config\..+  prettier --check .  prettier
JavaScript/TypeScript  format  oxfmt|\.oxfmtrc\..+  oxfmt --check  oxfmt
JavaScript/TypeScript  format  @biomejs/biome|biome\.jsonc?  biome ci --error-on-warnings .  @biomejs/biome
JavaScript/TypeScript  linter  @biomejs/biome|biome\.jsonc?  biome ci --error-on-warnings .  @biomejs/biome
JavaScript/TypeScript  linter  eslint|\.eslintrc.*|eslint\.config\..+  eslint --max-warnings 0 .  eslint
JavaScript/TypeScript  linter  oxlint|\.oxlintrc\..+|oxlint\.config\..+  oxlint --type-aware --deny-warnings  oxlint oxlint-tsgolint
JavaScript/TypeScript  types  vue|vue-tsc  vue-tsc  vue-tsc typescript @types/node
JavaScript/TypeScript  types  svelte|svelte-check  svelte-check  svelte-check typescript @types/node
JavaScript/TypeScript  types  astro|@astrojs/check  astro check  @astrojs/check typescript @types/node
JavaScript/TypeScript  types  typescript|tsconfig\.json  tsc  typescript @types/node
JavaScript/TypeScript  tests  jest|jest\.config\..+  jest  jest
JavaScript/TypeScript  tests  vitest|vitest\.config\..+  vitest run  vitest
JavaScript/TypeScript  tests  from node:test  node --test
JavaScript/TypeScript  tests  -  vitest run  vitest vite
JavaScript/TypeScript  browser tests  cypress|cypress\.config\..+  cypress run  cypress
JavaScript/TypeScript  browser tests  @playwright/test|playwright\.config\..+  playwright test  @playwright/test @axe-core/playwright
Python  format  black|tool\.black  black --check .  black
Python  format  ruff|tool\.ruff|\.?ruff\.toml  ruff format --check .  ruff
Python  linter  flake8|\.flake8  flake8 .  flake8
Python  linter  pylint|tool\.pylint|\.?pylintrc  pylint --recursive=y .  pylint
Python  linter  ruff|tool\.ruff|\.?ruff\.toml  ruff check .  ruff
Python  types  basedpyright|tool\.basedpyright  basedpyright  basedpyright
Python  types  pyright|tool\.pyright|pyrightconfig\.json  pyright  pyright
Python  types  ty|tool\.ty|ty\.toml  ty check --error-on-warning  ty
Python  types  mypy|tool\.mypy|\.?mypy\.ini  mypy .  mypy
Python  tests  pytest.*|tool\.pytest|\.?pytest\.ini  pytest  pytest
Python  tests  manage\.py  python manage.py test
Python  tests  from unittest  python -m unittest discover -s TESTS
Python  tests  -  pytest  pytest
Python  packages  deptry|tool\.deptry  deptry .  deptry
Python  packages  -  deptry . --ignore DEP002,DEP003  deptry
Go  format  -  gofmt -l .
Go  types  -  go vet ./...
Go  linter  -  go tool staticcheck -checks inherit,SA9003 ./...
Go  tests  -  go test ./...
Go  swallowed errors  -  go tool errcheck ./...
Rust  format  -  cargo fmt --all --check
Rust  types  -  cargo clippy --workspace --all-targets --locked -- -D warnings
Rust  linter  -  cargo clippy --workspace --all-targets --locked -- -D warnings
Rust  tests  -  cargo test --workspace --locked
PowerShell  linter  -  pwsh -NoProfile -NonInteractive -Command "Invoke-ScriptAnalyzer -Path . -Recurse -Settings ./PSScriptAnalyzerSettings.psd1 -EnableExit"
PowerShell  tests  -  pwsh -NoProfile -NonInteractive -Command "Invoke-Pester -CI"
Bicep  types  -  bicep lint --pattern "**/*.bicep"
Bicep  linter  -  bicep lint --pattern "**/*.bicep"
Dockerfile  linter  -  hadolint {Dockerfile,*.Dockerfile,Dockerfile.*,Containerfile,*.Containerfile,Containerfile.*,!*.dockerignore}
Shell  linter  -  shellcheck {*.sh,*.bash}
.NET  format  -  dotnet format whitespace --folder --verify-no-changes
.NET  types  -  dotnet build --no-incremental -warnaserror --artifacts-path .artifacts/build
.NET  linter  -  dotnet build --no-incremental -warnaserror --artifacts-path .artifacts/build
.NET  tests  -  dotnet test --artifacts-path .artifacts/test
Blood  types  -  blood --db .blood/check check
Blood  linter  -  blood --db .blood/lint lint
Blood  tests  -  blood --db .blood/test test
""")
# The tools of that table that also look into folders whose name begins with a dot, such
# as .prime with the skills from elsewhere: the option that leaves it out, and the setting
# of the project that this option would replace. Biome and knip get a setting below, and
# scripts/check leaves the installed files out for Ruff. pytest and Pyright leave such
# folders out by themselves, until a setting of the project replaces that default.
SETTINGS = r"pyproject\.toml|setup\.cfg|tox\.ini"  # that several tools share
LEAVE_OUT = {
    tool: (option, "".join(setting))
    for tool, option, *setting in _rows(r"""
prettier  '!**/.prime/**'
oxfmt  '!**/.prime/**'
eslint  --ignore-pattern .prime/
oxlint  --ignore-pattern .prime/
jest  '^(?!(?:.*/)?\.prime/)'
vitest  --exclude ".prime/**"
black  --extend-exclude '/\.prime/'  extend-exclude
flake8  --extend-exclude .prime  extend-exclude
pylint  --ignore .prime  ignore
ty  --exclude .prime/
deptry  --extend-exclude '\.prime/'  extend_exclude
pytest  --ignore .prime
""")
}
# A settings file, a pattern that shows a setting in it, and the setting. Several of the
# tools do not run without node_modules, which Yarn only makes when it is told to.
NEEDS = _rows(r"""
.npmrc  min-release-age\s*=  min-release-age=3
.npmrc  strict-allow-scripts\s*=  strict-allow-scripts=true
.npmrc  engine-strict\s*=  engine-strict=true
pnpm-workspace.yaml  minimumReleaseAge\s*:  minimumReleaseAge: 4320
.yarnrc.yml  npmMinimalAgeGate\s*:  npmMinimalAgeGate: 3d
.yarnrc.yml  enableScripts\s*:  enableScripts: false
.yarnrc.yml  nodeLinker\s*:\s*node-modules  nodeLinker: node-modules
bunfig.toml  minimumReleaseAge\s*=  [install]\nminimumReleaseAge = 259200
poetry.toml  min-release-age\s*=  [solver]\nmin-release-age = 3
poetry.toml  in-project\s*=  [virtualenvs]\nin-project = true
.yarnrc  ignore-scripts\s+true  ignore-scripts true
.cargo/config.toml  global-min-publish-age\s*=  [registry]\nglobal-min-publish-age = "3 days"
biome.json  noFloatingPromises  "nursery": {"noFloatingPromises": "error"}
biome.json  noMisusedPromises  "nursery": {"noMisusedPromises": "error"}
biome.json  useExpect  "suspicious": {"useExpect": "error"}
biome.json  no-shell\.grit  "plugins": ["GRIT"]
biome.json  noEmptyBlockStatements  "suspicious": {"noEmptyBlockStatements": "error"}
biome.json  noExplicitAny  "suspicious": {"noExplicitAny": "error"}
biome.json  noSkippedTests  "suspicious": {"noSkippedTests": "error", "noFocusedTests": "error"}
biome.json  noRestrictedImports  "style": {"noRestrictedImports": {"level": "error", "options": {"paths": {"node:child_process": {"importNames": ["exec", "execSync"], "message": "Use execFile with a list."}}}}}
biome.json  \.prime  "files": {"includes": ["**", "!.prime"]}
.oxlintrc.json  "no-empty"\s*:  "no-empty": "error"
.oxlintrc.json  no-empty-function  "no-empty-function": "error"
.oxlintrc.json  no-floating-promises  "typescript/no-floating-promises": "error"
.oxlintrc.json  no-misused-promises  "typescript/no-misused-promises": "error"
.oxlintrc.json  no-explicit-any  "typescript/no-explicit-any": "error"
.oxlintrc.json  no-disabled-tests  "vitest/no-disabled-tests": "error", "vitest/no-focused-tests": "error" with "vitest" in "plugins"
.oxlintrc.json  no-restricted-imports  "no-restricted-imports": ["error", {"paths": [{"name": "node:child_process", "importNames": ["exec", "execSync"], "message": "Use execFile with a list."}]}]
knip.json  \.prime  "ignoreIssues": {".prime/**": ["files", "unlisted", "unresolved"]}
tsconfig.json  "strict"\s*:\s*true  "strict": true
tsconfig.json  "noUncheckedIndexedAccess"\s*:\s*true  "noUncheckedIndexedAccess": true
tsconfig.json  "noUnusedLocals"\s*:\s*true  "noUnusedLocals": true
tsconfig.json  "noImplicitOverride"\s*:\s*true  "noImplicitOverride": true
tsconfig.json  "noFallthroughCasesInSwitch"\s*:\s*true  "noFallthroughCasesInSwitch": true
bicepconfig.json  "no-unused-vars"\s*:\s*\{\s*"level"\s*:\s*"error"  "no-unused-vars": {"level": "error"}
bicepconfig.json  "no-unused-params"\s*:\s*\{\s*"level"\s*:\s*"error"  "no-unused-params": {"level": "error"}
""")
OTHER_NAMES = {
    "biome.json": r"biome\.jsonc?",
    ".oxlintrc.json": r".*oxlint.*",
    "knip.json": r"\.?knip\.jsonc?|knip(?:\.config)?\.[jt]s",
    "tsconfig.json": r"[jt]sconfig.*\.json",
}
SHELL = "It runs text as a command. Use execFile with a list."
# Images such as SVG files get their text where they are shown, and ESLint writes its
# list of excused findings in its own format.
BIOME = """{
  "$schema": "./node_modules/@biomejs/biome/configuration_schema.json",
  "vcs": {"enabled": true, "clientKind": "git", "useIgnoreFile": true},
  "files": {
    "includes": [
      "**", "!.prime", "!**/*.md", "!**/*.svg", "!**/eslint-suppressions.json",
      "!scripts/supply_chain.py"
    ]
  },
  "formatter": {"indentStyle": "space"},
  "plugins": ["GRIT"],
  "linter": {"rules": {
    "preset": "recommended",
    "nursery": {"noFloatingPromises": "error", "noMisusedPromises": "error"},
    "style": {"noRestrictedImports": {"level": "error", "options": {"paths": {
      "child_process": {"importNames": ["exec", "execSync"], "message": "SHELL"},
      "node:child_process": {"importNames": ["exec", "execSync"], "message": "SHELL"}
    }}}},
    "suspicious": {
      "noDebugger": "error", "noEmptyBlockStatements": "error", "noExplicitAny": "error",
      "noFocusedTests": "error", "noSkippedTests": "error", "useExpect": "error"
    }
  }}
}""".replace("SHELL", SHELL)
# A new Oxlint project gets these settings, and type-aware checks for promises that a
# library returns, which Biome's noFloatingPromises misses.
OXLINT = """{
  "$schema": "./node_modules/oxlint/configuration_schema.json",
  "plugins": ["typescript", "vitest"],
  "rules": {
    "no-empty": "error",
    "no-empty-function": "error",
    "no-restricted-imports": [
      "error",
      {
        "paths": [
          {
            "name": "child_process",
            "importNames": ["exec", "execSync"],
            "message": "SHELL"
          },
          {
            "name": "node:child_process",
            "importNames": ["exec", "execSync"],
            "message": "SHELL"
          }
        ]
      }
    ],
    "typescript/no-explicit-any": "error",
    "typescript/no-floating-promises": "error",
    "typescript/no-misused-promises": "error",
    "vitest/no-disabled-tests": "error",
    "vitest/no-focused-tests": "error"
  }
}
""".replace("SHELL", SHELL)
# The rules that a kept ESLint does not have without typescript-eslint.
SECURITY = {"noDangerouslySetInnerHtml": "error", "noGlobalEval": "error"}
# Calls that run text as a command, in every form of import, for Biome. A shell reads it.
GRIT_FILE = "scripts/no-shell.grit"
NO_SHELL = r"""language js

or {
  `$run($...)` where {
    $run <: or {
      `exec`,
      `execSync`
    },
    $program <: contains or {
      `import { $names } from $source` where { $names <: contains $run },
      `{ $keys } = require($source)` where { $keys <: contains $run }
    },
    $source <: r"['\"](?:node:)?child_process['\"]"
  },
  `$_.execSync($...)`,
  `$shell.exec($...)` where {
    $program <: contains or {
      `import * as $shell from $source`,
      `import $shell from $source`,
      `$shell = require($source)`
    },
    $source <: r"['\"](?:node:)?child_process['\"]"
  },
  `$run($...)` where {
    $program <: contains or {
      `import { $names } from $source` where {
        $names <: contains or {
          `exec as $run`,
          `execSync as $run`
        }
      },
      `{ exec: $run } = require($source)`,
      `{ execSync: $run } = require($source)`
    },
    $source <: r"['\"](?:node:)?child_process['\"]"
  },
  `require($source).$method($...)` where {
    $method <: or {
      `exec`,
      `execSync`
    },
    $source <: r"['\"](?:node:)?child_process['\"]"
  },
  `$spawn($...)` as $started where {
    $spawn <: or {
      `spawn`,
      `spawnSync`,
      `execFile`,
      `execFileSync`,
      `$_.spawn`,
      `$_.spawnSync`,
      `$_.execFile`,
      `$_.execFileSync`
    },
    $started <: or {
      contains `shell: true`,
      contains `["-c", $_]`
    }
  }
} as $call where {
  register_diagnostic(span=$call, message="SHELL", severity="error")
}
""".replace("SHELL", SHELL)
# The globals of test runners, for code that uses them without an import.
TEST_GLOBALS = [
    *("describe", "test", "it", "expect", "beforeEach", "afterEach", "beforeAll"),
    *("afterAll", "jest", "vi"),
]
# Packages whose types are in a package of their own.
TYPED_APART = (
    "react react-dom express jest supertest cors morgan multer cookie-parser "
    "compression jsonwebtoken bcrypt lodash pg better-sqlite3 ws mocha"
).split()
TABLES = {
    "ruff": """\
[tool.ruff]
extend-exclude = ["scripts/supply_chain.py", "scripts/check_text.py"]

[tool.ruff.lint]
# With the default rules: security, unused arguments, swallowed errors, comments that
# switch off a rule without its name, and tasks that nobody keeps.
extend-select = ["S", "ARG001", "BLE", "PGH", "RUF006"]
# A command as a list of words reaches no shell.
ignore = ["S603", "S607"]

[tool.ruff.lint.per-file-ignores]
"**/{test_*,*_test,tests,conftest}.py" = ["S101", "S105", "S106", "ARG001"]
"**/tests/**" = ["S101", "S105", "S106", "ARG001"]

[tool.ruff.lint.flake8-bandit]
# Also `except ValueError: pass`.
check-typed-exception = true
""",
    "mypy": """\
[tool.mypy]
strict = true
exclude = ['^scripts/(?:supply_chain|check_text)\\.py$']
""",
    "pytest": """\
[tool.pytest.ini_options]
addopts = "--strict-markers --strict-config"
xfail_strict = true
# The tests import the program also when it is no package.
pythonpath = [".", "src"]
""",
    "uv": """\
[tool.uv]
# New versions wait: most bad ones are found in their first days.
exclude-newer = "3 days"
""",
}
# The settings of the checks of other languages, written where there are none.
BICEP_RULES = (
    "no-unused-vars no-unused-params no-unused-existing-resources no-unnecessary-dependson "
    "no-hardcoded-env-urls no-loc-expr-outside-params outputs-should-not-contain-secrets "
    "secure-parameter-default secure-params-in-nested-deploy secure-secrets-in-params "
    "adminusername-should-not-be-literal protect-commandtoexecute-secrets "
    "use-secure-value-for-secure-inputs prefer-interpolation simplify-interpolation "
    "simplify-json-null use-parent-property use-resource-id-functions "
    "use-resource-symbol-reference use-stable-resource-identifiers use-stable-vm-image "
    "use-safe-access artifacts-parameters no-deployments-resources "
    "prefer-unquoted-property-names what-if-short-circuiting no-conflicting-metadata"
).split()
LANGUAGE_SETTINGS = {
    "PowerShell": {
        "PSScriptAnalyzerSettings.psd1": """\
@{
    # With -EnableExit, each finding of these fails the check, warnings too.
    Severity = @('Error', 'Warning')
}
""",
    },
    # bicep lint fails only for errors; its rules warn unless they are set to "error".
    "Bicep": {
        "bicepconfig.json": json.dumps(
            {
                "analyzers": {
                    "core": {
                        "enabled": True,
                        "rules": {rule: {"level": "error"} for rule in BICEP_RULES},
                    }
                }
            },
            indent=2,
        )
        + "\n",
    },
}
# What the tools of these languages write into the project, and what installs the
# packages of the project.
LANGUAGE_OUTPUT = {
    "PowerShell": ("", "testResults.xml"),  # Invoke-Pester -CI
    ".NET": ("bin obj .artifacts", ""),
    "Blood": (".blood", ""),  # its store
}
LANGUAGE_INSTALL = {".NET": "dotnet restore"}
FIRST_TESTS = {
    "PowerShell": "tests/<Name>.Tests.ps1 with a Describe block, which Invoke-Pester finds",
    ".NET": "a test project, such as `dotnet new xunit -o tests/<Name>.Tests`, with "
    "`dotnet sln add` and a reference to the project that it tests",
    "Blood": '<name>_tests.blood beside the code, with a block `test "..." { assert ... }`',
}
# The browser tests of a web page: their settings, what each test looks at besides its own
# steps, and a first one.
BROWSER_FILES = {
    "playwright.config.ts": """\
import { existsSync } from "node:fs";
import process from "node:process";
import { defineConfig } from "@playwright/test";

// The browser of the computer. Without one, Playwright says how to install its own.
const browser = [
  "/opt/google/chrome/chrome",
  "/usr/bin/google-chrome",
  "/usr/bin/chromium",
  "/usr/bin/chromium-browser",
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
].find((path) => existsSync(path));
// A port of its own for each run, so that no other server answers. The workers of
// Playwright read this file too, and get the port of the first one.
process.env.E2E_PORT ??= String(20_000 + (process.pid % 20_000));
const port = process.env.E2E_PORT;
const url = `http://127.0.0.1:${port}`;
const wide = { width: 1280, height: 800 };

export default defineConfig({
  testDir: "FOLDER",
  forbidOnly: true,
  fullyParallel: true,
  reporter: "line",
  use: {
    baseURL: url,
    actionTimeout: 5_000,
    launchOptions: browser ? { executablePath: browser } : {},
  },
  projects: [
    { name: "desktop", use: { viewport: wide } },
    { name: "phone", use: { viewport: { width: 375, height: 812 } } },
    { name: "dark", use: { viewport: wide, colorScheme: "dark" } },
  ],
  webServer: {
    // The program has to listen on PORT and hand out the page. Does it not? Start it
    // here with a small file of the tests, such as FOLDER/server.ts, that does.
    command: SERVE,
    url,
    env: { PORT: port },
    reuseExistingServer: false,
  },
});
""",
    "FOLDER/fixtures.ts": """\
import { AxeBuilder } from "@axe-core/playwright";
import { test as base, expect, type Page } from "@playwright/test";

/**
 * A test that also fails when the page reports an error, a request fails or the page is
 * wider than the window. `test.use({ expected: [/404|401/] })` allows what a test
 * provokes: one pattern, because Playwright takes a second one for its options.
 */
export const test = base.extend<{ expected: RegExp[] }>({
  expected: [[], { option: true }],
  page: async ({ page, expected }, run) => {
    const faults: string[] = [];
    const note = (fault: string) => {
      if (!expected.some((pattern) => pattern.test(fault))) faults.push(fault);
    };
    page.on("pageerror", (error) => note(`error: ${error.message}`));
    page.on("console", (message) => {
      // The browser asks for the icon by itself; the page does not need one.
      const { url } = message.location();
      if (message.type() === "error" && !url.endsWith("/favicon.ico")) {
        note(`console: ${message.text()} ${url}`);
      }
    });
    page.on("response", (response) => {
      const status = response.status();
      if (status >= 400) note(`${status} ${response.url()}`);
    });
    page.on("requestfailed", (request) => {
      const reason = request.failure()?.errorText ?? "";
      // The browser also stops requests itself, when the page changes.
      if (!reason.includes("ERR_ABORTED")) note(`${reason} ${request.url()}`);
    });
    await run(page); // the test
    const root = "document.documentElement";
    const hidden = await page.evaluate<number>(
      `${root}.scrollWidth - ${root}.clientWidth`,
    );
    if (hidden > 0) note(`the page is ${hidden} pixels wider than the window`);
    expect(faults).toEqual([]);
  },
});

/**
 * Fails for what keeps people out, such as too little contrast (WCAG 2.2 AA). `known`
 * is only for faults from before this test, each one with an entry in TASKS.md.
 */
export async function expectAccessible(page: Page, known: string[] = []) {
  const rules = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"];
  const axe = new AxeBuilder({ page }).withTags(rules);
  const { violations } = await axe.analyze();
  const found = violations.flatMap(({ id, help, nodes }) =>
    nodes.map((node) => `${id}: ${help}: ${node.target.join(" ")}`),
  );
  expect(found.filter((fault) => !known.includes(fault))).toEqual([]);
}

export { expect };
""",
    "FOLDER/start.spec.ts": """\
import { expect, expectAccessible, test } from "./fixtures.js";

test("the start page opens without faults", async ({ page }) => {
  await page.goto("/");
  await expect(page.locator("body")).toHaveText(/\\S/, { useInnerText: true });
  await expectAccessible(page);
});
""",
}
# The same for Python: pytest-playwright with a fixture that starts the program.
# tests/browser/__init__.py makes its conftest `browser.conftest` for mypy, beside one in
# tests/. A tests/__init__.py would change the imports of the tests that are there.
PYTHON_BROWSER_FILES = {
    "tests/browser/__init__.py": "",
    "tests/browser/conftest.py": """\
\"\"\"Each browser test starts the program on a port of its own and fails when the page
reports an error, a request fails or the page is wider than the window.\"\"\"

import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from playwright.sync_api import ConsoleMessage, Page, Request, Response

ROOT = Path(__file__).resolve().parents[2]
# The command that starts the program. It has to listen on the port in place of PORT.
START = [
    sys.executable,
    START_COMMAND,
]
# The browser of the computer. Without one, Playwright says how to install its own.
BROWSERS = (
    "/opt/google/chrome/chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)


@pytest.fixture(scope="session")
def browser_type_launch_args(
    browser_type_launch_args: dict[str, Any],
) -> dict[str, Any]:
    found = [path for path in BROWSERS if Path(path).exists()]
    return browser_type_launch_args | ({"executable_path": found[0]} if found else {})


@pytest.fixture(scope="session")
def base_url() -> Iterator[str]:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    command = [word.replace("PORT", str(port)) for word in START]
    server = subprocess.Popen(command, cwd=ROOT)
    try:
        for _ in range(200):  # 20 seconds
            if server.poll() is not None:
                pytest.fail(f"{command} ended with {server.returncode}")
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.fail(f"{command} did not listen on port {port}")
        yield f"http://127.0.0.1:{port}"
    finally:
        server.terminate()
        server.wait(10)


@pytest.fixture
def page(page: Page) -> Iterator[Page]:
    faults: list[str] = []

    def console(message: ConsoleMessage) -> None:
        # The browser asks for the icon by itself; the page does not need one.
        url = message.location.get("url", "")
        if message.type == "error" and not url.endswith("/favicon.ico"):
            faults.append(f"console: {message.text} {url}")

    def response(answer: Response) -> None:
        if answer.status >= 400:
            faults.append(f"{answer.status} {answer.url}")

    def failed(request: Request) -> None:
        reason = request.failure or ""
        # The browser also stops requests itself, when the page changes.
        if "ERR_ABORTED" not in reason:
            faults.append(f"{reason} {request.url}")

    page.on("pageerror", lambda error: faults.append(f"error: {error.message}"))
    page.on("console", console)
    page.on("response", response)
    page.on("requestfailed", failed)
    yield page  # the test
    root = "document.documentElement"
    hidden = page.evaluate(f"{root}.scrollWidth - {root}.clientWidth")
    if hidden > 0:
        faults.append(f"the page is {hidden} pixels wider than the window")
    assert faults == []
""",
    "tests/browser/test_start.py": """\
import re

from playwright.sync_api import Page, expect


def test_the_start_page_opens_without_faults(page: Page) -> None:
    page.goto("/")
    expect(page.locator("body")).to_have_text(re.compile(r"\\S"))
""",
}
# The tools of Go that setup adds, and how a Go project gets them.
GO_TOOLS = ("github.com/kisielk/errcheck", "honnef.co/go/tools/cmd/staticcheck")
# Where a framework lists its routes, so that a test can call each of them.
ROUTES = {  # and what shows that a test uses that list already
    "express": (
        "`app.router.stack` (Express 4: `app._router.stack`)",
        r"router\.stack",
    ),
    "fastify": ("`app.printRoutes()`", r"printRoutes"),
    "hono": ("`app.routes`", r"\.routes\b"),
    "django": (
        "`django.urls.get_resolver().url_patterns`",
        r"get_resolver|url_patterns",
    ),
    "flask": ("`app.url_map.iter_rules()`", r"url_map"),
    "fastapi|starlette|litestar": ("`app.routes`", r"\.routes\b"),
    "aiohttp": ("`app.router.routes()`", r"router\.routes\("),
    r"github\.com/gin-gonic/gin": ("`router.Routes()`", r"\.Routes\("),
    r"github\.com/labstack/echo.*": ("`e.Routes()`", r"\.Routes\("),
    r"github\.com/gofiber/fiber.*": ("`app.GetRoutes()`", r"GetRoutes"),
    r"github\.com/go-chi/chi.*": ("`chi.Walk`", r"chi\.Walk"),
    r"github\.com/gorilla/mux": ("`router.Walk`", r"\.Walk\("),
}
# A test that a second user cannot reach the data of the first.
SECOND_USER = (
    r"(?i)(?:another|other|second|2nd)[ _-]?user|user[ _-]?(?:b|two|2)\b|from another"
)
# The command of a formatter, and what corrects the format of all files with it.
FORMATTERS = {
    "prettier": "node_modules/.bin/prettier --write .",
    "oxfmt": "node_modules/.bin/oxfmt",
    # Also the order of the imports, which `biome ci` checks too; no fixes of the linter.
    "biome": "node_modules/.bin/biome check --write --linter-enabled=false .",
    "black": "black .",
    "ruff": "ruff format .",
    "gofmt": "gofmt -w .",
    "cargo": "cargo fmt --all",
    "dotnet": "dotnet format whitespace --folder",
}
# How the tools excuse every finding in old code at once, each where it stands: a command
# and what belongs to it.
EXCUSES = {
    "biome": (
        'node_modules/.bin/biome lint --suppress --reason="old code" .',
        "until it changes no file, then the command that corrects the format",
    ),
    "eslint": (
        "node_modules/.bin/eslint --suppress-all .",
        'after each rule at "warn" is set to "error": it takes only errors, and '
        "--max-warnings 0 fails on warnings",
    ),
    "ruff": ("ruff check --add-noqa .", ""),
    "tsc": (
        "",
        "`// @ts-nocheck: old code` in the first line of each file that tsc names",
    ),
    "mypy": (
        "",
        "`# mypy: ignore-errors` in the first line of each file that mypy names",
    ),
    "pwsh": (
        "",
        "`[Diagnostics.CodeAnalysis.SuppressMessageAttribute('<rule>', '', Justification "
        "= 'old code')]` before the param() of each script or function that "
        "Invoke-ScriptAnalyzer names",
    ),
    "bicep": ("", "`#disable-next-line <rule>` above each line that bicep lint names"),
    "hadolint": ("", "`# hadolint ignore=<code>` above each line that hadolint names"),
    "shellcheck": (
        "",
        "`# shellcheck disable=<code>` above each line that shellcheck names",
    ),
    "dotnet": (
        "",
        "`#pragma warning disable <code>` and `#pragma warning restore <code>` around "
        "each line that dotnet build names",
    ),
}
# Yarn 1 has another lock file check and settings file than the one of NODE_MANAGERS.
YARN1 = _rows("""
yarn.lock  yarn add -D  yarn install --frozen-lockfile  yarn install --frozen-lockfile --ignore-scripts  yarn run  .yarnrc
""")[0]
WAIT = 3 * 24 * 3600  # seconds that new versions wait
# Other files with the settings of a tool, and the section that holds them there.
ELSEWHERE = {
    "pytest": {
        **{"pytest.ini": "", ".pytest.ini": "", "pytest.toml": "", ".pytest.toml": ""},
        **{"tox.ini": "[pytest]", "setup.cfg": "[tool:pytest]"},
    },
    "mypy": {"mypy.ini": "", ".mypy.ini": "", "setup.cfg": "[mypy]"},
    "ruff": {"ruff.toml": "", ".ruff.toml": ""},
    "uv": {"uv.toml": ""},
}
# The version of a package manager that knows the settings above. An older one ignores
# them without a word, unless "engines" in package.json names it.
ENGINES = {
    "package-lock.json": ("npm", ">=11.16"),
    "pnpm-lock.yaml": ("pnpm", ">=10.16"),
}
MANIFESTS = {"package.json": JS, "go.mod": GO, "Cargo.toml": RUST}
MANIFESTS |= dict.fromkeys(["pyproject.toml", "requirements.txt", "setup.py"], PYTHON)
MANIFESTS |= {"package.blood": BLOOD, "workspace.blood": BLOOD}
DOTNET_MANIFESTS = {".sln", ".slnx", ".csproj", ".fsproj", ".vbproj"}  # by suffix
UI_TESTS = f"as {SKILLS}/ui-testing/SKILL.md describes (Tests that stay in the project)"


class PipelineError(Exception):
    """It could not run."""


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _to_write(root: Path, name: str) -> Path:
    """The path of a file that setup writes, which is in the project, also by a link."""
    path = root / name
    if not path.resolve().is_relative_to(root.resolve()):
        raise PipelineError(
            f"{name} was not written: a link leads out of this project there. Put a "
            "folder or file of the project in the place of the link, then repeat this"
        )
    return path


def _code(text: str) -> str:
    """The text without comments, as far as `#` and `//` begin them."""
    return re.sub(r"(?m)(?:^|(?<=\s))(?:#|//).*$", "", text)


def _json(data: Any) -> str:
    """JSON as the formatters write it, with lists in one line where it has room."""
    lists = re.compile(r"\[\s+([^\[\]{}]*?)\s+\]")
    text = json.dumps(data, indent=2) + "\n"

    def short(found: re.Match[str]) -> str:
        line = f"[{' '.join(found[1].split())}]"
        begin = found.string.rfind("\n", 0, found.start()) + 1
        room = 80 - (found.start() - begin) - (found.string[found.end()] == ",")
        return line if len(line) <= room else found[0]

    return lists.sub(short, text)


def _is_test(root: Path, name: PurePosixPath, by_name: bool = False) -> bool:
    """Whether a file has tests. `by_name` is enough for a runner to start it."""
    if name.suffix in TEST_CODE:
        return bool(TEST_CODE[name.suffix].search(_read(root / name)))
    if SCAN["TEST_FILE_RE"].fullmatch(name.name):
        # Such as the tests.py of a new Django app, with only a comment.
        python = name.suffix == ".py" and not by_name
        return not python or bool(SCAN["PYTHON_TEST_RE"].search(_read(root / name)))
    # In a folder for tests, JavaScript runners also take files with other names.
    if LANGUAGE_OF.get(name.suffix) != JS or TEST_DIRS.isdisjoint(name.parts[:-1]):
        return False
    return bool(re.search(r"(?m)^\s*(?:test|it|describe)\(", _read(root / name)))


def _sources(files: list[PurePosixPath], language: str) -> list[PurePosixPath]:
    """The files of a language without samples, settings and what this setup writes."""
    settings = re.compile(
        r"(?:^|/)\.|\.config\.\w+$|\.d\.[cm]?ts$|^scripts/(?:supply_chain|check_text)\.py$"
    )
    return [
        name
        for name in files
        if SCAN["language_of"](name) == language
        and MANIFESTS.get(name.name) != BLOOD  # package.blood
        and not SCAN["_is_sample"](name)
        and not settings.search(name.as_posix())
        and not SCAN["CHECK_COMMAND_RE"].fullmatch(name.as_posix())
    ]


def _manifest(name: PurePosixPath) -> str | None:
    """The language whose manifest this file is."""
    return MANIFESTS.get(name.name) or (
        DOTNET if name.suffix in DOTNET_MANIFESTS else None
    )


def _grit(unit: Unit) -> str:
    """The path of the plugin against shell commands, from the biome.json of a unit."""
    path = os.path.relpath(GRIT_FILE, unit.folder)
    return path if path.startswith("..") else f"./{path}"


def _includes(text: str, folder: str) -> bool:
    """Whether the "include" of a tsconfig.json takes in this folder."""
    found = re.search(r'"include"\s*:\s*\[([^\]]*)\]', text)
    entries = re.findall(r'"(?:\./)?([^"]*)"', found[1]) if found else ["**"]
    return any(e.startswith("*") or e.split("/")[0] in (folder, "") for e in entries)


def _node_major() -> str:
    """The major version of the Node.js of this computer, or "" without one."""
    if not shutil.which("node"):
        return ""
    done = subprocess.run(  # noqa: S603 - a fixed command
        ["node", "--version"],  # noqa: S607 - the one that the project uses
        capture_output=True,
        text=True,
        check=False,
    )
    found = re.match(r"v(\d+)", done.stdout)
    return found[1] if found else ""


def _old_files(root: Path) -> set[str]:
    """The files of the last commit when that is code from before this task. A new
    project, by the rule of next_step, such as a scaffold that made its own commit, has
    none."""
    if not (root / ".git").exists():
        return set()
    # Without -z, Git writes a name such as größe.py in another form.
    listed = _git(root, "ls-tree", "-r", "-z", "--name-only", "HEAD")
    committed = set(listed.split("\0")) - {""}
    drift = HERE.parent / "agentic-code-qa" / "project_drift.py"
    if not committed or runpy.run_path(str(drift))["is_new"](root):
        return set()
    return committed


def _yarn_1(root: Path, unit: Unit, version: str) -> bool:
    """Whether a part uses Yarn 1, which lets new versions in at once."""
    head = _read(root / unit.path("yarn.lock"))[:300]
    return version.startswith("1.") or (not version and "yarn lockfile v1" in head)


def _node_fits(wanted: str, major: int) -> bool:
    """Whether a Node.js of this major version fits a range of "engines", as far as the
    major versions in it tell."""
    for part in wanted.split("||"):
        if between := re.search(r"(\d+)\S*\s+-\s+(\d+)", part):
            if int(between[1]) <= major <= int(between[2]):
                return True
            continue
        fits = True
        versions = re.findall(r"(>=|<=|>|<|)[\s=^~v]*(\d+)((?:\.[\dxX*]+)*)", part)
        for sign, number, minor in versions:
            whole = set(minor.split(".")) <= {"", "0", "x", "X", "*"}
            fits &= {
                ">=": major >= int(number),
                ">": major > int(number) if whole else major >= int(number),
                "<=": major <= int(number),
                "<": major < int(number) if whole else major <= int(number),
            }.get(sign, major == int(number))
        if fits:
            return True
    return False


def _has_compose(root: Path) -> bool:
    """Whether a compose file of Docker is anywhere in the project, apart from packages."""
    for _, folders, names in os.walk(root):
        folders[:] = [f for f in folders if f not in ("node_modules", ".git", ".venv")]
        if any(
            re.fullmatch(r"(?:docker-)?compose(?:\.[\w-]+)?\.ya?ml", n) for n in names
        ):
            return True
    return False


def _is_wanted(root: Path, name: str) -> bool:
    """Whether no "Not wanted:" line has this name."""
    return not SCAN["is_declined"](root, name)


def _git(root: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    command = ["git", *args]
    done = subprocess.run(  # noqa: S603 - fixed commands, no shell
        command,
        cwd=root,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",  # a file name can have any bytes
        check=False,
    )
    return done.stdout.strip()


# `pipeline.py setup` -------------------------------------------------------------------


@dataclass
class Unit:
    """The part of a project in one language, with the folder of its manifest."""

    root: Path
    folder: PurePosixPath
    language: str
    files: list[PurePosixPath]  # its own source files
    web: bool = False
    prefix: str = ""  # for tools that are not in .venv/bin

    def __post_init__(self) -> None:
        here = self.root / self.folder
        self.names = sorted(p.name for p in here.iterdir() if p.is_file())
        self.tests = [name for name in self.files if _is_test(self.root, name)]
        self.packages: set[str] = SCAN["_packages"](here / "package.json", True)
        self.ours: set[str] = set()  # the jobs for which the project has no tool yet
        manifest = {GO: "go.mod", RUST: "Cargo.toml"}.get(self.language)
        if manifest:
            self.packages = SCAN["_packages"](here / manifest)
        if self.language == PYTHON:
            data = CHAIN["_load"](here / "pyproject.toml")
            more = r"setup\.cfg|tox\.ini|Pipfile|.*requirements.*\.(?:txt|in)"
            self.packages = CHAIN["_python_names"](data)
            self.packages |= {f"tool.{name}" for name in data.get("tool") or ()}
            self.packages |= set(re.findall(r"[\w.-]*\w", self.text(more).lower()))
        for word in ("node:test", "unittest"):  # runners that need no package
            begins = re.compile(rf"(?m)^(?:import|from|const)\b.*\b{word}\b")
            if any(begins.search(_read(self.root / name)) for name in self.tests):
                self.packages.add(f"from {word}")

    def text(self, pattern: str) -> str:
        names = [name for name in self.names if re.fullmatch(pattern, name)]
        return _code("\n".join(_read(self.root / self.folder / n) for n in names))

    def has(self, pattern: str) -> bool:
        return any(re.fullmatch(pattern, n) for n in (*self.names, *self.packages))

    def path(self, name: str) -> str:
        return (self.folder / name).as_posix()

    def typed(self, command: str) -> str:
        """The command as it is typed in the root of the project."""
        folder = shlex.quote(self.folder.as_posix())
        return command if self.folder == TOP else f"(cd {folder} && {command})"

    def script(self, text: str, command: str, run: str, name: str) -> str:
        """The command for the tests or types: the words of the project's own script, with
        its options such as a coverage floor, when that calls the same tool."""
        words, tool = text.split(), command.split()[0]
        if re.search(r"--watch|\bwatch\b", text):
            print(f'note: scripts/check runs `{command}`, because "{name}" watches')
            return command
        if tool not in words:  # such as `ng test`, which calls the tool itself
            return command if name == "check" else f"{run} {name}"
        if name == "check" or re.search(r"[&|;<>$`(){}]|^\w+=", text):
            return f"{run} {name}"
        return command if words == [tool] else " ".join(words)

    def title(self) -> str:
        """The name of the folder, as a package can have it."""
        folder = (self.root / self.folder).name.lower()
        return re.sub(r"[^a-z0-9]+", "-", folder).strip("-") or "app"

    def tools(self, scripts: dict[str, str], run: str) -> dict[str, list[Any]]:
        """Each command with its jobs and packages: of the tools that are there, or ours."""
        found: dict[str, list[Any]] = {}
        rows = [row[1:] for row in TOOLS if row[0] == self.language]
        for job in dict.fromkeys(row[0] for row in rows):
            if not _is_wanted(self.root, f"{job} for {self.language}"):
                continue
            of_job = [row[1:] for row in rows if row[0] == job]
            have = [row for row in of_job if self.has(row[0])]
            off = rf'"{job}\w*"\s*:\s*{{\s*"enabled"\s*:\s*false'
            if re.search(off, self.text(OTHER_NAMES["biome.json"])):
                have = [row for row in have if not row[1].startswith("biome")]
            script = {"linter": "lint", "tests": "test", "types": "check"}.get(job, "")
            if script in scripts and (not have or have[0][0].startswith("from")):
                have = [["", f"{run} {script}"]] if job != "types" else have
            elif script in scripts and job != "linter":
                have = [["", self.script(scripts[script], have[0][1], run, script)]]
            if not have and job == "browser tests" and not self.web:
                continue
            if not have:
                self.ours.add(job)
            # Two linters can look for different mistakes.
            for row in have[: None if job == "linter" else 1] or of_job[-1:]:
                jobs, _ = found.setdefault(row[1], [[], "".join(row[2:]).split()])
                jobs.append(job)
        return found


def _units(root: Path, files: list[PurePosixPath], languages: list[str]) -> list[Unit]:
    """For each language the folder in which its commands run: the root, or one with a
    manifest, such as frontend/. One with a lock file of its own counts too."""
    units = []
    locks = [row[0] for row in (*NODE_MANAGERS, *PYTHON_MANAGERS)]
    for language in languages:
        sources = _sources(files, language)
        own = [n for n in files if _manifest(n) == language]
        places = sorted({n.parent for n in own if not SCAN["_is_sample"](n)}) or [TOP]
        least = min(len(place.parts) for place in places)
        parts: dict[PurePosixPath, list[PurePosixPath]] = {
            place: []
            for place in sorted(places, key=lambda place: -len(place.parts))
            if len(place.parts) == least
            or any((root / place / lock).is_file() for lock in locks)
        }
        for name in sources:  # to the nearest one
            if above := [place for place in parts if place in name.parents]:
                parts[above[0]].append(name)
        # A manifest without source files is there for something else, unless it has a
        # lock file and packages of its own, such as a server/ that just begins.
        begins = [
            place
            for place in parts
            if any(
                SCAN["has_packages"](root, (place / n.name).as_posix())
                for n in own
                if n.parent == place
            )
            and any((root / place / lock).is_file() for lock in locks)
        ]
        for place in [p for p in parts if parts[p] or p in begins] or [places[0]]:
            inside = [name for name in files if place in name.parents]
            seen = SCAN["interfaces"](root, inside, SCAN["manifests"](root, inside))
            units.append(Unit(root, place, language, parts[place], "web" in seen))
    return units


class Setup:
    """Writes the files of the pipeline and collects what is left to do."""

    def __init__(self, root: Path, units: list[Unit], now: float) -> None:
        self.root, self.units, self.now = root, units, now
        self.checks: list[tuple[str, str, str, PurePosixPath]] = []
        self.install: list[str] = []  # commands for a new clone
        self.first: list[str] = []  # before packages are added
        self.packages: list[str] = []  # commands that add them
        self.once: list[str] = []  # the format of the old code
        self.edits: list[str] = []  # of files that exist
        self.tests: list[str] = []  # the first ones to write
        self.users: list[str] = []  # where the frameworks of servers list their routes
        self.format: list[str] = []  # commands that correct the format
        self.excuses: list[str] = []  # for findings in old code
        self.notes: list[str] = []  # how to correct what the new checks find
        self.ignored: dict[str, None] = {}  # folders
        self.ignored_files: dict[str, None] = {}
        self.committed = _old_files(root)
        self.new = not self.committed
        writers = {JS: self.node, PYTHON: self.python, GO: self.go, RUST: self.rust}
        writers |= dict.fromkeys(SCAN["LANGUAGE_TOOLS"], self.tools_of_computer)
        for unit in units:
            writers.get(unit.language, self.unknown)(unit)
            self.framework(unit)
        self.text_check()
        self.ignore_file()
        self.check_file()

    def old(self, unit: Unit) -> list[PurePosixPath]:
        """The source files of a unit that a commit has: code from before this setup."""
        return [name for name in unit.files if name.as_posix() in self.committed]

    def add(self, unit: Unit, name: str, command: str, when: str = "FAST") -> None:
        jobs = name.split(" and ")
        if len(self.units) > 1:
            name += f" ({unit.language if unit.folder == TOP else unit.folder})"
        command = self.leave_out(unit, command)
        if command.split()[0] not in unit.prefix.split():
            command = unit.prefix + command
        self.checks.append((name, command, when, unit.folder))
        tool = command.removeprefix(unit.prefix).split()[0]
        venv = (unit.prefix or ".venv/bin/") if unit.language == PYTHON else ""
        if "format" in jobs and tool in FORMATTERS:
            fix = unit.typed(venv + self.leave_out(unit, FORMATTERS[tool]))
            self.format.append(fix)
            if "format" in unit.ours and self.old(unit):
                self.formatted(unit, fix)
        if jobs != ["format"] and tool in EXCUSES and self.old(unit):
            excuse, more = EXCUSES[tool]
            if excuse:
                excuse = unit.typed(venv + self.leave_out(unit, excuse))
                more = f"`{excuse}` {more}".strip()
            self.excuses.append(more)

    def leave_out(self, unit: Unit, command: str) -> str:
        """The command with the option that keeps its tool out of .prime, which only the
        root has. For Jest it is one more pattern of files, so own words stay alone."""
        tool = PurePosixPath(command.split()[0]).name
        option, setting = LEAVE_OUT.get(tool, ("", ""))
        if unit.folder == TOP:
            self.leave_out_by_settings(unit, tool)
        if tool == "pytest":
            named = "norecursedirs", unit.text(rf"{SETTINGS}|\.?pytest\.(?:ini|toml)")
            if re.search(r"pytest [^-]", command) or not self.replaces(*named, ".*"):
                return command
        if not option or unit.folder != TOP or (tool == "jest" and command != tool):
            return command
        text = unit.text(rf"{SETTINGS}|\.flake8")
        parts = re.split(r"(?m)^(?=\[)", text)  # its sections
        own = "".join(part for part in parts if tool in part.partition("]")[0])
        own += unit.text(r"\.?pylintrc") * (tool == "pylint")
        word = setting.replace("-", "[-_]")
        if not setting or not re.search(rf"(?m)^\s*{word}\s*=", own):
            return f"{command} {option}"
        line = f"add .prime, where skills from elsewhere are, to `{setting}` of {tool}"
        steps = self.first if tool == "black" else self.edits  # it formats old code
        if ".prime" not in own and line not in steps:
            steps.append(line)
        return command

    def leave_out_by_settings(self, unit: Unit, tool: str) -> None:
        """The lines for tools that leave .prime out only through their settings."""
        line = ""
        if tool in ("pyright", "basedpyright"):
            parts = re.split(r"(?m)^(?=\[)", unit.text(r"pyproject\.toml"))
            own = "".join(p for p in parts if re.match(r"\[tool\.(?:based)?pyright", p))
            own += unit.text(r"pyrightconfig\.json")
            narrow = SCAN["is_narrow"](SCAN["setting_words"]("include", own))
            if self.replaces("exclude", own, "**/.*") and not narrow:
                line = f'add "**/.*" to `exclude` of {tool}: its default, which leaves '
                line += "skills from elsewhere out, does not count any more"
        elif tool == "ruff":
            files = SCAN["installed_files"](self.root)
            folders = {"/".join(n.split("/")[:4]) for n in files if n.endswith(".py")}
            out = SCAN["left_out_by_ruff"](self.root)
            all_of_them = {".prime", ".prime/agent", ".prime/agent/skills"}
            if new := [] if out & all_of_them else sorted(folders - out):
                line = f"add {', '.join(new)} to `extend-exclude` of Ruff, because "
                line += "`ruff format .` would change the skill from elsewhere"
        # Before the step that formats the old code.
        steps = self.first if tool == "ruff" else self.edits
        if line and line not in steps:
            steps.append(line)

    @staticmethod
    def replaces(setting: str, text: str, word: str) -> bool:
        """The settings have this one, and neither `word` nor .prime in it."""
        words = SCAN["setting_words"](setting, text)
        words = [word] if words is None else words
        return word not in words and ".prime" not in " ".join(words)

    def formatted(self, unit: Unit, fix: str) -> None:
        """The step that formats old code once, and how to show that nothing else changed."""
        folders = {}
        for name in self.old(unit):
            inside = name.relative_to(unit.folder)
            top = unit.folder / inside.parts[0] if len(inside.parts) > 1 else name
            folders[shlex.quote(top.as_posix())] = None
        # The same command in a copy of the last commit, with the tool and the settings
        # of the project. $OLDPWD is the folder before the cd.
        inner = "" if unit.folder == TOP else f"/{shlex.quote(str(unit.folder))}"
        here = f'"$OLDPWD"{inner}'
        command = fix.removeprefix(unit.typed("")[:-1]).removesuffix(")")
        command = re.sub(r"^\w+ run ", ".venv/bin/", command)  # such as `poetry run`
        tool, _, rest = command.partition(" ")
        config = {  # gofmt and cargo fmt read their settings in the copy itself
            "biome": f"--config-path {here}/biome.json",
            "ruff": f"--config {here}/pyproject.toml",
            "black": f"--config {here}/pyproject.toml",
        }.get(PurePosixPath(tool).name)
        rest = rest.replace(" .", f" {config} .", 1) if config else rest
        tool = f"{here}/{tool}" if "/" in tool else tool
        again = f"{tool} {rest}"
        ignored = r"-I'^\s*(//|/\*|\{/\*|#)'"
        self.once.append(
            f"format the old code once, before other changes: `{fix}`, with the tests "
            "before and after. To show later that the old code changed only in its "
            "format and in comments: `git worktree add --detach <tmp> HEAD && (cd "
            f"<tmp>{inner} && {again})`, then `git diff --no-index --exit-code "
            f"--diff-filter=MD {ignored} <tmp>/<folder> <folder>` for each of: "
            f"{', '.join(folders)}, then `git worktree remove --force <tmp>`"
        )

    def framework(self, unit: Unit) -> None:
        """Note a server that can have users, with where its framework lists the routes."""
        stacks = {JS: "node", PYTHON: "python", GO: "go", RUST: "rust"}
        frameworks = SCAN["WEB_FRAMEWORKS"].get(stacks.get(unit.language, ""), "(?!)")
        if any(re.fullmatch(frameworks, name) for name in unit.packages):
            found = [
                (hint, shown)
                for pattern, (hint, shown) in ROUTES.items()
                if any(re.fullmatch(pattern, name) for name in unit.packages)
            ]
            # Its tests use the list of routes and a second user already.
            tests = "\n".join(_read(self.root / name) for name in unit.tests)
            if (
                found
                and re.search(found[0][1], tests)
                and re.search(SECOND_USER, tests)
            ):
                return
            routes = [
                f"{hint} ({unit.language})" if len(self.units) > 1 else hint
                for hint, _ in found
            ]
            self.users += routes[:1] or [""]

    def write(self, name: str, content: str) -> None:
        path = _to_write(self.root, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        print(f"{'added at the end of' if path.exists() else 'written'}: {name}")
        path.write_text(content, encoding="utf-8")

    def settings(
        self,
        unit: Unit,
        name: str,
        content: str = "",
        only: str = "",
        into: list[str] | None = None,
    ) -> None:
        """Write a settings file, or say what each one that is there lacks; with `only`,
        of the settings whose pattern has these words."""
        pattern = OTHER_NAMES.get(name, re.escape(name))
        there = [n for n in unit.names if re.fullmatch(pattern, n)]
        if "/" in name and (self.root / unit.path(name)).is_file():
            there = [name]
        if content and not there:
            self.write(unit.path(name), content)
        needs = [row[1:] for row in NEEDS if row[0] == name and re.search(only, row[1])]
        if unit.folder != TOP:  # only the root has it
            needs = [need for need in needs if ".prime" not in need[1]]
        for file in there or ([] if content else [name]):
            text = _code(_read(self.root / unit.path(file)))
            if '"extends"' in text or '"references"' in text:
                continue  # the settings are in another file
            missing = [line for word, line in needs if not re.search(word, text)]
            if missing:
                lines = ", ".join(missing).replace(r"\n", "\n")
                lines = lines.replace("GRIT", _grit(unit))
                edit = f"add to {unit.path(file)}: {lines}"
                (self.edits if into is None else into).append(edit)

    def waiting(self, unit: Unit, name: str) -> None:
        """The settings with which new versions of packages wait some days."""
        lines = [row[2].replace(r"\n", "\n") for row in NEEDS if row[0] == name]
        self.settings(unit, name, "\n".join([*lines, ""]), into=self.first)

    def first_test(self, unit: Unit, kind: str, test: str) -> None:
        if _is_wanted(self.root, f"{kind} for {unit.language}"):
            self.tests.append(test)

    def inner(self, unit: Unit) -> list[str]:
        """The folders of other parts of the same language inside this one."""
        return [
            other.folder.relative_to(unit.folder).as_posix()
            for other in self.units
            if other.language == unit.language and unit.folder in other.folder.parents
        ]

    def add_packages(
        self,
        unit: Unit,
        manager: list[str],
        wanted: list[str],
        more: str = "",
        options: str = "",
    ) -> None:
        missing = [name for name in dict.fromkeys(wanted) if name not in unit.packages]
        if missing:
            names = " ".join(map(shlex.quote, missing))
            self.packages.append(unit.typed(f"{manager[1]} {names}{options}") + more)
        self.install.append(unit.typed(manager[2]))

    def node(self, unit: Unit) -> None:
        manifest = CHAIN["_load"](self.root / unit.path("package.json"))
        if "package.json" not in unit.names:
            manifest = {"name": unit.title(), "private": True, "type": "module"}
            manifest["engines"] = dict([ENGINES["package-lock.json"]])
            self.write(unit.path("package.json"), _json(manifest))
        asked, _, version = str(manifest.get("packageManager")).partition("@")
        used = [row for row in NODE_MANAGERS if row[0] in unit.names]
        used += [row for row in NODE_MANAGERS if row[1].split()[0] == asked]
        # Without a lock file: the manager that ran the scaffold, such as `pnpm create`.
        agent = os.environ.get("npm_config_user_agent", "").partition("/")[0]
        used += [row for row in NODE_MANAGERS if row[1].split()[0] == agent]
        manager = [*used, NODE_MANAGERS[0]][0]
        if manager[0] == "yarn.lock" and _yarn_1(self.root, unit, version):
            manager = YARN1  # a new project moves to npm before this runs
            self.first.append(
                "Yarn 1 lets new versions in at once. Ask the user whether to move to "
                "Yarn 4 (`corepack use yarn@4`) or to npm"
            )
        lock, _, _, fits, run, rules = manager
        scripts = manifest.get("scripts")
        scripts = dict(scripts) if isinstance(scripts, dict) else {}
        if "no test specified" in str(scripts.get("test")):  # what `npm init` writes
            del scripts["test"]
        tools, wanted = unit.tools(scripts, run), ["knip"]
        kept = [c.split()[0] for c, (jobs, _) in tools.items() if "linter" in jobs]
        kept = next((tool for tool in kept if tool in ("eslint", "oxlint")), "")
        if kept and "biome" not in [c.split()[0] for c in tools]:
            tools["biome ci --error-on-warnings ."] = [[], ["@biomejs/biome"]]
        if kept and not any("linter" in tools[c][0] for c in tools if "biome" in c):
            biome = next(c for c in tools if c.startswith("biome"))
            tools[biome][0].append("strict rules")  # what the other one lacks
        eslint = unit.text(r"\.?eslint(?:\.config)?\..+|\.eslintrc.*")
        jsx = any(name.suffix in (".jsx", ".tsx") for name in unit.files)
        if kept == "eslint" and jsx and not re.search(r"react|jsx-uses-vars", eslint):
            self.notes.append(
                "ESLint without its React plugin sees no use of a name in JSX: set "
                'no-unused-vars to ["error", { varsIgnorePattern: "^[A-Z_]" }], as the '
                "template of Vite does"
            )
        config = unit.text(r"playwright\.config\..+")
        found = re.search(r"testDir\s*:\s*[\"'](?:\./)?([\w./-]*\w)", config)
        folder = found[1] if found else "e2e"
        browser = any("browser tests" in jobs for jobs, _ in tools.values())
        for command, (jobs, packages) in tools.items():
            wanted += packages
            if command.startswith("biome"):
                self.biome(unit, jobs, kept)
            if command.startswith("oxlint"):
                self.settings(unit, ".oxlintrc.json", OXLINT)
            if "types" in jobs:
                self.typescript(unit)
            if command.endswith("tsc"):
                # The tsconfig.json of a new Vite project only names other files, and then
                # --noEmit alone checks nothing. -b alone writes .js files.
                parts = '"references"' in unit.text(r"tsconfig\.json")
                command += " -b --noEmit" if parts else " --noEmit"
            if command == "node --test":  # knip finds the test files by the script
                file = unit.path("package.json")
                self.edits.append(f'write "test": "node --test" to "scripts" in {file}')
            if command == "playwright test" and config and not found:
                command += f" {LEAVE_OUT['jest'][0]}"  # looks everywhere
            if command.startswith("vitest"):
                others = [folder] * browser + self.inner(unit)
                command += "".join(f' --exclude "{place}/**"' for place in others)
            when = "LAST" if jobs == ["browser tests"] else "FAST"
            self.add(unit, " and ".join(jobs), command, when)
        # The one of Yarn links the packages, so it is no fast one.
        self.add(unit, "lock file", fits, "FULL" if lock == "yarn.lock" else "FAST")
        if "build" in scripts:
            self.add(unit, "build", f"{run} build", "FULL")
        # Only scripts/check names some packages for the development, and knip does not
        # read that.
        kinds = "files,dependencies,unlisted,unresolved --exclude devDependencies"
        if manifest.get("imports"):  # such as "#lib" of SvelteKit
            self.notes.append(
                'knip takes a file that only "imports" of package.json names for unused: '
                'name it in "entry" of knip.json'
            )
        self.add(unit, "unused files and packages", f"knip --include {kinds}", "FULL")
        self.knip(unit, manifest)
        self.ignored["node_modules"] = None
        place = unit.folder / folder
        if not [name for name in unit.tests if not name.is_relative_to(place)]:
            self.first_test(unit, "tests", unit.path("src/<name>.test.ts"))
        if browser:
            self.ignored |= dict.fromkeys(["test-results", "playwright-report"])
            if not unit.has(r"(?:playwright|cypress)\.config\..+"):
                wanted += self.browser_tests(unit, folder, scripts, run)
            elif [n.name for n in unit.tests if n.is_relative_to(place)] in (
                [],
                ["start.spec.ts"],
            ):  # only the first one that setup wrote
                way = (
                    f"of the main way through, beside {place}/start.spec.ts, {UI_TESTS}"
                )
                self.first_test(unit, "browser tests", way)
            self.browser_types(unit, folder)
        # The settings of the package manager come before anything is installed.
        self.waiting(unit, rules)
        engines = manifest.get("engines")
        engines = engines if isinstance(engines, dict) else {}
        node = str(engines.get("node") or "")
        major = _node_major() if lock == "package-lock.json" and node else ""
        if major and not _node_fits(node, int(major)):
            self.first.append(
                f'{unit.path("package.json")} asks for Node.js {node} in "engines", and '
                f"this computer has {major}. With engine-strict=true, npm stops then. Ask "
                'the user whether "engines" can take it, or install a Node.js that fits'
            )
        tool, version = ENGINES.get(lock, ("", ""))
        if tool and tool not in engines:
            file = unit.path("package.json")
            line = f'"{tool}": "{version}"'
            self.first.append(
                f'add {line} to "engines" in {file}'
                if engines
                else f'add to {file}: "engines": {{{line}}}'
            )
        places = (unit.folder, *unit.folder.parents)  # a workspace has it above
        locks = [row[0] for row in (*NODE_MANAGERS, YARN1)]
        locks += ["bun.lockb", "npm-shrinkwrap.json"]
        named = any(manifest.get(part) for part in ("dependencies", "devDependencies"))
        if named and not any(
            (self.root / p / n).is_file() for p in places for n in locks
        ):
            install = f"{run.split()[0]} install" + " --ignore-scripts" * (
                run == "npm run"
            )
            self.first.append(
                f"{unit.typed(install)}: the packages of package.json, now with the "
                "settings above"
            )
        if any("types" in jobs for jobs, _ in tools.values()):
            wanted += self.types_apart(unit, manifest, wanted)
        more = ""
        if lock == "pnpm-lock.yaml":
            more = (
                "; does pnpm stop with ERR_PNPM_NO_MATURE_MATCHING_VERSION? Then take the "
                "package after 'while installing the dependencies of', else the one that "
                "it names, in the version before: `pnpm add -D <name>@<version before>`, "
                "and repeat; never an exclusion"
            )
        self.add_packages(unit, manager, wanted, more)
        if lock == "package-lock.json":  # npm installs them without their scripts
            decide = CHAIN["DECIDE_SCRIPTS"].partition("Then ")[2]
            self.packages.append(
                decide if unit.folder == TOP else f"in {unit.folder}: {decide}"
            )

    def knip(self, unit: Unit, manifest: dict[str, Any]) -> None:
        """Its setting that leaves out .prime. Its `ignore` would do that too, but it asks
        to remove one that finds nothing."""
        if unit.folder != TOP:
            return
        if "knip" not in manifest:
            left_out = {".prime/**": ["files", "unlisted", "unresolved"]}
            self.settings(unit, "knip.json", _json({"ignoreIssues": left_out}))
        elif ".prime" not in str(manifest["knip"]):
            [line] = [row[2] for row in NEEDS if row[0] == "knip.json"]
            self.edits.append(f'add to "knip" in package.json: {line}')

    def types_apart(
        self, unit: Unit, manifest: dict[str, Any], wanted: list[str]
    ) -> list[str]:
        """The packages with the types of packages that do not bring them."""
        found = [f"@types/{name}" for name in TYPED_APART if name in unit.packages]
        dev = manifest.get("devDependencies")
        pinned = str(dev.get("@types/node", "")) if isinstance(dev, dict) else ""
        major = re.search(r"\d+", pinned)
        if major and int(major[0]) < 22 and "vitest" in wanted:  # it needs 22 or later
            found.append(f"@types/node@{_node_major() or 'latest'}")
        return found

    def browser_tests(
        self, unit: Unit, folder: str, scripts: dict[str, str], run: str
    ) -> list[str]:
        """Write the settings and a first test, when a script starts the program or the
        folder has a page. Returns the packages that this needs too."""
        script = next((n for n in ("preview", "start", "dev") if n in scripts), "")
        serve, more = json.dumps(f"{run} {script}"), []  # most servers read PORT
        if tool := re.search(
            r"\b(vite|astro)(?: preview| dev)?\b", scripts.get(script, "")
        ):
            # Another preview server of Astro would stop this one.
            strict = " --strictPort" if tool[1] == "vite" else ""
            strict += " --ignore-lock" * (tool[0] == "astro preview")
            serve = f"`node_modules/.bin/{tool[0]} --host 127.0.0.1 --port ${{port}}{strict}`"
        elif not script and "index.html" in unit.names:  # pages without a program
            serve = (
                "`node_modules/.bin/vite --host 127.0.0.1 --port ${port} --strictPort`"
            )
            script, more = "vite", ["vite"]
        place = unit.folder / folder
        if not script:
            file = f"{place}/<name>.spec.ts with playwright.config.ts, {UI_TESTS}"
            self.first_test(unit, "browser tests", file)
            return []
        for name, text in BROWSER_FILES.items():
            path = unit.path(name.replace("FOLDER", folder))
            if not (self.root / path).exists():
                text = text.replace("FOLDER", folder).replace("SERVE", serve)
                self.write(path, text)
        fixed = [
            n for n in unit.files if re.search(r"\.listen\(\s*\d", _read(self.root / n))
        ]
        if fixed:
            self.edits.append(
                f"{fixed[0]} listens on a fixed port, but the browser tests give the "
                "program its port in PORT. Let it read PORT, or start it in "
                "playwright.config.ts through a small file of the tests that does"
            )
        way = f"of the main way through, beside {place}/start.spec.ts, {UI_TESTS}"
        self.first_test(unit, "browser tests", way)
        # The settings import node:fs and node:process.
        return [*more, "@types/node"] if unit.has("typescript") else more

    def browser_types(self, unit: Unit, folder: str) -> None:
        """The settings of the browser tests and their folder need the type checker too."""
        if (
            not unit.has(r"playwright\.config\.ts")
            and not (self.root / unit.path("playwright.config.ts")).is_file()
        ):
            return
        line = f'"playwright.config.ts" and "{folder}" to "include"'
        for name in unit.names:  # in a new Vite or SvelteKit project
            text = unit.text(re.escape(name))
            node = name == "tsconfig.node.json" and folder not in text
            main = name == "tsconfig.json" and '"references"' not in text
            if node or (main and not _includes(text, folder)):
                self.edits.append(f"add to {unit.path(name)}: {line}")

    def biome(self, unit: Unit, jobs: list[str], kept: str) -> None:
        content: dict[str, Any] = json.loads(BIOME)
        content["plugins"] = [_grit(unit)]
        rules = content["linter"]["rules"]
        biome = OTHER_NAMES["biome.json"]
        if unit.folder != TOP:  # where .gitignore is
            content["vcs"]["root"] = "/".join([".."] * len(unit.folder.parts))
            above = [u for u in self.units if u.folder in unit.folder.parents]
            if any(u.language == JS or u.has(biome) for u in above):
                content = {"root": False, **content}  # it adds to the one above
        if kept:  # beside ESLint or Oxlint: only what that one lacks
            content["assist"] = {"enabled": False}  # it would sort the imports
            if kept == "eslint":
                rules |= {"preset": "none", "security": SECURITY}
            else:  # it knows skipped tests only when they come from vitest or jest
                tests = {"noFocusedTests": "error", "noSkippedTests": "error"}
                content["linter"]["rules"] = {
                    "preset": "none",
                    "style": rules["style"],
                    "suspicious": tests,
                }
        elif "linter" not in jobs:
            content |= dict.fromkeys(["linter", "assist"], {"enabled": False})
            del content["plugins"]
        # Without types, tsc does not see a name that is nowhere defined, and ESLint's
        # no-undef does not look at the names of JSX elements.
        names = kept != "oxlint" and "plugins" in content
        if names and unit.files and not any(".ts" in n.suffix for n in unit.files):
            rules["correctness"] = {"noUndeclaredVariables": "error"}
            config = unit.text(r"vite(?:st)?\.config\..+")
            if unit.has("jest") or re.search(r"globals\s*:\s*true", config):
                content["javascript"] = {"globals": TEST_GLOBALS}
        if "format" not in jobs:
            content["formatter"] = {"enabled": False}
        if unit.has(r"tailwindcss|@tailwindcss/.+"):
            content["css"] = {"parser": {"tailwindDirectives": True}}
        if unit.has(r"svelte|astro|vue"):  # imports that only the markup uses
            content["html"] = {"experimentalFullSupportEnabled": True}
            self.notes.append(
                'A decorative <svg> in a link or a button with text gets aria-hidden="true"'
            )
        only = "noRestrictedImports|no-shell|noSkippedTests|prime" * (kept == "oxlint")
        if not {"linter", "strict rules"} & {*jobs} and unit.has(biome):
            only = "prime"  # it only formats
        self.settings(unit, "biome.json", _json(content), only)
        if "plugins" in content and not (self.root / GRIT_FILE).exists():
            self.write(GRIT_FILE, NO_SHELL)

    def typescript(self, unit: Unit) -> None:
        options: dict[str, Any] = {"module": "nodenext", "types": ["node"]}
        if unit.web or "vite" in unit.packages:
            options = {"target": "es2023", "lib": ["ES2023", "DOM", "DOM.Iterable"]}
            options |= {"module": "esnext", "moduleResolution": "bundler"}
            options["types"] = ["node", "vite/client"][: 1 + ("vite" in unit.packages)]
        if "jest" in unit.packages:
            options["types"].append("jest")
        if "react" in unit.packages:
            options["jsx"] = "react-jsx"
        if unit.files and not any(".ts" in name.suffix for name in unit.files):
            options |= {"allowJs": True, "checkJs": True}
        options |= {"allowImportingTsExtensions": True, "skipLibCheck": True}
        strict = [row[2] for row in NEEDS if row[0] == "tsconfig.json"]
        options |= json.loads(f"{{{', '.join(strict)}}}") | {"noEmit": True}
        inner = self.inner(unit)  # they have their own
        left_out = ["node_modules", "dist", "build", "coverage", *inner]
        content = {"compilerOptions": options, "exclude": left_out}
        self.settings(unit, "tsconfig.json", _json(content))
        text = unit.text(r"tsconfig\.json")
        if missing := [f'"{place}"' for place in inner if text and place not in text]:
            line = f'{" and ".join(missing)} to "exclude"'
            self.edits.append(f"add to {unit.path('tsconfig.json')}: {line}")

    def python(self, unit: Unit) -> None:
        used = [row for row in PYTHON_MANAGERS if row[0] in unit.names]
        used += [r for r in PYTHON_MANAGERS if unit.has(rf"tool\.{r[1].split()[0]}")]
        # Such as Poetry 2 right after `poetry new`: [project], its build backend, no lock.
        project = _read(self.root / unit.path("pyproject.toml"))
        backend = re.search(r"(?m)^build-backend\s*=\s*[\"'](\w+)", project)
        if backend and backend[1] == "poetry":  # other backends choose no manager
            used += [r for r in PYTHON_MANAGERS if r[0] == "poetry.lock"]
        used += PYTHON_MANAGERS[-1:] if "Pipfile" in unit.names else []
        manager = [*used, PYTHON_MANAGERS[0]][0]
        uv = manager is PYTHON_MANAGERS[0]
        if manager[0] in ("poetry.lock", "pdm.lock") and manager[0] not in unit.names:
            lock = unit.typed(f"{manager[4].split()[0]} lock")
            self.first.append(f"{lock}: the lock file that the checks need")
        # scripts/check finds the tools in .venv; the others can keep them elsewhere.
        if not uv and not (self.root / unit.path(".venv")).is_dir():
            unit.prefix = f"{manager[4]} "
        tools, wanted = unit.tools({}, ""), ["uv"] if uv else []
        if manager[0] not in ("uv.lock", "poetry.lock"):  # deptry reads only these
            tools = {
                c: value for c, value in tools.items() if "packages" not in value[0]
            }
        # A list of requirements of a new project goes into pyproject.toml and uv.lock,
        # which name the packages that those bring too.
        listed = uv and "requirements.txt" in unit.names
        move = listed and not self.old(unit)
        start = self.started(unit, tools)
        for command, (jobs, packages) in tools.items():
            wanted += packages
            if command.endswith("TESTS"):
                place = unit.tests[0].parent.relative_to(unit.folder)
                command = command.replace("TESTS", str(place))
            if start and command == "pytest":
                command += " --ignore tests/browser"
            when = "FULL" if jobs == ["packages"] else "FAST"
            self.add(unit, " and ".join(jobs), command, when)
        self.add(unit, "lock file", manager[3])
        self.ignored |= dict.fromkeys([".venv", "__pycache__"])
        if not unit.tests:
            self.first_test(unit, "tests", self.first_python_test(unit, tools))
        if start:
            wanted += self.python_browser(unit, start)
        if unit.web and not start and not unit.has(r"(?:pytest-)?playwright"):
            self.first_test(unit, "browser tests", f"one for the browser, {UI_TESTS}")
        tables = {name: table for name, table in TABLES.items() if name in wanted}
        if "ruff" in tables and "ruff check ." not in tools:  # it only formats
            tables["ruff"] = tables["ruff"].partition("\n\n")[0] + "\n"
        self.django(unit, tables, wanted)
        more = []
        if unit.has(SCAN["WEB_FRAMEWORKS"]["python"]):
            more.append("T20")  # in a server, print is a leftover
        types = [c.split()[0] for c, (jobs, _) in tools.items() if "types" in jobs]
        strict = r"typeCheckingMode\s*=\s*\W*strict"
        if types[:1] == ["ty"] or (
            types[:1] in (["pyright"], ["basedpyright"])
            and not re.search(strict, unit.text(r"pyproject\.toml|pyrightconfig\.json"))
        ):
            more.append("ANN")  # without a strict mode, the types can be left out
        if "ruff" in tables and more:
            words = ", ".join(f'"{word}"' for word in more)
            tables["ruff"] = tables["ruff"].replace('"RUF006"]', f'"RUF006", {words}]')
        self.pyproject(unit, tables, move)
        options = ""
        if manager[0] == "poetry.lock":
            self.waiting(unit, "poetry.toml")
            if not (self.root / unit.path(".venv")).is_dir():
                again = 'poetry env remove "$(basename "$(poetry env info -p)")"; '
                self.first.append(
                    f"{unit.typed(again + 'poetry install')}: Poetry then keeps its "
                    "environment in .venv, as poetry.toml says now, where prove copies it"
                )
            if "deptry" in wanted and "deptry" not in unit.packages:
                options = ' --python "<4.0"'  # what deptry asks for
        if uv and "uv.lock" in unit.names:
            self.young(unit)
        if move:
            self.packages.append(
                f"{unit.typed('uv add -r requirements.txt')}, then remove requirements.txt. "
                "Does a Dockerfile or a host read it? Then write it from the lock file "
                "after each change instead: `uv export --no-dev --no-emit-project -o "
                "requirements.txt`"
            )
        wanted = [name for name in wanted if name != "uv"]
        self.add_packages(unit, manager, wanted, options=options)
        if listed and not move:
            more_line = unit.typed("uv pip install -r requirements.txt")
            self.packages.append(
                f"{more_line} (in a takeover, move them into pyproject.toml instead: a "
                "[project] table, then `uv add -r requirements.txt`)"
            )
            self.install.append(more_line)

    def first_python_test(self, unit: Unit, tools: dict[str, list[Any]]) -> str:
        """Where the first test goes: `manage.py test` of Django finds tests only in
        packages, such as an app with the tests.py that startapp writes."""
        runner = [c for c, (jobs, _) in tools.items() if "tests" in jobs]
        if runner[:1] != ["python manage.py test"]:
            return unit.path("tests/test_<name>.py")
        named = sorted(n for n in unit.files if _is_test(self.root, n, by_name=True))
        if named:
            return named[0].as_posix()
        return (
            f"{unit.path('tests/test_<name>.py')}, beside an empty "
            f"{unit.path('tests/__init__.py')}: `manage.py test` finds tests only in "
            "packages"
        )

    def django(self, unit: Unit, tables: dict[str, str], wanted: list[str]) -> None:
        """Django's types for mypy, and none of the false alarms of its class lists."""
        found = re.search(
            r"DJANGO_SETTINGS_MODULE[\"']\s*,\s*[\"']([\w.]+)", unit.text(r"manage\.py")
        )
        if "django" not in unit.packages or not found:
            return
        settings = _read(self.root / unit.path(found[1].replace(".", "/") + ".py"))
        if "sqlite3" in settings:  # the database of the development, with its users
            self.ignored_files[unit.path("db.sqlite3")] = None
        if "ruff" in tables:  # such as `ordering = ["name"]` in each model
            tables["ruff"] = tables["ruff"].replace(
                '"S607"]\n',
                '"S607", "RUF012"]\n# Django passes the request to each view.\n'
                'dummy-variable-rgx = "^(_+|(_+[a-zA-Z0-9_]*[a-zA-Z0-9]+?)|request)$"\n',
            )
            tables["ruff"] += (
                "\n[tool.ruff.format]\n# makemigrations writes them, and only Django "
                'changes them.\nexclude = ["**/migrations/*.py"]\n'
            )
        if "mypy" in tables:
            if not unit.has("django-stubs"):
                wanted.append("django-stubs[compatible-mypy]")
            tables["mypy"] += (
                'plugins = ["mypy_django_plugin.main"]\n'
                "# `admin.ModelAdmin[Item]` would please mypy and fail when the program runs.\n"
                "disallow_any_generics = false\n\n"
                f'[tool.django-stubs]\ndjango_settings_module = "{found[1]}"\n'
            )

    def started(self, unit: Unit, tools: dict[str, list[Any]]) -> str:
        """The words that start a server of Python for browser tests, or "" when they are
        not known here or the project has its own browser tests."""
        runner = [c for c, (jobs, _) in tools.items() if "tests" in jobs]
        if (
            not unit.web
            or runner[:1] not in (["pytest"], ["python manage.py test"])
            or unit.has(r"(?:pytest-)?playwright")
            or not _is_wanted(self.root, f"browser tests for {PYTHON}")
        ):
            return ""
        if "manage.py" in unit.names:
            return '"manage.py", "runserver", "PORT", "--noreload"'
        apps = re.compile(r"(?m)^(\w+)\s*(?::[^=\n]+)?=\s*(FastAPI|Flask)\(")
        found = [
            (name, *app)
            for name in unit.files
            if name not in unit.tests and not SCAN["TEST_FILE_RE"].fullmatch(name.name)
            for app in apps.findall(_read(self.root / name))
        ]
        if len(found) != 1:
            return ""
        name, app, kind = found[0]
        file = name.relative_to(unit.folder)
        if kind == "Flask":
            words = ["-m", "flask", "--app", f"{file.as_posix()}:{app}", "run"]
            return ", ".join(json.dumps(word) for word in [*words, "--port", "PORT"])
        parts = file.with_suffix("").parts
        where = ["--app-dir", "src"] if parts[0] == "src" else []
        parts = parts[1:] if where else parts
        module = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
        words = ["-m", "uvicorn", f"{module}:{app}", "--port", "PORT", *where]
        return ", ".join(json.dumps(word) for word in words)

    def python_browser(self, unit: Unit, start: str) -> list[str]:
        """Write the browser tests of a Python server. Returns the packages they need."""
        for name, text in PYTHON_BROWSER_FILES.items():
            if not (self.root / unit.path(name)).exists():
                words = start.replace(", ", ",\n    ")
                self.write(unit.path(name), text.replace("START_COMMAND", words))
        self.add(unit, "browser tests", "pytest tests/browser", "LAST")
        self.ignored["test-results"] = None
        server = unit.text(r"pyproject\.toml|.*requirements.*\.(?:txt|in)")
        uvicorn = "uvicorn" in start and not re.search(
            r"uvicorn|fastapi\[standard", server
        )
        way = f"of the main way through, beside {unit.path('tests/browser/test_start.py')}"
        self.first_test(unit, "browser tests", way)
        return ["pytest", "pytest-playwright", *["uvicorn"] * uvicorn]

    def young(self, unit: Unit) -> None:
        """New versions now wait. For a package that the project asks for directly and
        whose locked version is younger, take the one before."""
        lock = CHAIN["_load"](self.root / unit.path("uv.lock"))
        data = CHAIN["_load"](self.root / unit.path("pyproject.toml"))
        project = data.get("project") or {}
        lists = {"": project.get("dependencies")}
        for extra, rows in (project.get("optional-dependencies") or {}).items():
            lists[f" --optional {extra}"] = rows
        for group, rows in (data.get("dependency-groups") or {}).items():
            lists[" --dev" if group == "dev" else f" --group {group}"] = rows
        times = {}
        for package in lock.get("package") or []:
            files = [package.get("sdist") or {}, *(package.get("wheels") or [])]
            found = [f.get("upload-time") for f in files if isinstance(f, dict)]
            if found := [datetime.fromisoformat(t) for t in found if t]:
                name = CHAIN["_python_name"](str(package.get("name")))
                times[name] = min(found).timestamp()
        for flag, rows in lists.items():
            for row in rows if isinstance(rows, list) else []:
                name = CHAIN["_python_name"](row) if isinstance(row, str) else ""
                if not name or self.now - times.get(name, 0) >= WAIT:
                    continue
                # Without its version, which is too young: `fastapi[standard]>=0.169.1`.
                part = re.match(r"\s*([\w.-]+\s*(?:\[[^\]]*\])?)[^;]*(;.*)?", row)
                spec = "".join(p.strip() for p in part.groups("")) if part else name
                command = f"uv remove{flag} {name} && uv add{flag} {shlex.quote(spec)}"
                self.first.append(
                    f"{unit.typed(command)}: the version of {name} in uv.lock is younger "
                    "than three days, and new versions now wait. This takes the one before"
                )

    def pyproject(self, unit: Unit, tables: dict[str, str], project: bool) -> None:
        """Append the settings, but only when there are none for any of these tools. A
        tool with settings in another file gets them there, so that both are read."""
        name = unit.path("pyproject.toml")
        text = _read(self.root / name)
        for tool in list(tables):
            for file, section in ELSEWHERE.get(tool, {}).items():
                lines = _read(self.root / unit.path(file)).splitlines()
                if file in unit.names and (
                    not section or section in map(str.strip, lines)
                ):
                    edit = f"add what is missing of this to {unit.path(file)}, in the "
                    edit += f"form of that file:\n{tables.pop(tool)}"
                    (self.first if tool == "uv" else self.edits).append(edit)
                    break
        missing = [tool for tool in tables if f"tool.{tool}" not in unit.packages]
        other = unit.has(r"setup\.(?:py|cfg)|Pipfile|requirements\.txt")
        if not text and (project or not other):
            text = f'[project]\nname = "{unit.title()}"\nversion = "0.1.0"\n'
            text += 'requires-python = ">={}.{}"\n'.format(*sys.version_info)
        if tables and len(missing) == len(tables):
            parts = [text.rstrip("\n") + "\n"] if text else []
            self.write(name, "\n".join([*parts, *tables.values()]))
            return
        words = {"ruff": '"BLE"', "mypy": r"strict\s*=\s*true", "uv": "exclude-newer"}
        for tool, table in tables.items():
            if tool in missing or not re.search(words.get(tool, ""), _code(text)):
                edit = f"add what is missing of this to {name}:\n{table}"
                # New versions have to wait before a step takes an older one.
                (self.first if tool == "uv" else self.edits).append(edit)

    def go(self, unit: Unit) -> None:
        self.compiled(unit, "go.mod", f"go mod init {unit.title()}", "go mod download")
        self.add(unit, "lock file", "go mod tidy -diff", "FULL")

    def rust(self, unit: Unit) -> None:
        self.compiled(unit, "Cargo.toml", "cargo init", "cargo fetch --locked")
        self.ignored["target"] = None
        self.waiting(unit, ".cargo/config.toml")
        if "Cargo.lock" not in unit.names:  # --locked needs it
            self.packages.append(unit.typed("cargo generate-lockfile"))

    def compiled(self, unit: Unit, manifest: str, first: str, install: str) -> None:
        """Go and Rust bring their tools. Go gets two more as tools of its module."""
        if manifest not in unit.names:
            self.packages.append(unit.typed(first))
        tools = unit.tools({}, "")
        for command, (jobs, _) in tools.items():
            self.add(unit, " and ".join(jobs), command)
        text = unit.text(re.escape(manifest))
        missing = [
            tool
            for tool in GO_TOOLS
            if tool not in text and any(tool.rpartition("/")[2] in c for c in tools)
        ]
        if missing:
            step = unit.typed(f"go get -tool {' '.join(missing)} && go mod tidy")
            if "errcheck" in step:
                step += (
                    ". errcheck also names `defer f.Close()`: close a file that was only "
                    "read with `defer func() { _ = f.Close() }()`, and check the error of "
                    "Close after a write"
                )
            self.packages.append(step)
        self.install.append(unit.typed(install))
        texts = [_read(self.root / name) for name in unit.files]
        if not unit.tests and not any(map(SCAN["RUST_TEST_RE"].search, texts)):
            self.first_test(unit, "tests", f"one for {unit.language}")

    def tools_of_computer(self, unit: Unit) -> None:
        """PowerShell, Bicep, Dockerfile, Shell, .NET and Blood: their tools come with
        the computer, not with the packages of the project. This only names them."""
        for command, (jobs, _) in unit.tools({}, "").items():
            self.add(unit, " and ".join(jobs), command)
        for name, content in LANGUAGE_SETTINGS.get(unit.language, {}).items():
            self.settings(unit, name, content)
        folders, files = LANGUAGE_OUTPUT.get(unit.language, ("", ""))
        self.ignored |= dict.fromkeys(folders.split())
        self.ignored_files |= dict.fromkeys(files.split())
        if install := LANGUAGE_INSTALL.get(unit.language):
            self.install.append(unit.typed(install))
        tools = SCAN["LANGUAGE_TOOLS"][unit.language]
        for tool, how in tools:
            if not SCAN["_find_tool"](self.root, tool):
                self.first.append(f"install {tool}, which the checks need: {how}")
        icu = (
            "install the ICU library, without which .NET programs such as pwsh and bicep "
            f"do not start: {SCAN['ICU_INSTALL']}"
        )
        if SCAN["without_icu"](dict(tools)) and icu not in self.first:
            self.first.append(icu)
        if unit.language not in SCAN["NO_TESTS"] and not unit.tests:
            self.first_test(unit, "tests", FIRST_TESTS[unit.language])

    def text_check(self) -> None:
        """The checks of the text that every project gets, as far as the user wants them:
        whitespace and links."""
        jobs = [
            job
            for job, check in (
                ("whitespace", "whitespace check"),
                ("links", "link check"),
            )
            if _is_wanted(self.root, check)
        ]
        if jobs and not (self.root / TEXT_CHECK).exists():
            self.write(TEXT_CHECK, TEXT)
        for job in jobs:
            self.checks.append((job, f"python3 {TEXT_CHECK} {job}", "FAST", TOP))

    def unknown(self, unit: Unit) -> None:
        line = f"add the checks for {unit.language} to the table in {CHECK_FILE}"
        self.edits.append(f"{line}: format, linter, tests. This script knows none")

    def ignore_file(self) -> None:
        text = _read(self.root / ".gitignore")
        lines = {re.sub(r"^[*/]+|/?\s*$", "", line) for line in text.splitlines()}
        missing = [f"{name}/" for name in self.ignored if name not in lines]
        patterns = [line.strip().lstrip("/") for line in text.splitlines()]
        missing += [
            name
            for name in self.ignored_files
            if not any(
                fnmatch(name, p) or fnmatch(PurePosixPath(name).name, p)
                for p in patterns
                if p
            )
        ]
        if missing and text:
            names = " ".join(missing)
            self.edits.append(f"add to .gitignore, each in its own line: {names}")
        elif missing:
            self.write(".gitignore", "\n".join([*missing, ""]))

    def check_file(self) -> None:
        """Write scripts/check, or say which commands the one that is there lacks."""
        found = CHAIN["_check_files"](self.root)
        if not found:
            table = ""
            for name, command, when, folder in self.checks:
                place = "" if folder == TOP else f", {json.dumps(str(folder))}"
                row = f"{json.dumps(name)}, {json.dumps(command)}, {when}{place}"
                table += f"    ({row}),\n"
            install = " && ".join(dict.fromkeys(self.install)) or "the project's setup"
            text = CHECK.replace("@CHECKS@", table).replace("@INSTALL@", install)
            self.write(CHECK_FILE, text)
            (self.root / CHECK_FILE).chmod(0o755)
            if not (self.root / "scripts/.gitattributes").exists():
                # With the line ends of Windows it would not start.
                self.write("scripts/.gitattributes", "check text eol=lf\n")
            return
        text = raw = _code(_read(self.root / found[0]))
        for unit in self.units:  # it can call a script of package.json
            manifest = CHAIN["_load"](self.root / unit.path("package.json"))
            text += str(manifest.get("scripts"))
        text = re.sub(r"[\s\"',\\]+", " ", text)
        several = {row[3].split()[0] for row in (*NODE_MANAGERS, *PYTHON_MANAGERS)}
        several |= {"ruff", "go", "cargo", "dotnet", "bicep"}
        keys = []
        for _, command, _, _ in self.checks:
            first, second, *more = [*command.split(), "", ""]
            if first == "blood":  # its job comes after the store
                first = f"blood {command.split()[-1]}"
            elif first in several:  # one tool for several jobs
                first = more[0] if second == "run" else f"{first} {second}"
            elif first == "pwsh":  # the command of PowerShell that it runs
                first = re.findall(r"\w+-\w+", command)[0]
            elif first == "python3":  # such as scripts/check_text.py links
                first = f"{PurePosixPath(second).name} {more[0]}"
            keys.append(f"{first} {more[0]}" if first == "go tool" else first)
        missing = []
        for (name, command, _, folder), first in zip(self.checks, keys, strict=True):
            # A row of this name with the bare tool, such as `pytest`, which runs the
            # browser tests too.
            row = rf"[\"']{re.escape(name)}[\"']\s*,\s*[\"']{re.escape(first)}[\"']"
            if keys.count(first) > 1 and command != first and re.search(row, raw):
                missing.append(f"\n- {name}: change `{first}` to `{command}`")
                continue
            if keys.count(first) > 1:  # such as pytest for the browser tests too
                first = command
                for option, _ in LEAVE_OUT.values():  # an older row has none
                    first = first.removesuffix(f" {option}")
                first = re.sub(r"[\s\"',\\]+", " ", first).strip()
            other = "|--locked" if first == "uv lock" else ""
            ran = re.search(rf"(?<![\w-]){re.escape(first)}(?![\w-]){other}", text)
            # A part in a folder that came later, such as server/, has no rows yet.
            here = rf"(?<![\w/.-]){re.escape(folder.as_posix())}(?![\w/.-])"
            if not ran or (folder != TOP and not re.search(here, text)):
                missing.append(f"\n- {name}: `{command}`")
        if missing:
            line = f"add to {found[0]} what it does not run yet:"
            if "{" in "".join(missing):
                line += (
                    " ({a,b} stands for the files of these names that Git knows, new "
                    "ones too, and !name leaves some out)"
                )
            self.edits.append(line + "".join(missing))


def update(root: Path) -> int:
    """Put the check of this version around the table of the project, unless the project
    has changed more of it than that."""
    path = _to_write(root, CHECK_FILE)
    text = _read(path)
    parts = SCAN["check_parts"](text)
    if not parts:
        print(f"nothing written: {CHECK_FILE} is not one that this setup wrote")
        return 1
    digest, table, install = parts
    new = CHECK.replace("@CHECKS@", table).replace("@INSTALL@", install)
    if text == new:
        print(f"unchanged: {CHECK_FILE} is of this version")
    elif digest not in SCAN["OLD_CHECKS"]:
        print(
            f"kept: {CHECK_FILE} has changes of this project outside its table. To get "
            "this version, give it another name, run `setup`, put your table and your "
            "changes into the new one, and remove the old one"
        )
        return 1
    else:
        path.write_text(new, encoding="utf-8")
        print(
            f"written: {CHECK_FILE}. Your table stayed. It remembers each check that "
            f"passed: run `./{CHECK_FILE} --full` twice to see it"
        )
    return 0


def setup(root: Path, is_git: bool, asked: list[str]) -> int:
    _to_write(root, CHECK_FILE)  # stops before anything is written
    # Each command below is for the root, and the session can be in an inner folder.
    there = "" if Path.cwd() == root else f", after `cd {shlex.quote(str(root))}`"
    left_to_do = f"\nLeft to do, in this order{there}:"
    files, _ = SCAN["list_files"](root, is_git)
    known = [*SCAN["LINTERS"], *SCAN["OTHER_LANGUAGES"]]
    languages = SCAN["_main_languages"](files, known, root=root) or [
        language for name in files if (language := _manifest(name))
    ]
    # Documents alone get the checks of their text; those of this setup do not count.
    texts = MARKDOWN in asked or any(map(SCAN["_is_own_document"], files))
    asked = [language for language in asked if language != MARKDOWN]
    languages = list(dict.fromkeys([*languages, *asked]))
    if not languages and not texts:
        raise PipelineError(
            "there is no source file and no manifest here yet. Name the language that "
            "comes, for example `setup --language TypeScript`"
        )
    units = _units(root, files, languages)
    for unit in units:  # a new project moves to npm before anything is written
        manifest = CHAIN["_load"](root / unit.path("package.json"))
        version = str(manifest.get("packageManager")).partition("@")[2]
        yarn = (
            "yarn.lock" in unit.names
            or str(manifest.get("packageManager"))[:5] == "yarn@"
        )
        if unit.language == JS and yarn and _yarn_1(root, unit, version):
            if not _old_files(root):
                again = "rm -rf yarn.lock node_modules"
                if version:  # else this step would come back each time
                    again += " && npm pkg delete packageManager"
                again = unit.typed(again)
                print(
                    f"{left_to_do}\n1. Yarn 1 lets new versions in at once. "
                    f"Move to npm now: `{again}`, then run this setup again"
                )
                return 0
    made = Setup(root, units, time.time())
    chain = f"python3 {SKILLS}/delivery-pipeline/supply_chain.py setup --hook --no-next"
    # What needs a repository is left out when the user does not want one.
    no_git = not is_git and not _is_wanted(root, "Git")
    steps = [] if no_git else ["git init", chain]
    if is_git:
        sys.stdout.flush()
        script = [sys.executable, "-B", HERE / "supply_chain.py", *chain.split()[2:]]
        done = subprocess.run(script, cwd=root, check=False)  # noqa: S603 - our own script
        steps = [f"correct what it says above, then {chain}"] * (done.returncode > 0)
    # The hook of this setup comes with these steps or is there; one of the project's own
    # needs no step here.
    hook_text = _read(root / CHAIN["HOOK_FILE"])
    ours = not no_git and (not hook_text or "supply_chain.py" in hook_text)
    steps += made.first + made.packages + made.once + made.edits
    steps += [f"write a first test that can fail: {text}" for text in made.tests]
    if made.users:
        users = (
            "has the server users? Then write a test that calls every route without a "
            "login and expects a refusal, and one that shows that a second user cannot "
            "read or change the data of the first"
        )
        if routes := ", ".join(hint for hint in made.users if hint):
            users += f". The first can take the routes from {routes}"
        steps.append(users)
    hook = CHAIN["HOOK_ON"]
    environment = _read(root / "ENVIRONMENT.md")
    if ours and hook not in environment:
        line = f"`Once after cloning: {hook}`"
        steps.append(
            f"add to ENVIRONMENT.md: {line}"
            if environment
            else f"write ENVIRONMENT.md as {GUIDE} says, with the line {line}"
        )
    if ours and _git(root, "config", "core.hooksPath") != ".githooks":
        steps.append(hook)
    correct = "".join(f"; `{text}` corrects the format" for text in made.format)
    correct += "".join(f". {note}" for note in dict.fromkeys(made.notes))
    if made.excuses:
        correct += (
            ". Do old files fail a new check? Excuse each finding where it stands, all "
            f"at once: {'; '.join(dict.fromkeys(made.excuses))}"
        )
    steps.append(f"./{CHECK_FILE} --full, and correct what it names{correct}")
    print(left_to_do)
    for number, text in enumerate(steps, 1):
        print(f"{number}. " + text.rstrip("\n").replace("\n", "\n   "))
    # Each proof runs once, on the files of the end: with a contract, through it.
    proofs = [f"`python3 {SKILLS}/delivery-pipeline/pipeline.py prove`"]
    files = SCAN["list_files"](root, is_git)[0]
    packages = any(SCAN["has_packages"](root, name.as_posix()) for name in files)
    scan = not no_git and _is_wanted(root, "vulnerability scan")
    if (packages or made.packages) and scan:
        proofs.insert(0, "`python3 scripts/supply_chain.py --worktree`")
    print(
        f"Then prove the pipeline, once and after the steps above: {' and '.join(proofs)}"
        ". With a contract, run each as `python3 "
        f"{SKILLS}/agentic-code-qa/contract.py run <slug> <criterion> -- <command>`, "
        "for the criterion that `contract.py new` adds in a new project."
    )
    return 0


# `pipeline.py prove` -------------------------------------------------------------------

LIMIT = 600  # seconds for one run of the check
# The line in which scripts/check names a check that failed; .prime/agent/mistakes.json
# can name another one.
FAILED_LINE = "^FAILED  {check}: "
COLORS = r"\x1b(?:\[[0-9;]*m|\]8;.*?(?:\x07|\x1b\\))"  # and links
# Language, kind of mistake, a file that has only this mistake and is in order for every
# formatter, and what usually lets it through. The first one of a language has no mistake.
# "\t" is the indentation; a semicolon at the end of a line goes if the project has none.
SAMPLES = _rows(r"""
JavaScript/TypeScript  -  export const canary = 1;\n
JavaScript/TypeScript  types  export const canary: string = 1;\n  the check has to run the type checker, and a tsconfig*.json has to include the folder; when tsconfig.json has "references", that is `tsc -b --noEmit`, because `tsc --noEmit` checks nothing then
JavaScript/TypeScript  strict types  export const canary = (one, two) => [two, one];\n  each tsconfig*.json needs "strict": true; when tsconfig.json has "references", use `tsc -b --noEmit`
JavaScript/TypeScript  linter  export const canary = 1;\ndebugger;\n  warnings have to fail too: biome needs --error-on-warnings, oxlint --deny-warnings, eslint --max-warnings 0; beside ESLint, biome needs the rule noDebugger
JavaScript/TypeScript  format  export const canary=1;\n
JavaScript/TypeScript  swallowed errors  export const canary = 1;\ntry {\n\tcanary.toFixed();\n} catch {}\n  biome needs the rule noEmptyBlockStatements, oxlint and eslint "no-empty": "error"
JavaScript/TypeScript  unawaited promises  export const canary = () => Promise.resolve(1);\ncanary();\n  biome needs the rule noFloatingPromises, oxlint --type-aware with the package oxlint-tsgolint and "typescript/no-floating-promises": "error", eslint "@typescript-eslint/no-floating-promises": "error"
JavaScript/TypeScript  unawaited library promises  import { readFile } from "node:fs/promises";\nexport const canary = () => readFile("canary.txt");\ncanary();\n  oxlint --type-aware with the package oxlint-tsgolint and "typescript/no-floating-promises": "error" stops promises that a library returns; biome's noFloatingPromises misses library promises, and eslint needs "@typescript-eslint/no-floating-promises": "error"
JavaScript/TypeScript  swallowed promise errors  export const canary = () => Promise.resolve(1).catch(() => {});\n  biome needs the rule noEmptyBlockStatements, oxlint and eslint "no-empty-function": "error"
JavaScript/TypeScript  commands built from input  import { execSync } from "node:child_process";\n\nexport const canary = (name = "") => execSync(`ls ${name}`);\n  biome needs the plugin scripts/no-shell.grit, which `pipeline.py setup` writes
Python  -  CANARY = 1\n
Python  types  CANARY: str = 1\n
Python  strict types  def canary(value):\n\treturn value\n  mypy needs `strict = true`, pyright `typeCheckingMode = "strict"`; with ty, add "ANN" to extend-select of ruff
Python  linter  import os\n\nCANARY = 1\n
Python  format  CANARY=1\n
Python  swallowed errors  def canary() -> None:\n\ttry:\n\t\tinput()\n\texcept Exception:\n\t\tpass\n  ruff needs the rules S110 and BLE001
Python  commands built from input  import subprocess\n\n\ndef canary(name: str) -> None:\n\tsubprocess.run(f"ls {name}", shell=True, check=True)\n  ruff needs the rule S602
Go  -  package x\n\n// Canary is fine.\nvar Canary = 1\n
Go  types  package x\n\n// Canary has the wrong type.\nvar Canary string = 1\n
Go  linter  package x\n\nimport "os"\n\n// Canary has an empty branch.\nfunc Canary() {\n\tif err := os.Remove("x"); err != nil {\n\t}\n}\n  go vet does not see an empty branch; staticcheck with SA9003 does
Go  format  package x\n\n// Canary has no spaces.\nvar Canary=1\n  gofmt -l ends with 0 also when it names files: the check has to look at what it prints
Go  swallowed errors  package x\n\nimport "os"\n\n// Canary does not look at the error of Close.\nfunc Canary() {\n\tfile, err := os.Create("x")\n\tif err != nil {\n\t\treturn\n\t}\n\tfile.Close()\n}\n  the check needs `go tool errcheck`, which `pipeline.py setup` adds, without a list that leaves out Close
Rust  -  fn main() {}\n
Rust  types  fn main() {\n\tlet _canary: i32 = true;\n}\n
Rust  linter  fn main() {\n\treturn;\n}\n  clippy needs `-- -D warnings`
Rust  format  fn main(){}\n
PowerShell  -  function Get-Canary {\n\t1\n}\n
PowerShell  swallowed errors  function Get-Canary {\n\ttry {\n\t\tGet-Item canary\n\t} catch {}\n}\n  Invoke-ScriptAnalyzer needs -EnableExit, and its settings need the severity Warning, which has PSAvoidUsingEmptyCatchBlock
Bicep  -  output canary int = 1\n
Bicep  types  output canary int = 'one'\n
Bicep  linter  var canary = 1\n\noutput one int = 1\n  bicep lint fails only for errors: bicepconfig.json needs "no-unused-vars": {"level": "error"}, which `pipeline.py setup` writes
Dockerfile  -  FROM scratch\n
Dockerfile  linter  FROM scratch\nMAINTAINER canary\n  the check needs hadolint for each Dockerfile, also for *.Dockerfile
Shell  -  #!/bin/sh\necho canary\n
Shell  linter  #!/bin/sh\n[ -n $CANARY ] && echo canary\n  the check needs shellcheck for each *.sh file
.NET  -  public static class Canary\n{\n\tpublic const int Value = 1;\n}\n
.NET  types  public static class Canary\n{\n\tpublic const int Value = "one";\n}\n
.NET  linter  public static class Canary\n{\n\tpublic static int Value()\n\t{\n\t\tvar unused = 1;\n\t\treturn 2;\n\t}\n}\n  warnings have to fail too, also after an earlier build: `dotnet build --no-incremental -warnaserror`
.NET  format  public static class Canary\n{\npublic const int Value = 1;\n}\n  the check needs `dotnet format whitespace --folder --verify-no-changes`
Blood  -  namespace x\n\npub fn canary() -> i64 {\n\t1\n}\n
Blood  types  namespace x\n\npub fn canary() -> i64 {\n\t"one"\n}\n
Blood  linter  namespace x\n\npub fn canary() -> i64 {\n\tlet unused: i64 = 1\n\t2\n}\n  the check needs `blood lint`, which fails for each finding
""")
LANGUAGE_SAMPLES = {row[0] for row in SAMPLES}
NO_TOOL = (
    "the check has to run a tool for it, and to fail when that finds something or is not "
    "installed; a comment is no check, and a shell script needs `set -eu`"
)


@dataclass(frozen=True)
class Mistake:
    name: str  # as behind "Not wanted:"
    file: PurePosixPath  # a new one
    text: str
    clean: str = ""  # the same file without the mistake
    hint: str = NO_TOOL


def _style(text: str) -> tuple[str, str]:
    """The indentation in this code, and how its statements end in JavaScript."""
    ends = re.findall(r"(?m)^(?:import|export|const|let)\b.*[^\s{(\[,=>;](;?)$", text)
    spaces = [len(found) for found in re.findall(r"(?m)^( {2,8})[^\s*]", text)]
    tabs = len(re.findall(r"(?m)^\t+\S", text))
    indent = "\t" if tabs > len(spaces) else " " * min(spaces, default=0)
    return indent, ";" if ends.count(";") * 2 >= len(ends) else ""


def _package(root: Path, folder: PurePosixPath) -> PurePosixPath:
    """The nearest folder with a manifest, or the root."""
    for place in (folder, *folder.parents):
        if any((root / place / name).is_file() for name in MANIFESTS):
            return place
    return TOP


def _places(
    root: Path, files: list[PurePosixPath], language: str
) -> list[PurePosixPath]:
    """A new file in each of the two folders with the most source files of a language."""
    head = SCAN["GENERATED_HEAD"]
    sources = _sources(files, language)
    own = [
        name
        for name in sources
        if not SCAN["_is_unseen"](name)
        and SCAN["DEV_DIRS"].isdisjoint(name.parts[:-1])
        and not SCAN["GENERATED_RE"].search(_read(root / name)[:head])
    ]
    own = own or [name for name in sources if not _is_test(root, name)] or sources
    if language == JS:  # the larger part of a project with both; else .vue and the like
        parts = [
            [n for n in own if re.search(rf"\.[mc]?{k}sx?$", n.name)] for k in "tj"
        ]
        own = max(parts, key=len) or own
    folders = Counter(name.parent for name in own)
    order = sorted(folders, key=lambda f: (-folders[f], len(f.parts), f))
    tops: dict[tuple[str, ...], PurePosixPath] = {}
    for folder in order:  # the largest one of each top folder, such as src/ and server/
        tops.setdefault(folder.parts[:1], folder)
    order = list(tops.values())[:4]
    if language == RUST:  # Cargo finds a new file by itself only in some folders
        return [_package(root, folder) / "src/bin/canary.rs" for folder in order[:1]]
    found = []
    for folder in order:
        if language == DOCKER:  # most have no suffix
            found.append(folder / "canary.Dockerfile")
            continue
        endings = Counter(name.suffix for name in own if name.parent == folder)
        ending = endings.most_common(1)[0][0]
        if language == JS:
            ending = ending.rstrip("x") if re.search("[tj]sx?$", ending) else ".ts"
        found.append(folder / f"canary{ending}")
    return found


def _planted(root: Path, file: PurePosixPath, language: str) -> dict[str, list[str]]:
    """The new file with each kind of mistake, in the style of the files beside it, and
    what usually lets it through."""
    beside = sorted((root / file.parent).glob("*"))[:200] if language != RUST else []
    endings = (file.suffix, f"{file.suffix}x", ".vue", ".svelte", ".astro")
    text = "\n".join(_read(path) for path in beside if path.suffix in endings)
    indent, end = _style(text)
    indent = indent or {JS: "  ", GO: "\t"}.get(language, "    ")
    old = re.search(r"\brequire\(|\bmodule\.exports\b", text)
    old = old and not re.search(r"(?m)^(?:import|export)\b", text)
    samples = {}
    for kind, sample, *hint in (row[1:] for row in SAMPLES if row[0] == language):
        sample = sample.replace(r"\n", "\n").replace(r"\t", indent)
        if language == GO:
            sample = sample.replace("package x", _go_package(text))
        if language == BLOOD:
            sample = sample.replace("namespace x", _blood_namespace(root, file, text))
        if language == DOTNET:
            sample = _in_namespace(sample, text, indent)
        if language == JS and file.suffix.endswith("js"):
            sample = re.sub(r"(.*): string", r"/** @type {string} */\n\1", sample)
            if old:
                sample = sample.replace("export ", "") + "exports.canary = canary;\n"
                sample = re.sub(
                    r"import (.+) from (.+);", r"const \1 = require(\2);", sample
                )
        if language == JS:
            sample = sample.replace(";\n", f"{end}\n")
        samples[kind] = [sample, *hint]
    return samples


def _go_package(text: str) -> str:
    found = re.search(r"(?m)^package \w+", text)
    return found[0] if found else "package main"


def _blood_namespace(root: Path, file: PurePosixPath, text: str) -> str:
    """The namespace of the files beside, or else the name of the package."""
    found = re.search(r"(?m)^namespace [\w.]+", text)
    package = _read(root / _package(root, file.parent) / "package.blood")
    name = re.search(r'\bname\s*:\s*"([\w.-]+)"', package)
    return found[0] if found else f"namespace {name[1] if name else 'app'}"


def _in_namespace(code: str, text: str, indent: str) -> str:
    """C# code in the namespace of the files beside, in the form that they use."""
    found = re.search(r"(?m)^\ufeff?namespace\s+([\w.]+)\s*(;)?", text)
    if not found:
        return code
    if found[2]:
        return f"namespace {found[1]};\n\n{code}"
    lines = code.splitlines(keepends=True)
    inner = "".join(indent + line if line.strip() else line for line in lines)
    return f"namespace {found[1]}\n{{\n{inner}}}\n"


def _dotnet_test(text: str, indent: str) -> str:
    """A failing test of the framework that the tests beside use."""
    framework = "Xunit.Fact"
    if "TestMethod" in text:
        framework = "Microsoft.VisualStudio.TestTools.UnitTesting.TestMethod"
    elif re.search(r"\[(?:NUnit\.Framework\.)?Test(?:Case)?\b", text):
        framework = "NUnit.Framework.Test"
    test = f"{indent}[{framework}]\n{indent}public void Canary() => "
    test += 'throw new System.InvalidOperationException("canary");\n'
    code = f"public class CanaryTests\n{{\n{test}}}\n"
    if "TestMethod" in framework:
        code = f"[{framework.replace('TestMethod', 'TestClass')}]\n{code}"
    return _in_namespace(code, text, indent)


def _new_test(name: str) -> str:
    """A new test file with the same pattern: app.test.ts -> canary.test.ts."""
    stem, dot, rest = name.partition(".")
    if re.fullmatch(r"tests?", stem):
        return f"{stem}{'-' if rest.endswith('js') else '_'}canary{dot}{rest}"
    begin = re.match(r"test[-_](?=.)", stem)
    end = re.search(r"[-_](?:test|spec)$", stem)
    return f"{begin[0] if begin else ''}canary{end[0] if end else ''}{dot}{rest}"


def _failing_tests(
    root: Path, files: list[PurePosixPath], language: str
) -> list[Mistake]:
    """A new failing test for each kind of test file: by its folder and its name. In
    JavaScript also a skipped one, which only a linter sees."""
    kinds: dict[Any, list[PurePosixPath]] = {}
    of_language = [name for name in files if SCAN["language_of"](name) == language]
    for name in of_language:
        if SCAN["_is_sample"](name):
            continue
        if language == RUST:
            if SCAN["RUST_TEST_RE"].search(_read(root / name)):
                kinds.setdefault(RUST, []).append(name)
        elif _is_test(root, name, by_name=True):
            parts = name.parts[:-1]
            depth = [n for n, part in enumerate(parts) if part in TEST_DIRS]
            # Beside the sources, one folder of each package is enough.
            package = _package(root, name.parent)
            folder = parts[: depth[0] + 2] if depth else package
            kind = GO if language == GO else (folder, _new_test(name.name))
            kinds.setdefault(kind, []).append(name)
    found, skipped = [], []
    for names in sorted(kinds.values(), key=len, reverse=True)[:8]:
        name = min(names, key=lambda n: (len(n.parts), n))
        file, text = name.with_name(_new_test(name.name)), _read(root / name)
        if language == JS:  # a copy of the test, because that passes the other checks
            skip = re.sub(r"(?m)^(\s*)(test|it)\(", r"\1\2.skip(", text, count=1)
            if skip != text and not skipped:
                hint = (
                    "biome needs the rule noSkippedTests, also beside oxlint, which sees "
                    "only tests that come from vitest or jest"
                )
                skipped.append(
                    Mistake(f"skipped tests for {JS}", file, skip, text, hint)
                )
            text = text.rstrip("\n") + f"\nthrow new Error(){_style(text)[1]}\n"
        elif language == PYTHON:
            text = "raise AssertionError\n"
        elif language == GO:
            text = f'{_go_package(text)}\n\nimport "testing"\n\n'
            text += "func TestCanary(t *testing.T) {\n\tt.Fatal()\n}\n"
        elif language == POWERSHELL:
            text = "Describe 'canary' {\n    It 'fails' {\n"
            text += "        $true | Should -BeFalse\n    }\n}\n"
        elif language == DOTNET:
            text = _dotnet_test(text, _style(text)[0] or "    ")
        elif language == BLOOD:
            indent = _style(text)[0] or "    "
            file = name.with_name("canary_tests.blood")
            text = f'{_blood_namespace(root, name, text)}\n\ntest "canary" {{\n'
            text += f"{indent}let one: i64 = 1\n{indent}assert one == 2\n}}\n"
        else:
            file = _package(root, name.parent) / "tests/canary.rs"
            text = "#[test]\nfn canary() {\n    panic!();\n}\n"
        hint = f"the command for the tests does not run a new {file}"
        package = _package(root, name.parent)
        if language == PYTHON and (root / package / "manage.py").is_file():
            if not (root / file.parent / "__init__.py").is_file():
                hint += (
                    "; `manage.py test` finds tests only in a folder with __init__.py"
                )
        found.append(Mistake("tests", file, text, hint=hint))
    return found + skipped


def _mistakes(
    root: Path, files: list[PurePosixPath], language: str
) -> list[list[Mistake]]:
    """Each mistake for a language, in the places where it is planted."""
    places = [(p, _planted(root, p, language)) for p in _places(root, files, language)]
    kinds = [row[1] for row in SAMPLES if row[0] == language][1:] if places else []
    found = []
    for kind in kinds:
        name = f"{kind} for {language}"
        found.append(
            [Mistake(name, p, s[kind][0], s["-"][0], *s[kind][1:]) for p, s in places]
        )
    return found + [[test] for test in _failing_tests(root, files, language)]


def _text_mistakes(check: str) -> list[list[Mistake]]:
    """The mistakes in the text of any project, and a secret when the check itself looks
    for secrets: the hook of this setup plants one of its own each time. They have the
    names of their checks in the scan, as "Not wanted:" has them."""
    command = f"python3 {TEXT_CHECK}"
    found = [
        Mistake(
            "whitespace check",
            PurePosixPath("canary.txt"),
            "Canary, with a space at the end \n",
            "Canary\n",
            f"the check needs `{command} whitespace`, which `pipeline.py setup` writes",
        ),
        Mistake(
            "link check",
            PurePosixPath("canary.md"),
            "# Canary\n\n[Canary](canary-missing.md)\n",
            "# Canary\n\n[Canary](canary.md)\n",
            f"the check needs `{command} links`, which `pipeline.py setup` writes",
        ),
    ]
    if re.search(SCAN["SCANS"]["secret scan"], _code(check), re.I):
        # Built here, so that no file of this setup has one.
        letters = string.ascii_letters + string.digits
        token = "ghp_" + "".join(secrets.choice(letters) for _ in range(36))
        hint = (
            "the secret scan of the check has to look at the files as they are, new "
            "ones too, such as `python3 scripts/supply_chain.py --worktree`"
        )
        found.append(
            Mistake(
                "secret scan",
                PurePosixPath("canary-token.txt"),
                f"{token}\n",
                hint=hint,
            )
        )
    return [[mistake] for mistake in found]


def _declared(root: Path) -> tuple[str, list[dict[str, str]]]:
    """The line of a failed check and the mistakes that the project declares, each with a
    file inside the project. Raises when one cannot be planted as it is written."""
    path, name = root / MISTAKES, MISTAKES
    if not path.is_file():
        return FAILED_LINE, []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError) as exc:
        raise PipelineError(f"{name} is no JSON: {exc}") from None
    data = data if isinstance(data, dict) else {}
    line, mistakes = data.get("failed_line", FAILED_LINE), data.get("mistakes")
    try:
        if not isinstance(line, str) or line.count("{check}") != 1:
            raise re.error("it needs {check} once")
        re.compile(line.replace("{check}", "x"))
    except re.error as exc:
        raise PipelineError(f'"failed_line" in {name}: {exc}') from None
    if not isinstance(mistakes, list) or not mistakes:
        raise PipelineError(f'{name} needs "mistakes", a list of at least one')
    for number, mistake in enumerate(mistakes, 1):
        keys = set(mistake) if isinstance(mistake, dict) else set()
        texts = isinstance(mistake, dict) and all(
            isinstance(value, str) and (value or key == "with")
            for key, value in mistake.items()
        )
        if not texts or keys not in (
            {"name", "check", "file", "text"},
            {"name", "check", "file", "replace", "with"},
        ):
            raise PipelineError(
                f'mistake {number} in {name} needs "name", "check" and "file", and '
                'either "text" for a new file or "replace" and "with", each a text'
            )
        file = PurePosixPath(mistake["file"])
        place = root / file
        if (
            file.is_absolute()
            or ".." in file.parts
            or not place.resolve().is_relative_to(root.resolve())
        ):
            raise PipelineError(f"{file} of mistake {number}: no file of the project")
        if "text" in mistake and (place.exists() or place.is_symlink()):
            raise PipelineError(
                f'{file} of mistake {number} is there already: use "replace" for it'
            )
        if "replace" in mistake and _read(place).count(mistake["replace"]) != 1:
            raise PipelineError(
                f'"replace" of mistake {number} has to be in {file} exactly once'
            )
    return line, mistakes


def _copy(root: Path, copy: Path) -> None:
    """Copy the project with its ignored files, which hold its tools. Nothing in the copy
    leads back into the project: no link, no Python environment and no Git directory."""

    def own_git(folder: str, names: list[str]) -> list[str]:
        return [name for name in names if name == ".git" and Path(folder) == root]

    try:
        shutil.copytree(root, copy, symlinks=True, ignore=own_git)
    except shutil.Error as exc:  # such as a pipe, or what the check cannot read either
        if "Errno 28" in str(exc):
            raise PipelineError(
                f"no room for a copy of the project in {copy.parent.parent}. Set TMPDIR "
                "to a folder on a larger disk"
            ) from None
    old, new = os.fsencode(root), os.fsencode(copy)
    for folder, folders, names in os.walk(copy):
        for path in (Path(folder, name) for name in (*folders, *names)):
            if path.is_symlink():
                link = os.readlink(path)
                goal = Path(
                    os.path.normpath(root / path.parent.relative_to(copy) / link)
                )
                goal = goal if goal.is_relative_to(root) else goal.resolve()
                if goal.is_relative_to(root):
                    goal = copy / goal.relative_to(root)
                path.unlink()
                path.symlink_to(goal)
            elif (
                path.suffix == ".pth"
                or path.parent.name in ("bin", ".bin")
                or path.name.startswith(("__editable__", ".env"))
            ):
                # Such as `#!/project/.venv/bin/python` in the first line, the code of an
                # editable install, or the path of a database.
                if path.is_file() and path.stat().st_size < SCAN["MAX_READ"]:
                    data = path.read_bytes()
                    if old in data and b"\0" not in data:
                        path.write_bytes(data.replace(old, new))
    if (root / ".git").exists():
        _copy_git(root, copy)


def _copy_git(root: Path, copy: Path) -> None:
    """Give the copy a Git directory that reads the objects of the project where they are."""
    own = Path(_git(root, "rev-parse", "--absolute-git-dir"))
    shared = Path(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))

    def left_out(folder: str, names: list[str]) -> set[str]:
        top = {"objects", "worktrees", "lfs"} if Path(folder) == shared else set()
        return {name for name in names if name in top or name.endswith(".lock")}

    target = copy / ".git"
    shutil.copytree(shared, target, symlinks=True, ignore=left_out)
    for name in ("HEAD", "index"):  # a linked worktree has its own
        if (own / name).is_file():
            shutil.copy2(own / name, target / name)
    (target / "objects/info").mkdir(parents=True)
    (target / "objects/info/alternates").write_text(f"{shared / 'objects'}\n")
    # In a submodule this leads to nowhere from here, so Git cannot open the copy. A
    # sparse checkout has it in the second file.
    for name in ("config", "config.worktree"):
        file = str(target / name)
        _git(copy.parent, "config", "--file", file, "--unset-all", "core.worktree")
    _git(copy, "config", "core.fsmonitor", "false")


TRIAL = "prime-pipeline-"  # the folder of a trial, with the copy in it
# Beside the copy: locked while the trial runs, however it ends, and there until the
# copy is gone.
RUNNING = ".prime-pipeline-running"
MOUNTS = Path("/proc/self/mountinfo")  # only Linux has it
DOCKER_LIMIT = 30  # seconds for one command, as no stop ends the cleanup


def _mark_running(folder: Path) -> Any:
    """Lock the folder of a trial. The system ends that with the program."""
    new = folder / f"{RUNNING}.new"
    mark = new.open("w")
    with contextlib.suppress(OSError):  # a file system without locks: nobody removes it
        fcntl.flock(mark, fcntl.LOCK_EX | fcntl.LOCK_NB)
        new.rename(folder / RUNNING)
    return mark


def _remove_killed_trials() -> None:
    """Remove the copies of trials that had no time to do it: a copy has all files of a
    project, also .env, and /tmp is often in memory."""
    for folder in Path(tempfile.gettempdir()).glob(f"{TRIAL}*"):
        try:
            if folder.is_symlink() or folder.stat().st_uid != os.getuid():
                continue
            with (folder / RUNNING).open() as mark:
                fcntl.flock(mark, fcntl.LOCK_EX | fcntl.LOCK_NB)
                for copy in folder.iterdir():
                    if copy.is_dir() and not copy.is_symlink():
                        env = dict(os.environ)
                        _remove_containers(copy, folder.name, env, killed=True)
                if _remove_copy(folder):
                    print(f"removed {folder}, the copy of a trial that was killed")
        except OSError:  # it runs, or an older version made it
            continue


def _remove_copy(folder: Path) -> bool:
    """Remove the folder of a trial. Its mark goes last, so that the next trial finds
    what is left when this one is killed before the end."""
    place = re.sub(r"[\\\s]", lambda m: f"\\{ord(m[0]):03o}", str(folder.resolve()))
    if MOUNTS.exists() and f" {place}/" in MOUNTS.read_text(errors="replace"):
        print(
            f"note: the copy in {folder} stays, because a check mounted something in "
            "it. Unmount that; the next trial removes the copy then"
        )
        return False
    for copy in folder.iterdir():
        if copy.name == RUNNING:
            continue
        if copy.is_symlink() or not copy.is_dir():
            with contextlib.suppress(OSError):
                copy.unlink()
            continue
        for inside, folders, _ in os.walk(copy):
            for path in (Path(inside), *(Path(inside, name) for name in folders)):
                # Nothing in a folder without this can go, such as Go's modules.
                with contextlib.suppress(OSError):
                    if not path.is_symlink() and path.stat().st_mode & 0o700 != 0o700:
                        path.chmod(0o700)
        shutil.rmtree(copy, ignore_errors=True)
    if any(path.name != RUNNING for path in folder.iterdir()):
        print(  # such as files that a container wrote
            f"note: the copy in {folder} is still there. It has the files of the "
            "project, also .env. Remove it yourself; files that a container wrote can "
            "need sudo"
        )
        return False
    shutil.rmtree(folder, ignore_errors=True)
    return True


def _remove_containers(
    copy: Path, project: str, env: dict[str, str], *, killed: bool = False
) -> None:
    """Remove what docker compose made for the copy: only what has the label of the
    copy's own project. A volume with a fixed name keeps the label of its project,
    and an image built for it has the label too."""
    if not shutil.which("docker") or not _has_compose(copy):
        return

    def docker(*args: str) -> str | None:
        """What a docker command prints, or None when it fails."""
        done = subprocess.run(  # noqa: S603 - a fixed command with ids that docker gave
            ["docker", *args],  # noqa: S607 - the docker of the project
            env=env,
            capture_output=True,
            text=True,
            check=False,
            start_new_session=True,  # Ctrl+C in the terminal does not end it
            timeout=DOCKER_LIMIT,
        )
        return done.stdout if done.returncode == 0 else None

    label = f"label=com.docker.compose.project={project}"
    left = []
    try:
        for kind, listed, removed in (
            ("container", ("ls", "--all"), ("rm", "--force", "--volumes")),
            ("network", ("ls",), ("rm",)),
            ("volume", ("ls",), ("rm", "--force")),
            ("image", ("ls",), ("rm", "--force")),
        ):
            found = docker(kind, *listed, "--quiet", "--filter", label)
            if found is None and killed:
                raise subprocess.SubprocessError
            ids = (found or "").split()
            if killed and kind == "volume":
                # The project itself can use one with a fixed name since then.
                fixed = [name for name in ids if not name.startswith(project)]
                ids = [name for name in ids if name not in fixed]
                if fixed:
                    print(
                        f"note: a killed trial made the Docker volume {' '.join(fixed)}."
                        " It stays, because your project can use it by now"
                    )
            if ids and docker(kind, *removed, *ids) is None:
                left.append(f"{kind} {' '.join(ids)}")
    except subprocess.SubprocessError:
        print(
            "note: Docker did not answer, so containers of a trial can be left. "
            f"`docker ps --all --filter {label}` shows them"
        )
    if left:
        print(f"note: remove what the check started yourself: {'; '.join(left)}")


class Proof:
    """Runs the check in a copy of the project."""

    def __init__(self, root: Path, copy: Path, command: list[str]) -> None:
        self.copy = copy
        self.commands = {"--full": command, "fast": command[:-1]}
        path = re.compile(re.escape(str(root)) + r"(?![\w.-])")
        self.env = {
            key: path.sub(lambda _: str(copy), value)
            for key, value in os.environ.items()
            if not key.startswith("GIT_")
        }
        self.clean: dict[tuple[str, PurePosixPath], tuple[bool, set[str]]] = {}
        files = CHAIN["_check_files"](copy)
        self.check_text = "".join(_read(copy / name) for name in files)
        # Containers of the copy get names of their own, not those of the project, and
        # Poetry takes the environment in the copy, not one in its cache.
        self.env["COMPOSE_PROJECT_NAME"] = copy.parent.name
        self.env["POETRY_VIRTUALENVS_IN_PROJECT"] = "true"
        # A check that scripts/check remembers would not run on the planted mistakes.
        self.env["PRIME_CHECK_NO_MEMORY"] = "1"

    def run(self, level: str) -> tuple[bool | None, str]:
        """Whether the check passed, None when it hangs, and what it printed."""
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(  # noqa: S603 - the check of the project
                self.commands[level],
                cwd=self.copy,
                env=self.env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            passed = None
            try:
                passed = process.wait(LIMIT) == 0
            except subprocess.TimeoutExpired:
                output.write(f"\nIt did not end within {LIMIT} seconds.\n".encode())
            finally:  # also what it left behind, such as a web server
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGTERM)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        process.wait(5)
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            output.seek(0)
            text = output.read().decode(errors="replace")
        return passed, re.sub(COLORS, "", text)

    @contextlib.contextmanager
    def placed(self, file: PurePosixPath, text: str) -> Generator[None]:
        """The copy with this text in a file, new or changed, until the end. A link in
        its place gives way, so that nothing is written where it leads."""
        path = self.copy / file
        link = os.readlink(path) if path.is_symlink() else None
        old = path.read_bytes() if path.is_file() and link is None else None
        if link is not None:
            path.unlink()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        # Some checks, such as pre-commit, only look at the files that Git knows.
        git = old is None and link is None and (self.copy / ".git").is_dir()
        if git:
            _git(self.copy, "add", "--force", "--", file.as_posix())
        try:
            yield
        finally:
            if old is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(old)
            if link is not None:
                path.symlink_to(link)
            if git:
                known = ("rm", "--cached", "--quiet", "--ignore-unmatch", "--")
                _git(self.copy, *known, file.as_posix())

    def plant(
        self, level: str, file: PurePosixPath, text: str
    ) -> tuple[bool, set[str]]:
        """Whether the check stops with this file added, and the lines that it prints:
        without numbers and what joins them, such as `1-3` or `50%`, because times and
        counts differ from run to run."""
        with self.placed(file, text):
            passed, output = self.run(level)
        numbers = r"\d[\d.,:%>-]*(?:[ \t]?[mµ]?s\b)?|[ \t]+"
        return passed is False, set(re.sub(numbers, " ", output).splitlines())

    def stops(self, level: str, mistake: Mistake) -> bool | None:
        """Whether the check notices the mistake. None when that cannot be seen, because it
        also stops this file without the mistake, and names it in no other line."""
        stopped, lines = self.plant(level, mistake.file, mistake.text)
        if not stopped or not mistake.clean:
            return stopped
        key = (level, mistake.file)
        if key not in self.clean:
            self.clean[key] = self.plant(level, mistake.file, mistake.clean)
        also, known = self.clean[key]
        # Only a line that names the file shows that a tool looked at the mistake.
        return (
            not also or any(mistake.file.stem in line for line in lines - known) or None
        )

    def fault(self, file: PurePosixPath) -> str:
        """What the check says about the file without the mistake, such as a linter that
        does not like the sample or a search for unused files."""
        lines = [
            line
            for (_, f), (_, known) in self.clean.items()
            if f == file
            for line in known
        ]
        named = sorted(line.strip() for line in lines if file.name in line)
        return f": {named[0][:160]}" if named else ""

    def declared(self, mistake: dict[str, str], line: str) -> tuple[str, str, str]:
        """Plant a mistake that the project declares. It counts only when the check fails,
        and the named check alone. Returns what to say, and the name and hint when it
        got through."""
        name, check, file = mistake["name"], mistake["check"], mistake["file"]
        text = mistake.get("text")
        if text is None:  # one place in a file that is there
            old = _read(self.copy / file)
            text = old.replace(mistake["replace"], mistake["with"], 1)
        failed = re.compile(line.replace("{check}", "(?P<check>.+?)"), re.M)
        with self.placed(PurePosixPath(file), text):
            passed, output = self.run("fast")
            full = passed is True
            if full:
                passed, output = self.run("--full")
        named = {found["check"].strip() for found in failed.finditer(output)}
        hint = f"only the check {check} has to fail"
        if passed is False and named == {check}:
            said = f"stopped      {name} (declared){', only with --full' * full}"
            return said, "", ""
        if passed is False and not named:
            why = (
                f'no line names the check that failed: set "failed_line" in {MISTAKES}'
            )
            return f"NOT PROVEN   {name}: {why}", name, why
        rows = ", ".join(sorted(named)) or ("it hangs" if passed is None else "none")
        return f"NOT STOPPED  {name}: failed: {rows}", name, hint

    def judge(self, mistakes: list[Mistake]) -> tuple[list[tuple[str, str, str]], bool]:
        """What to say about a mistake, the name and hint of each place where it got
        through, and whether it got through everywhere. It is planted in each place,
        because a project can leave out a folder by mistake."""
        first, states, full = mistakes[0], [], False
        name = f"{first.name} ({first.file})" if first.name == "tests" else first.name
        for mistake in mistakes:
            stopped = self.stops("fast", mistake)
            again = not stopped and self.stops("--full", mistake)
            full = full or bool(again)
            states.append(
                stopped or again or (None if None in (stopped, again) else False)
            )
        missed = [(m, state) for m, state in zip(mistakes, states) if state is not True]
        if not missed:
            return [
                (f"stopped      {name}{', only with --full' * full}", "", "")
            ], False
        unclear = (
            "the check fails without the mistake too, and names nothing more with it (a "
            "coverage floor, a search for unused files, or a rule against the planted "
            "file itself?). Let it run all its tools and report each failure, as "
            "scripts/check does"
        )
        if len(missed) == len(mistakes):
            if all(state is False for _, state in missed):
                return [(f"NOT STOPPED  {name}", first.name, first.hint)], True
            why = f"{first.file} fails without the mistake too{self.fault(first.file)}"
            return [(f"NOT PROVEN   {name}: {why}", first.name, unclear)], True
        lines = []
        for mistake, state in missed:
            folder = mistake.file.parent.as_posix()
            where = f"{first.name} in {folder}"
            hint = (
                f"the check leaves out {folder}, for example in a tsconfig*.json or a "
                "list of ignored files. Take it in, and excuse old files one by one with "
                "a comment"
            )
            package = _package(self.copy, mistake.file.parent).as_posix()
            if package != "." and not re.search(
                rf"(?<![\w/.-]){re.escape(package)}(?![\w/.-])", self.check_text
            ):
                hint = (
                    f"the check has no rows for {package}: run `pipeline.py setup` again "
                    "and add the rows that it names"
                )
            if state is None:
                lines.append((f"NOT PROVEN   {where}", where, unclear))
            else:
                lines.append((f"NOT STOPPED  {where}", where, hint))
        return lines, False


def _wanted(
    root: Path, files: list[PurePosixPath], languages: list[str], check: str
) -> tuple[list[list[Mistake]], bool]:
    """The mistakes to plant, each in the places that the user did not leave out, and
    whether the project has tests or no language that this knows tests of."""
    jobs, tests, kinds = [], set(), []
    for language in languages:
        if language not in LANGUAGE_SAMPLES:
            print(
                f"not judged   {language}: no mistakes are known for it here; {MISTAKES} "
                "can declare them"
            )
            continue
        found = _mistakes(root, files, language)
        if language not in SCAN["NO_TESTS"]:
            tests.add(any(mistakes[0].name == "tests" for mistakes in found))
        kinds += [(mistakes, f"for {language}") for mistakes in found]
    kinds += [(mistakes, "") for mistakes in _text_mistakes(check)]
    for mistakes, of in kinds:
        name = mistakes[0].name
        places = [
            mistake
            for mistake in mistakes
            if _is_wanted(root, f"{name} in {mistake.file.parent.as_posix()}")
        ]
        kind = f"{name.partition(' for ')[0]} {of}".strip()
        if places and _is_wanted(root, kind):
            jobs.append(places)
        else:
            print(f"not wanted   {name}")
    return jobs, tests != {False}


def prove(root: Path, is_git: bool) -> int:
    command, missing = CHAIN["_check_command"](root)
    if missing:
        none = "there is no command" in missing
        raise PipelineError(missing + "; `pipeline.py setup` writes one" * none)
    files, _ = SCAN["list_files"](root, is_git)
    files = [name for name in files if (root / name).is_file()]
    known = [*SCAN["LINTERS"], *SCAN["OTHER_LANGUAGES"]]
    languages = SCAN["_main_languages"](files, known, root=root)
    line, declared = _declared(root)
    begin, through, failed, whole = time.monotonic(), [], 0, 0
    jobs: list[list[Mistake]] = []
    tests = True
    print(
        f"Running `{command}` in a copy of the project, then with one mistake at a time."
    )
    _remove_killed_trials()
    folder = Path(tempfile.mkdtemp(prefix=TRIAL)).resolve()
    mark = _mark_running(folder)
    try:
        copy = folder / root.name
        _copy(root, copy)
        proof = Proof(root, copy, command.split())
        try:
            passed, text = proof.run("--full")
            if not passed:
                print("\n".join(text.splitlines()[-40:]))
                if (root / "poetry.lock").is_file() and not (root / ".venv").is_dir():
                    print(
                        "Poetry keeps its environment outside the project, and the copy "
                        "cannot use it. This moves it into .venv: `poetry env remove "
                        '"$(basename "$(poetry env info -p)")"; poetry install`'
                    )
                print(
                    f"FAILED: `{command}` fails without a mistake. Correct that first"
                )
                return 1
            print("passed       without a mistake", flush=True)
            jobs, tests = _wanted(root, files, languages, proof.check_text)
            for mistakes in jobs:
                lines, everywhere = proof.judge(mistakes)
                failed += any(key for _, key, _ in lines)
                whole += everywhere
                for said, key, hint in lines:
                    if key:
                        through.append((key, hint))
                    print(said, flush=True)
            for mistake in declared:  # one after another, as the others
                said, key, hint = proof.declared(mistake, line)
                failed, whole = failed + bool(key), whole + bool(key)
                through += [(f"{key} (declared)", hint)] * bool(key)
                print(said, flush=True)
        finally:
            _ignore_stops()
            _remove_containers(copy, folder.name, proof.env)
    finally:
        _ignore_stops()
        with mark:  # locked until the copy is gone
            if folder.exists():
                _remove_copy(folder)
    planted = len(jobs) + len(declared)
    if languages and not declared and not set(languages) & LANGUAGE_SAMPLES:
        print(
            "NOT PROVEN: this knows no mistakes for the languages here. Declare one "
            f"typical mistake for each check in {MISTAKES}, and run this again"
        )
        return 1
    if not tests and _is_wanted(root, "tests"):
        planted, failed, whole = planted + 1, failed + 1, whole + 1
        through.append(("tests", "there is none: write a first test that can fail"))
        print("NOT STOPPED  tests")
    if not declared:
        print(
            f"no product bug was planted: {MISTAKES} can declare one, such as a changed "
            "condition that a test has to notice"
        )
    seconds = f"{time.monotonic() - begin:.0f} s"
    if not through:
        print(f"OK: `{command}` stops {planted} of {planted} mistakes ({seconds})")
        return 0
    print(f"FAILED: {failed} of {planted} mistakes got through ({seconds})")
    if whole == planted > 1:
        print(f"Nothing is checked: {NO_TOOL}")
    else:
        print("\n".join(f"- {name}: {hint}" for name, hint in through))
    names = [name for name, _ in through if not name.endswith(" (declared)")]
    print(
        "Correct that and repeat this."
        + " Only after a no of the user, add a line to ENVIRONMENT.md: Not wanted: "
        * bool(names)
        + ", ".join(dict.fromkeys(names))
    )
    return 1


def _ignore_stops() -> None:
    """From now on only the cleanup is left, which no stop must interrupt."""
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: None)


def _end_once(number: int, _frame: Any) -> None:
    """End with the cleanup."""
    _ignore_stops()
    sys.exit(128 + number)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").split("\n")[0],
        epilog="Exit code: 0 done or proven, 1 a mistake got through, 2 could not run.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    into = sub.add_parser("setup", help="Write what the pipeline of this project lacks")
    more = "A language that has no file here yet, such as TypeScript; repeatable"
    into.add_argument("--language", action="append", default=[], help=more)
    into.add_argument(
        "--update",
        action="store_true",
        help="Only replace a scripts/check that an older version wrote; its table stays",
    )
    sub.add_parser(
        "prove", help="Plant mistakes in a copy and expect the check to fail"
    )
    options = parser.parse_args(argv)
    if isinstance(sys.stdout, io.TextIOWrapper):  # a file name can have any bytes
        sys.stdout.reconfigure(errors="backslashreplace")
    signal.signal(signal.SIGTERM, _end_once)
    if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
        signal.signal(signal.SIGINT, _end_once)
    try:
        root, is_git = SCAN["find_root"](Path.cwd())
        if options.command == "prove":
            return prove(root.resolve(), is_git)
        if options.update:
            return update(root.resolve())
        known = {p.lower(): name for name in SCAN["LINTERS"] for p in name.split("/")}
        known[MARKDOWN.lower()] = MARKDOWN
        asked = [name.partition("/")[0].lower() for name in options.language]
        if wrong := [name for name in asked if name not in known]:
            raise PipelineError(
                f"unknown language {wrong[0]}. Known: {', '.join(known)}"
            )
        return setup(root.resolve(), is_git, [known[name] for name in asked])
    except (PipelineError, CHAIN["CheckError"], OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
