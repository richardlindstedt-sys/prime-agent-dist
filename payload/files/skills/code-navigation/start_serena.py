#!/usr/bin/env python3
"""Start Serena for the project in the current folder (an MCP server on stdio).

Stdlib only. Prime Agent runs this for the `serena` entry in its settings; setup
installs Serena itself. On its own, Serena serves only the most used language of a
project, keeps the choice it made when it first saw the project, and refuses every
request when the tool of one language is missing. So this chooses the languages
again at each start: those in use whose tools are installed.

Serena's settings, caches and language servers stay in its own folder in the home
directory. Its dashboard, notes and usage reports are off. A project that has its
own `.serena/project.yml` keeps it.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterator
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile

BASE = Path.home() / ".local/share/prime-agent-serena"
DATA = BASE / "home"
SCRIPT = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"}
NODE = (("node",), ("npm",))
# Serena's name for each language, its files, and the commands that its language
# server needs: one of each group. Serena downloads the servers themselves.
LANGUAGES: dict[str, tuple[set[str], tuple[tuple[str, ...], ...]]] = {
    "python": ({".py", ".pyi"}, (("uv",),)),
    "typescript": (SCRIPT, NODE),
    "vue": ({".vue"}, NODE),
    "svelte": ({".svelte"}, NODE),
    "astro": ({".astro"}, NODE),
    "go": ({".go"}, (("go",), ("gopls",))),
    "rust": ({".rs"}, (("rust-analyzer", "rustup"),)),
    "java": ({".java"}, ()),
    "csharp": ({".cs"}, (("dotnet",),)),
    "php": ({".php"}, NODE),
    "ruby": ({".rb"}, (("ruby",),)),
    "cpp": ({".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp"}, ()),
}
# These also read the JavaScript and TypeScript files of their project.
FRAMEWORKS = ("vue", "svelte", "astro")
SKIP_DIRS = {"node_modules", "vendor", "third_party", "dist", "build", "target"}
SKIP_DIRS |= {"venv", "__pycache__"}
MAX_FILES = 50_000
MAX_LANGUAGES = 4  # each one is a program of its own that uses memory
CONFIG = """\
project_serena_folder_location: {location}
language_backend: LSP
agent_interface: tools
web_dashboard: false
web_dashboard_open_on_launch: false
base_modes: [editing, no-memories]
projects: []
"""


def _git(folder: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(  # noqa: S603 - fixed read-only git command, no shell
            ["git", "-c", "core.fsmonitor=false", *args],  # noqa: S607 - git from PATH
            cwd=folder,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",
            check=False,
        )
    except OSError:
        return None
    return done.stdout if done.returncode == 0 else None


def find_project(folder: Path) -> Path | None:
    """The repository or else the folder itself, but never a whole home folder."""
    top = _git(folder, "rev-parse", "--show-toplevel")
    root = Path(top.rstrip("\n")).resolve() if top else folder.resolve()
    return None if Path.home().resolve().is_relative_to(root) else root


def _walk(root: Path) -> Iterator[str]:
    for directory, children, names in os.walk(root):
        children[:] = [c for c in children if c not in SKIP_DIRS and c[:1] != "."]
        for name in names:
            yield (Path(directory).relative_to(root) / name).as_posix()


def count_languages(root: Path) -> Counter[str]:
    """How many of the project's own files each language has."""
    listed = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    names = _walk(root) if listed is None else iter(filter(None, listed.split("\0")))
    counts: Counter[str] = Counter()
    for _, name in zip(range(MAX_FILES), names):
        path = PurePosixPath(name)
        if SKIP_DIRS.isdisjoint(path.parts[:-1]):
            suffix = path.suffix.lower()
            counts.update(k for k, (files, _) in LANGUAGES.items() if suffix in files)
    for name in FRAMEWORKS:
        if counts[name]:
            counts[name] += counts.pop("typescript", 0)
    return +counts


def choose(root: Path) -> tuple[list[str], dict[str, str]]:
    """Return the languages to serve, and why each other one is left out."""
    counts = count_languages(root)
    total = sum(counts.values())
    unwanted = _left_out(root)
    chosen: list[str] = []
    others: dict[str, str] = {}
    for name, count in counts.most_common():
        missing = [
            " or ".join(group)
            for group in LANGUAGES[name][1]
            if not any(map(shutil.which, group))
        ]
        if name in unwanted:
            others[name] = "switched off with --without"
        elif count < 3 and count * 10 < total:
            others[name] = f"only {count} of {total} code files"
        elif missing:
            others[name] = f"not installed: {', '.join(missing)}"
        elif len(chosen) == MAX_LANGUAGES:
            others[name] = f"only the {MAX_LANGUAGES} most used languages are served"
        else:
            chosen.append(name)
    return chosen, others


def _folder(root: Path) -> Path:
    """Where Serena keeps its data for this project; CONFIG says the same."""
    return DATA / "projects" / root.relative_to("/")


def _left_out(root: Path) -> list[str]:
    try:
        return json.loads((_folder(root) / "left-out.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _write(path: Path, text: str) -> None:
    """Replace a file at once: other sessions may be reading it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as handle:
            handle.write(text)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def has_own_settings(root: Path) -> bool:
    return (root / ".serena/project.yml").is_file()


def configure(root: Path | None) -> None:
    """Write what Serena reads at its start."""
    settings = DATA / "serena_config.yml"
    if not settings.is_file():
        # Serena puts the project's whole path in place of $projectDir.
        location = json.dumps(f"{DATA}/projects$projectDir")
        _write(settings, CONFIG.format(location=location))
    if root is None or has_own_settings(root):
        return
    chosen, others = choose(root)
    project, local = (_folder(root) / f"project{x}.yml" for x in ("", ".local"))
    if not chosen and not others:
        # No language of the list above: let Serena look for one of its many others.
        project.unlink(missing_ok=True)
        local.unlink(missing_ok=True)
        return
    languages = f"language_servers: {json.dumps(chosen)}\n"
    if not project.is_file():
        _write(project, f"project_name: {json.dumps(root.name)}\n{languages}")
    # Serena rewrites project.yml, but takes these settings over its own.
    _write(local, languages)


def status(root: Path | None) -> str:
    if root is None:
        return "No project: start Prime Agent in the folder of the project."
    if has_own_settings(root):
        return f"{root}: its own .serena/project.yml names the languages."
    chosen, others = choose(root)
    if not chosen and not others:
        return f"{root}: no common language found; Serena looks for others itself."
    lines = [f"{root}: {', '.join(chosen) or 'no language'} from the next start on"]
    lines += [f"  left out: {name} ({why})" for name, why in others.items()]
    if others:
        lines.append(
            "For these, Serena finds nothing and may not say so: use a search."
        )
    return "\n".join(lines)


def switch(root: Path, name: str, wanted: bool) -> None:
    left_out = set(_left_out(root)) - {name}
    if not wanted:
        left_out.add(name)
    _write(_folder(root) / "left-out.json", json.dumps(sorted(left_out)) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Start Serena for the project in the current folder."
    )
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument(
        "--status", action="store_true", help="Print the languages; start nothing"
    )
    for option, text in (("--without", "Stop serving"), ("--with", "Serve again")):
        choice.add_argument(
            option,
            dest=option[2:],
            metavar="LANGUAGE",
            choices=sorted(LANGUAGES),
            help=f"{text} this language in this project",
        )
    args = vars(parser.parse_args(argv))
    root = find_project(Path.cwd())
    name = args["with"] or args["without"]
    if name and root:
        switch(root, name, bool(args["with"]))
    if name or args["status"]:
        print(status(root).encode("utf-8", "backslashreplace").decode("utf-8"))
        return 0
    serena = BASE / "venv/bin/serena"
    if not (BASE / "installed").is_file() or not os.access(serena, os.X_OK):
        print(
            "Serena is not installed; running the setup of this Prime Agent again "
            "installs it. Use text search instead.",
            file=sys.stderr,
        )
        return 1
    configure(root)
    command = [str(serena), "start-mcp-server", "--context", "ide"]
    command += ["--agent-interface", "tools", "--log-level", "ERROR"]
    command += ["--enable-web-dashboard", "false", "--open-web-dashboard", "false"]
    if root:
        command += ["--project", str(root)]
    path = os.pathsep.join(
        filter(None, (os.environ.get("PATH"), str(Path.home() / ".local/bin")))
    )
    environment = dict(
        os.environ, PATH=path, SERENA_HOME=str(DATA), SERENA_USAGE_REPORTING="false"
    )
    os.execve(serena, command, environment)  # noqa: S606 - fixed program, no shell


if __name__ == "__main__":
    sys.exit(main())
