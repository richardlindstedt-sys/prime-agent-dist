#!/usr/bin/env python3
"""Start Serena for the project in the current folder (an MCP server on stdio).

Stdlib only. Prime Agent runs this for the `serena` entry in its settings; setup
installs Serena itself. On its own, Serena serves only the most used language of a
project, keeps the choice it made when it first saw the project, and refuses every
request when the tool of one language is missing. So this chooses the languages
again at each start: those in use whose tools are installed.

Serena's settings, caches and language servers stay in its own folder in the home
directory. Its dashboard, notes and usage reports are off.

Opening a cloned repository must not run its code. Some language servers build the
project that they load, so they start only where its own build or installation already
ran, or after `--trust yes`. The same goes for its own `.serena/project.yml`.

Serena and its language servers get a new temporary folder of their own at each
start: PowerShell's server uses a fixed name in it, which another user can take first.
PowerShell's analyzer runs in an empty private folder of ours unless the project is
trusted and its PSScriptAnalyzerSettings.psd1 existed at start; then it runs in the
project so relative rule paths resolve. PSScriptAnalyzer loads a settings file that
lies in its working directory and starts the rule modules that file names, so a
settings file that appears during a session is never loaded.
"""

from __future__ import annotations

import argparse
import fcntl
import functools
from collections import Counter
from collections.abc import Iterable, Iterator
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile

BASE = Path.home() / ".local/share/prime-agent-serena"
DATA = BASE / "home"
# Setup installs these language servers from pinned downloads into the folders where
# Serena looks (serena/language-servers.json in the setup), and marks each folder.
# Without them, Serena would install the newest versions itself.
STATIC = DATA / "language_servers/static"
PINNED = {
    "python": "PyrightServer/pyright-lsp",
    "bash": "BashLanguageServer/bash-lsp",
    "typescript": "TypeScriptLanguageServer/ts-lsp",
    "vue": "VueLanguageServer/vue-lsp",
    "svelte": "SvelteLanguageServer/svelte-lsp-0.18.0",
    "astro": "AstroLanguageServer/astro-lsp-2.17.0",
    "php": "Intelephense/php-lsp",
    "powershell": "PowerShellLanguageServer/powershell/PowerShellEditorServices/"
    "PSScriptAnalyzer/1.25.0",
}
# Serena would run Pyright with uvx (UVX below). This is the pinned one, which runs
# with the pinned Node.js of setup, whatever node the user has.
PYRIGHT = STATIC / PINNED["python"] / "node_modules/.bin/pyright-langserver"
PYRIGHT_NODE = STATIC / "PyrightServer/node"
PINNED_MARK = ".prime-agent-pinned"
NOT_PINNED = "its server is not installed from pinned downloads: run setup again"
TEMPORARY = "prime-agent-serena-"
SCRIPT = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"}
NODE = (("node",), ("npm",))
# Serena's name for each language, its files, and the commands that its language
# server needs: one of each group. Serena downloads the servers themselves, apart
# from those in PINNED.
LANGUAGES: dict[str, tuple[set[str], tuple[tuple[str, ...], ...]]] = {
    "python": ({".py", ".pyi"}, ()),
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
    "bash": ({".sh", ".bash"}, NODE),
    "powershell": ({".ps1", ".psm1", ".psd1"}, (("pwsh",),)),
}
# These also read the JavaScript and TypeScript files of their project.
FRAMEWORKS = ("vue", "svelte", "astro")
# These servers run code of the project while they load it: build scripts, macros, a
# Gemfile, svelte.config.js. The folders are what its own build or installation makes.
RUNS_CODE = {
    "rust": {"target"},
    "java": {"target", "build", ".gradle"},
    "csharp": {"obj"},
    "ruby": {".bundle", "bundle", ".ruby-lsp"},
    **dict.fromkeys(FRAMEWORKS, {"node_modules"}),
}
MADE_HERE = {".venv", "venv", ".serena", "vendor", "deps", "_build", ".build"}
MADE_HERE = MADE_HERE.union({".dart_tool"}, *RUNS_CODE.values())
NOT_BUILT = "can run code of the project, which was not built here yet"
NOT_TRUSTED = "can run code of the project, which the user does not trust"
# PSScriptAnalyzer, which checks PowerShell files, reads this file in the folder where
# the server starts, the project's, and loads the rule modules that it names.
ANALYZER_SETTINGS = "psscriptanalyzersettings.psd1"
NAMES_RULES = "its PSScriptAnalyzerSettings.psd1 can load code of the project"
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
trusted_project_path_patterns: []
"""
# Serena's own default. It lets the .serena/project.yml of any repository name a
# program that Serena then starts, also in one that was only cloned to look at it.
TRUST_ALL = re.compile(
    r"^trusted_project_path_patterns:\n- ['\"]\*\*['\"]\n(?!- )", re.M
)
POWERSHELL_CWD = "powershell-cwd"
# Serena hands the global ls_specific_settings.powershell to SolidLSP, which merges
# initializationOptions into the LSP initialize request. PSES sets its own runspace
# there, but PSScriptAnalyzer runs in a runspace pool of its own, which starts in
# the process's working directory; PWSH_SHIM puts that in the workdir. Project-level
# ls_specific_settings would be ignored under the default
# trusted_project_path_patterns, which start_serena keeps empty so that a cloned
# .serena/project.yml cannot name programs.
POWERSHELL_SETTING = (
    "ls_specific_settings",
    "powershell",
    "initializationOptions",
    "initialWorkingDirectory",
)
PWSH_SHIM = """\
#!/bin/sh
# PSScriptAnalyzer looks for PSScriptAnalyzerSettings.psd1 in the working directory
# of its runspace, which is the process's: SolidLSP starts PSES in the project.
cd {folder} || exit 1
exec {pwsh} "$@"
"""
YAML_KEY = re.compile(
    r"^(?P<indent> *)(?P<key>[A-Za-z0-9_.-]+):(?P<rest>(?:[ \t].*)?)$"
)
# Serena starts Pyright and other language servers with uvx. This runs the pinned
# Pyright instead, with the pinned node. Pyright asks the first Python in PATH for the
# packages, and uvx would put its own first: so the project's environment goes first.
UVX = """\
#!/bin/sh
if [ "$1" = -p ] && [ "$3" = --from ] && [ "$5" = pyright-langserver ] &&
    [ -x {node} ] && [ -e {pyright} ]; then
    shift 5
    PATH=${{PROJECT_PROGRAMS:+$PROJECT_PROGRAMS:}}$PATH exec {node} {pyright} "$@"
fi
[ -n "$PROJECT_PROGRAMS" ] && [ "$1" = -p ] && [ "$3" = --from ] || exec uvx "$@"
python=$2 package=$4
shift 4
exec uvx -p "$python" --from "$package" sh -c '
    program=$(command -v "$1") || exit 127
    shift
    PATH=$PROJECT_PROGRAMS:$PATH exec "$program" "$@"' sh "$@"
"""


def _git(folder: Path, *args: str) -> str | None:
    return _run_git(folder, *args) if _is_real(folder.resolve()) else None


@functools.cache
def _is_real(folder: Path) -> bool:
    """Whether the Git directory for this folder cannot have come with a clone.

    A clone can bring a folder that looks like a bare repository, and Git would obey
    its settings. A real Git directory is called .git or is not above the folder.
    """
    found = _run_git(folder, "rev-parse", "--absolute-git-dir")
    place = Path(found.rstrip("\n")) if found else None
    return bool(place) and (
        place.name == ".git" or not folder.is_relative_to(place.resolve())
    )


def _run_git(folder: Path, *args: str) -> str | None:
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
    return +counts


def _git_folder(root: Path, name: str) -> Path | None:
    """A path in the Git directory, which all worktrees share and no clone brings."""
    path = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    found = _git(root, *path)
    return Path(found.rstrip("\n")) / name if found else None


def _was_submodule(root: Path, folder: Path) -> bool:
    """Whether it has files of a submodule: they stay when a pull removes that."""
    above = folder.relative_to(root).parents
    if any((root / place / ".git").exists() for place in above if place.name):
        return True
    places = (_git(root, "rev-parse", "--git-path", "modules") or "").rstrip("\n")
    modules = (_git_folder(root, "modules"), root / places if places else None)
    if not any(place and place.is_dir() for place in modules):
        return False
    return any(".git" in (*dirs, *files) for _, dirs, files in os.walk(folder))


def _was_committed(root: Path, paths: Iterable[str]) -> bool:
    """Whether a commit has one of these: Git can leave its files behind untracked."""
    names = [f":(literal){path.rstrip('/')}" for path in paths]
    known = ("rev-list", "-1", "--all", "--reflog", "--", *names)
    return bool(names) and _git(root, *known) != ""


def _since_git(root: Path, path: Path) -> bool:
    """Whether this changed after the Git directory was made, which a clone does first.

    An unpacked archive can bring a folder that looks like a build, and `git init`
    makes it an untracked one. This time of a file is not in an archive. The oldest
    one counts: a later one in the Git directory only lets fewer folders count.
    """
    git = _git_folder(root, "")
    if git is None:
        return False
    try:
        made = [
            entry.stat(follow_symlinks=False).st_ctime_ns
            for folder in (git, git / "info")
            for entry in os.scandir(folder)
        ]
        return os.lstat(path).st_ctime_ns > min(made)
    except OSError:
        return False


@functools.cache  # a long history takes a second
def made_here(root: Path) -> set[str]:
    """Which of these folders exist and came neither with the repository nor with an
    archive.

    What was built in the main worktree counts for the others too.
    """
    main = _git_folder(root, "")
    roots = {root, main.parent if main and main.name == ".git" else root}
    names = [f":(glob)**/{name}/**" for name in sorted(MADE_HERE)]
    found = set()
    for place in roots:
        listed = _git(place, "ls-files", "-z", "--others", "--directory", "--", *names)
        folders: dict[str, list[str]] = {}
        for path in (listed or "").split("\0"):
            name = PurePosixPath(path).name
            if not path.endswith("/") or name not in MADE_HERE - found:
                continue
            # Serena makes this folder too; only settings in it are the user's work.
            proof = "project.yml" if name == ".serena" else ""
            if not _since_git(place, place / path / proof):
                continue
            if len(folders.setdefault(name, [])) < 3:  # each one can cost a second
                folders[name].append(path)
        committed = _was_committed(place, sum(folders.values(), []))
        for name, paths in folders.items():
            for path in paths:
                if not _was_submodule(place, place / path) and not (
                    committed and _was_committed(place, [path])
                ):
                    found.add(name)
                    break
    return found


def _trust_file(root: Path) -> Path:
    return _git_folder(root, "prime-agent-trusted") or _folder(root) / "trusted"


def trusted(root: Path) -> str:
    """What the user said about the project: yes, no or nothing."""
    try:
        return _trust_file(root).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def choose(root: Path) -> tuple[list[str], dict[str, str]]:
    """Return the languages to serve, and why each other one is left out."""
    counts = count_languages(root)
    total = sum(counts.values())
    unwanted = _left_out(root)
    said = trusted(root)
    # Without need, it does not read a long history.
    unclear = not said and not RUNS_CODE.keys().isdisjoint(counts)
    folders = made_here(root) if unclear else set()
    not_built = {name for name, made in RUNS_CODE.items() if not made & folders}
    if said == "yes":
        not_built = set()
    for name in FRAMEWORKS:
        if counts[name] and name not in not_built:
            counts[name] += counts.pop("typescript", 0)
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
        elif not _is_pinned(name):
            others[name] = NOT_PINNED
        elif name in not_built:
            others[name] = NOT_TRUSTED if said == "no" else NOT_BUILT
        elif name == "powershell" and said != "yes" and _names_rules(root):
            others[name] = NOT_TRUSTED if said == "no" else NAMES_RULES
        elif name == "cpp" and _is_redirected(root):
            others[name] = ".serena is a link, and Serena would write to its target"
        elif len(chosen) == MAX_LANGUAGES:
            others[name] = f"only the {MAX_LANGUAGES} most used languages are served"
        else:
            chosen.append(name)
    return chosen, others


def _is_pinned(language: str) -> bool:
    """Whether setup installed its pinned server, if it has one, and what it needs."""
    folders = [STATIC / PINNED[language]] if language in PINNED else []
    folders += [PYRIGHT_NODE] if language == "python" else []
    return all((folder / PINNED_MARK).is_file() for folder in folders)


def _folder(root: Path) -> Path:
    """Where Serena keeps its data for this project; CONFIG says the same."""
    return DATA / "projects" / root.relative_to("/")


def _names_rules(root: Path) -> bool:
    """Whether the project names analyzer rules; an unreadable folder is assumed to."""
    try:
        return any(path.name.lower() == ANALYZER_SETTINGS for path in root.iterdir())
    except OSError:
        return True


def _left_out(root: Path) -> list[str]:
    try:
        return json.loads((_folder(root) / "left-out.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _write(path: Path, text: str, mode: int = 0o600) -> None:
    """Replace a file at once: other sessions may be reading it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as handle:
            handle.write(text)
        os.chmod(temp, mode)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def has_own_settings(root: Path) -> bool:
    return (root / ".serena/project.yml").is_file()


def _is_redirected(root: Path) -> bool:
    """Whether Serena's list of C++ files would overwrite a file somewhere else."""
    folder = root / ".serena"
    return folder.is_symlink() or (folder / "compile_commands.json").is_symlink()


def may_run(root: Path) -> bool:
    """Whether a language server that we know nothing about may load the project."""
    said = trusted(root)
    return said == "yes" or said != "no" and bool(made_here(root))


def _powershell_cwd() -> Path:
    """The empty private folder PowerShell's analyzer uses when it may not use the project."""
    folder = DATA / POWERSHELL_CWD
    folder.parent.mkdir(parents=True, exist_ok=True)
    try:
        info = os.lstat(folder)
    except FileNotFoundError:
        info = None
    if info is not None and not stat.S_ISDIR(info.st_mode):
        folder.unlink()  # a link or a file: replace it, never write through it
        info = None
    if info is None:
        try:
            folder.mkdir(mode=0o700)
        except FileExistsError:
            pass
        info = os.lstat(folder)
        if not stat.S_ISDIR(info.st_mode):
            raise OSError(f"{folder} is not a folder")
    if info.st_uid != os.getuid():
        raise PermissionError(f"{folder} is not owned by this user")
    os.chmod(folder, 0o700)
    for entry in os.scandir(folder):
        try:
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path)
            else:
                os.unlink(entry.path)
        except FileNotFoundError:
            pass
    return folder


def _powershell_workdir(root: Path | None, folder: Path) -> Path:
    """Where PowerShell's analyzer starts.

    Untrusted projects and projects without analyzer rules at start use the empty
    private folder, so a settings file added later in the session is not loaded.
    A trusted project whose settings file exists at start runs in the project, so
    its relative rule paths resolve.
    """
    if root is not None and trusted(root) == "yes" and _names_rules(root):
        return root
    return folder


def _powershell_shim(folder: Path, directory: Path) -> Path | None:
    """A per-start folder with a pwsh that starts in folder; None without pwsh."""
    path = os.pathsep.join(
        filter(None, (os.environ.get("PATH"), str(Path.home() / ".local/bin")))
    )
    pwsh = shutil.which("pwsh", path=path)
    if not pwsh:
        return None
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    script = PWSH_SHIM.format(folder=shlex.quote(str(folder)), pwsh=shlex.quote(pwsh))
    _write(directory / "pwsh", script, 0o755)
    return directory


def _yaml_rest(rest: str) -> str:
    """The value after a key, without a trailing comment outside quotes."""
    quote = ""
    for index, char in enumerate(rest):
        if quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "#" and (index == 0 or rest[index - 1] in " \t"):
            return rest[:index].strip()
    return rest.strip()


def _yaml_block_end(lines: list[str], index: int, indent: int) -> int:
    end = index + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() and not line.lstrip().startswith("#"):
            if len(line) - len(line.lstrip(" ")) <= indent:
                break
        end += 1
    while end > index + 1 and (
        not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")
    ):
        end -= 1
    return end


def _yaml_find(
    lines: list[str], start: int, end: int, indent: int, key: str
) -> tuple[int, str] | None:
    for index in range(start, end):
        line = lines[index]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = YAML_KEY.match(line)
        if match and len(match["indent"]) == indent and match["key"] == key:
            return index, match["rest"]
    return None


def _yaml_child_indent(lines: list[str], index: int, end: int, indent: int) -> int:
    for line in lines[index + 1 : end]:
        if line.strip() and not line.lstrip().startswith("#"):
            child = len(line) - len(line.lstrip(" "))
            if child > indent:
                return child
            break
    return indent + 2


def _yaml_set(
    lines: list[str],
    path: tuple[str, ...],
    value: str,
    start: int = 0,
    end: int | None = None,
    indent: int = 0,
) -> None:
    """Set a nested mapping key of a block YAML document, keeping other lines."""
    end = len(lines) if end is None else end
    key = path[0]
    found = _yaml_find(lines, start, end, indent, key)
    if found is None:
        pad = " " * indent
        block = []
        for depth, name in enumerate(path):
            prefix = f"{pad}{'  ' * depth}{name}:"
            if depth == len(path) - 1:
                block.append(f"{prefix} {json.dumps(value)}")
            else:
                block.append(prefix)
        lines[end:end] = block
        return
    index, rest = found
    line_end = _yaml_block_end(lines, index, indent)
    if len(path) == 1:
        lines[index] = f"{' ' * indent}{key}: {json.dumps(value)}"
        return
    current = _yaml_rest(rest)
    if current == "{}":
        lines[index] = f"{' ' * indent}{key}:"
        line_end = index + 1
    elif current:
        raise ValueError(f"cannot set {'.'.join(path)}: {key} is not a mapping")
    child = _yaml_child_indent(lines, index, line_end, indent)
    _yaml_set(lines, path[1:], value, index + 1, line_end, child)


def _with_powershell_cwd(text: str, folder: Path) -> str:
    ends_newline = text.endswith("\n") or not text
    lines = text.splitlines()
    _yaml_set(lines, POWERSHELL_SETTING, str(folder))
    return "\n".join(lines) + ("\n" if ends_newline and lines else "")


def configure(root: Path | None) -> Path:
    """Write what Serena reads at its start; return the PowerShell workdir."""
    folder = _powershell_cwd()
    workdir = _powershell_workdir(root, folder)
    settings = DATA / "serena_config.yml"
    try:
        current = settings.read_text(encoding="utf-8")
    except FileNotFoundError:
        current = None
    if current is None:
        # Serena puts the project's whole path in place of $projectDir.
        location = json.dumps(f"{DATA}/projects$projectDir")
        text = CONFIG.format(location=location)
    else:
        text = current
        if TRUST_ALL.search(text):
            text = TRUST_ALL.sub("trusted_project_path_patterns: []\n", text)
    try:
        updated = _with_powershell_cwd(text, folder)
    except ValueError as exc:
        print(
            f"start_serena: leaving {settings} unchanged: {exc}",
            file=sys.stderr,
        )
        updated = text
    if updated != current:
        _write(settings, updated)
    if root is None:
        return workdir
    project, local = (_folder(root) / f"project{x}.yml" for x in ("", ".local"))
    copied = _folder(root) / "own"  # says that these two are the project's
    if has_own_settings(root) and may_run(root):
        # Serena reads this folder alone when it exists, so the settings go there.
        for path in (project, local):
            own = root / ".serena" / path.name
            if own.is_file():
                _write(path, own.read_text(encoding="utf-8", errors="surrogateescape"))
            else:
                path.unlink(missing_ok=True)
        _write(copied, "")
        return workdir
    if copied.is_file():
        for path in (project, local, copied):
            path.unlink(missing_ok=True)
    chosen, others = choose(root)
    if not chosen and not others and may_run(root):
        # No language of the list above: let Serena look for one of its many others.
        project.unlink(missing_ok=True)
        local.unlink(missing_ok=True)
        return workdir
    # No ls_specific_settings here: Serena only applies those of the project when
    # trusted_project_path_patterns trusts it, and start_serena keeps that empty so
    # a cloned .serena/project.yml cannot name programs. The pwsh shim on PATH
    # sets PowerShell's process working directory instead.
    languages = f"language_servers: {json.dumps(chosen)}\n"
    if not project.is_file():
        _write(project, f"project_name: {json.dumps(root.name)}\n{languages}")
    # Serena rewrites project.yml, but takes these settings over its own.
    _write(local, languages)
    return workdir


def status(root: Path | None) -> str:
    if root is None:
        return "No project: start Prime Agent in the folder of the project."
    runs = may_run(root)
    if has_own_settings(root) and runs:
        return f"{root}: its own .serena/project.yml decides; change it there."
    chosen, others = choose(root)
    if not chosen and not others and not has_own_settings(root):
        when = "" if runs else " after `--trust yes`, when the user trusts the project"
        return f"{root}: no common language found; Serena looks for others{when}."
    lines = [f"{root}: {', '.join(chosen) or 'no language'} from the next start on"]
    if has_own_settings(root):
        why = NOT_TRUSTED if trusted(root) == "no" else NOT_BUILT
        others["its own .serena/project.yml"] = why
    lines += [f"  left out: {name} ({why})" for name, why in others.items()]
    if NOT_BUILT in others.values():
        lines.append(
            "They come with the first build or installation that leaves a folder in the "
            "project (one from before `git init` does not count, and none that an "
            "earlier commit has too), or with `--trust yes` when the user says that "
            "they trust it. Then restart the server."
        )
    if NAMES_RULES in others.values():
        lines.append(
            "PowerShell comes with `--trust yes`, when the user says that they trust "
            "the project. Then restart the server."
        )
    if others:
        lines.append(
            "For these, Serena finds nothing and may not say so: use a search."
        )
    unused = "python" in chosen and trusted(root) != "no" and not environment_of(root)
    found = [x for x in (".venv", "venv") if (root / x / "pyvenv.cfg").is_file()]
    if unused and found:
        lines.append(
            f"Pyright does not use the packages in {found[0]}: only one that was made "
            "here after the clone or `git init` counts. Make it again, or use `--trust "
            "yes` when the user says that they trust the project. Then restart the "
            "server."
        )
    return "\n".join(lines)


def switch(root: Path, name: str, wanted: bool) -> None:
    left_out = set(_left_out(root)) - {name}
    if not wanted:
        left_out.add(name)
    _write(_folder(root) / "left-out.json", json.dumps(sorted(left_out)) + "\n")


def environment_of(root: Path | None) -> str | None:
    """The programs of the project's Python environment, if it was made here or the
    user trusts the project.

    Pyright runs its Python to learn where the packages are, so an environment that
    came with the repository does not count.
    """
    said = trusted(root) if root else "no"
    for name in (".venv", "venv") if said != "no" else ():
        folder = (root or BASE) / name
        if (folder / "pyvenv.cfg").is_file() and os.access(
            folder / "bin/python3", os.X_OK
        ):
            if said == "yes":
                return str(folder / "bin")
            if not _since_git(root or BASE, folder):
                return None
            tracked = _git(root or BASE, "ls-files", "-z", "--", f":(icase){name}")
            if tracked != "" or _was_submodule(root or BASE, folder):
                return None
            if _was_committed(root or BASE, [name]):
                return None
            return str(folder / "bin")
    return None


def private_temp() -> str:
    """A new temporary folder that stays while this process and its program run.

    It holds a locked file. Each start removes the folders of the servers that ended:
    those whose file it can lock. Sockets of .NET in it must fit into 108 bytes, so it
    goes below /tmp when the usual temporary folder has a long name.
    """
    base = tempfile.gettempdir()
    if len(base) > 20:
        base = "/tmp"  # noqa: S108 - a private folder made with mkdtemp below
    _remove_ended(base)
    folder = tempfile.mkdtemp(prefix=TEMPORARY, dir=base)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    lock = os.open(os.path.join(folder, "lock.new"), flags, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    # Only now another start may see it, already locked.
    os.rename(os.path.join(folder, "lock.new"), os.path.join(folder, "lock"))
    os.set_inheritable(lock, True)  # kept by Serena after execve
    return folder


def _remove_ended(base: str) -> None:
    try:
        names = [name for name in os.listdir(base) if name.startswith(TEMPORARY)]
    except OSError:
        return
    for name in names:
        folder = os.path.join(base, name)
        try:
            info = os.lstat(folder)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                continue
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
            inside = os.open(folder, flags)
            try:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
                lock = os.open("lock", flags, dir_fd=inside)
            finally:
                os.close(inside)
            try:
                if not stat.S_ISREG(os.fstat(lock).st_mode):
                    continue
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(folder)  # does not follow links on Linux
            finally:
                os.close(lock)
        except OSError:  # in use, removed meanwhile, or not ours
            continue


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
    choice.add_argument(
        "--trust",
        choices=("yes", "no"),
        help="Whether language servers may run code of this project: yes also before "
        "a build, no also after it",
    )
    args = vars(parser.parse_args(argv))
    root = find_project(Path.cwd())
    name = args["with"] or args["without"]
    if name and root:
        switch(root, name, bool(args["with"]))
    if args["trust"] and root:
        _write(_trust_file(root), args["trust"] + "\n")
    if name or args["trust"] or args["status"]:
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
    workdir = configure(root)
    temp = private_temp()
    shim = _powershell_shim(workdir, Path(temp) / "bin")
    command = [str(serena), "start-mcp-server", "--context", "ide"]
    command += ["--agent-interface", "tools", "--log-level", "ERROR"]
    command += ["--enable-web-dashboard", "false", "--open-web-dashboard", "false"]
    if root:
        command += ["--project", str(root)]
    path = os.pathsep.join(
        filter(
            None,
            (
                str(shim) if shim else None,
                os.environ.get("PATH"),
                str(Path.home() / ".local/bin"),
            ),
        )
    )
    environment = dict(
        os.environ, PATH=path, SERENA_HOME=str(DATA), SERENA_USAGE_REPORTING="false"
    )
    # Pyright installs Node with `python -m`, which looks in the project first.
    environment["PYTHONSAFEPATH"] = "1"
    # pwsh sends usage data to Microsoft and looks for a newer version once a day.
    environment.update(POWERSHELL_TELEMETRY_OPTOUT="1", POWERSHELL_UPDATECHECK="Off")
    programs = environment_of(root)
    node, pyright = (
        shlex.quote(str(path)) for path in (PYRIGHT_NODE / "bin/node", PYRIGHT)
    )
    _write(DATA / "uvx", UVX.format(node=node, pyright=pyright), 0o755)
    environment["UVX"] = str(DATA / "uvx")
    if programs:
        environment["PROJECT_PROGRAMS"] = programs
    environment["TMPDIR"] = temp
    os.execve(serena, command, environment)  # noqa: S606 - fixed program, no shell


if __name__ == "__main__":
    sys.exit(main())
