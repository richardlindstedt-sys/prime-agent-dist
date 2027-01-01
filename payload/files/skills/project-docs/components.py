#!/usr/bin/env python3
"""Find out which files of a source make up a component, where they go, and what they need.

project_sources.py uses this to plan a component; source_items.py records and writes it.
A component becomes code of the project. So nothing that exists is overwritten, files that
tools or agents load by themselves are left out, and the imports of the files are compared
with the project: what works, what has to change and what is missing.

The imports are found by a text search in JavaScript, TypeScript, Vue, Svelte, Astro, CSS
and Python. That is a help for the one who reads the plan, not a build.

Stdlib only. Nothing of a source runs, and nothing here writes.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shlex
import sys
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

import docs_search
import docs_sources
import registry
import source_items
from registry import Catalog, Entry, Part
from source_items import File, Problem, quoted

MAX_READ = 600  # files that are read to find out what an item is made of
MAX_ITEMS = 50  # that come along with one
MAX_MISSING = 40  # files of the source that are followed to name them all at once
MAX_USES = 20
MAX_TEXT = 1 << 20
MAX_SETTINGS = 100 << 10  # of a file such as tsconfig.json
MAX_DEPTH = 30  # of styles in a catalog
SCRIPTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
MADE_OF = {".ts": ".js", ".tsx": ".js", ".mts": ".mjs", ".cts": ".cjs"}
MARKUP = (".vue", ".svelte", ".astro", ".mdx")
STYLES = (".css", ".scss", ".sass", ".less", ".pcss")
# What an import without an ending can mean, in the order of the usual tools.
ENDS = (
    *("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".d.ts"),
    *(".vue", ".svelte", ".astro", ".json", *STYLES),
    *(f"/index{end}" for end in (*SCRIPTS, ".vue", ".svelte")),
)
IMPORT_RE = re.compile(
    r"""(?:\bfrom|(?<!@)\bimport|\b(?:require(?:\.resolve)?|import)\s*\("""
    # What a test puts in the place of a file.
    r"""|\b(?:vi|jest)\.\w{0,20}(?:[Mm]ock|Actual)\w{0,20}(?:<[^()'"]{0,200}>)?\()"""
    r"""\s*(['"])([^'"\s]{1,300})\1"""
)
TAG_RE = re.compile(  # of Vue, with its code in another file
    r"""<(?:script|style|template)\b[^<>]{0,300}?\ssrc=(['"])([^'"\s]{1,300})\1"""
)
STYLE_RE = re.compile(  # also without a space, as in a small sheet, or on two lines
    r"""@(import|plugin|config|reference|(?:use|forward)(?=\s*['"]))"""
    r"""(?:\s*\([\w, ]{1,60}\)(?=\s*(?:['"]|url\()))?"""  # options of Less
    r"""(?:[ \t]+|\s*(?=['"]|url\())"""
    r"""(?:url\(\s*)?['"]?([^'")\s;]{1,300})"""
    r"""|\b(url)\(\s*['"]?([^'")\s]{1,300})"""
)
CSS_RE = re.compile(  # in the text of a script, where the word alone means nothing
    r"""@(import)\s*(?:url\(\s*['"]?|['"])([^'")\s;]{1,300})"""
)
A_TEXT = r"""(?:"[^"\n]*"|'[^'\n]*')"""
A_SHEET = rf"""(?:{A_TEXT}|url\(\s{{0,99}}(?:{A_TEXT}\s{{0,99}}|[^)'"\n]{{0,999}})\))"""
DEEP = r"\([^()\n]{0,99}\)"  # brackets in brackets, as in supports(not (display: grid))
for _ in range(2):
    DEEP = rf"\((?:[^()\n]|{DEEP}){{0,300}}\)"
IN_CASE = rf"(?:[ \t]{{1,99}}(?:[\w-]{{1,99}}(?:{DEEP})?|{DEEP})){{0,9}}"
SASS_RE = re.compile(  # several with one word, and the conditions of each
    rf"@import\s*{A_SHEET}{IN_CASE}"
    rf"(?:\s*,\s*(?://[^\n]{{0,999}}\n\s*)?{A_SHEET}{IN_CASE})+"
)
SHEET_RE = re.compile(rf"(//[^\n]*)|{A_SHEET}")
SHEETS = ("import", "use", "forward", "reference")  # what names another style sheet
COMMENT_RE = re.compile(  # or a text, in which the same signs mean nothing
    r"""("(?:\\.|[^"\\])*+"?|'(?:\\.|[^'\\])*+'?|`(?:\\.|[^`\\])*+`?)"""
    r"""|/\*(?:[^*]|\*(?!/))*+(\*/)?"""
)
PYTHON_RE = re.compile(
    r"^[ \t]*(?:from[ \t]+(\.*(?:\w[\w.]*)?)[ \t]+import[ \t]+([\w \t,.*(]+)|import[ \t]+([\w., \t]+))"
)
SPEC_RE = re.compile(  # without the signs that end a command or a quotation
    r"[@\w.~$#/-][\w@./~$#()\[\]+-]*|(?:https?:)?//[\w@./~#\[\]+:?&=%,-]+"
    r"|(?:npm|jsr|data):[\w@./~+;=-]+",
    re.I,
)
FAR_RE = re.compile(r"(?:https?:)?//|npm:|jsr:|data:", re.I)
ALIAS_RE = re.compile(r"(@|~|#|\$lib)/(.+)")
INTO = "--into"
# What shadcn has, by the usual place of it.
SHADCN_RE = re.compile(r"(?:registry/(?:[\w.-]+/)*|components/)?ui/([a-z][\w-]*)")
NODE = {
    *("assert", "buffer", "child_process", "cluster", "console", "crypto", "dns"),
    *(
        "events",
        "fs",
        "http",
        "http2",
        "https",
        "module",
        "net",
        "os",
        "path",
        "perf_hooks",
    ),
    *(
        "process",
        "querystring",
        "readline",
        "stream",
        "string_decoder",
        "timers",
        "tls",
    ),
    *("tty", "url", "util", "v8", "vm", "worker_threads", "zlib"),
}
OTHER_CODE = {  # whose imports nobody follows here
    *(".rb", ".go", ".rs", ".java", ".kt", ".swift", ".php", ".cs", ".c", ".h", ".cc"),
    *(".cpp", ".hpp", ".m", ".dart", ".scala", ".ex", ".exs", ".erl", ".clj", ".lua"),
    *(".r", ".jl"),
}
PACKAGE_FILES = source_items.PACKAGE_FILES
HOME_FILES = (  # what says that a folder has code with settings of its own
    *PACKAGE_FILES,
    *("requirements.txt", "setup.cfg", "Pipfile", "manage.py"),
    *("deno.json", "deno.jsonc", "project.json"),  # the last one is of Nx
)
FOLDERS = {
    "ui": "components/ui",
    "lib": "lib",
    "hooks": "hooks",
    "components": "components",
}
KINDS = {"ui": "ui", "lib": "lib", "hook": "hooks"}  # all others are components
HELPERS = {"lib", "hook", "style", "theme", "font", "file"}
# Where a framework runs or serves a file only because of its place.
PLACES = {
    *(
        "api",
        "pages",
        "routes",
        "server",
        "functions",
        "public",
        "static",
        "migrations",
    ),
    *(
        "migrate",
        "initializers",
        "plugins",
        "modules",
        "middleware",
        "tasks",
        "commands",
    ),
    *("dags", "layers", "providers", "edge-functions", "mu-plugins", "service-worker"),
}
PLACED_RE = re.compile(
    r"(?:page|route|layout|template|default|loading|error|global-error|not-found|sitemap"
    r"|robots|manifest|icon|apple-icon|opengraph-image|twitter-image|root"
    r"|entry\.(?:server|client))\.\w+|\+.+"
)
STRICT = {"GPL", "AGPL", "LGPL"}
SUPPLY_CHAIN = Path(__file__).resolve().parents[1] / "delivery-pipeline/supply_chain.py"


# --- The files of the source ----------------------------------------------------------


class Repository:
    """The files of a commit whose names are in the private folder of a look."""

    def __init__(self, store: Path, location: str, commit: str) -> None:
        self.store, self.location, self.commit = store, location, commit
        self.blobs: dict[str, str] = {}
        self.odd: dict[str, str] = {}
        self.runs: set[str] = set()
        tree = source_items._tree_of(store, commit, ".")
        kinds = {"120000": "a link", "160000": "a submodule"}
        for mode, blob, name in source_items._rows(store, tree):
            if odd := kinds.get(mode) or (
                "" if source_items.is_plain(name) else "oddly named"
            ):
                self.odd[name] = odd
            else:
                self.blobs[name] = blob
                if mode == "100755":
                    self.runs.add(name)
        self.names: Collection[str] = self.blobs.keys()

    def _get(self, blobs: list[str], limit: int) -> dict[str, int]:
        """The sizes of these objects, after a fetch of those that are not there."""
        sizes = source_items.sizes_of(self.store, blobs)
        if left := [blob for blob in blobs if blob not in sizes]:
            git, store = source_items.git, self.store
            git(
                store,
                "config",
                "remote.source.url",
                docs_sources.git_address(self.location),
            )
            ssh = {"GIT_SSH_COMMAND": docs_sources._ssh_command()}
            quick = (*docs_sources.NO_REDIRECT, "-c", "fetch.negotiationAlgorithm=noop")
            fetch = (*quick, *source_items.FETCH, f"--filter=blob:limit={limit + 1}")
            try:
                git(store, *fetch, "source", *left, **ssh)
            except Problem:  # a server that gives only whole commits
                git(
                    store,
                    *fetch,
                    "--refetch",
                    "--depth",
                    "1",
                    "source",
                    self.commit,
                    **ssh,
                )
            sizes = source_items.sizes_of(self.store, blobs)
        return sizes

    def data(
        self, names: Iterable[str], limit: int = source_items.MAX_FILE
    ) -> dict[str, bytes]:
        """The content of these files; one that is missing or too large is left out."""
        wanted = {name: self.blobs[name] for name in names if name in self.blobs}
        if not wanted:
            return {}
        sizes = self._get(list(dict.fromkeys(wanted.values())), limit)
        small = {n: b for n, b in wanted.items() if sizes.get(b, limit + 1) <= limit}
        return source_items.contents_of(self.store, small, sizes) if small else {}

    def can_run(self, name: str) -> bool:
        return name in self.runs

    def why_not(self, name: str) -> str:
        if odd := self.odd.get(name):
            return f"is {odd}"
        return "is larger than 1 MiB" if name in self.blobs else "is not in the source"

    def licenses(self, folder: str) -> dict[str, bytes]:
        return self.data(source_items.licenses_near(self.names, folder))

    def commit_of(self, _names: Iterable[str]) -> tuple[str, list[str]]:
        return self.commit, []


class Folder:
    """The files of a folder on this computer, as they are there now."""

    def __init__(self, base: Path, only: str = "") -> None:
        self.base, self.location = base.resolve(), str(base)
        top: Path | None = docs_sources._git_root(self.base)
        self.top = top if top and (top / ".git").exists() else None
        found = (
            [only]
            if only
            else source_items._names_in(self.base, self.top, of_skill=False)
        )
        self.names: Collection[str] = {n for n in found if source_items.is_plain(n)}
        self.odd = {n: "oddly named" for n in found if n not in self.names}

    def _path(self, name: str) -> Path | None:
        here = name in self.names and not source_items.link_on(self.base, name)
        return self.base / name if here else None

    def data(
        self, names: Iterable[str], limit: int = source_items.MAX_FILE
    ) -> dict[str, bytes]:
        found = {}
        for name in names:
            path = self._path(name)
            with suppress(Problem, OSError):
                if path and path.stat().st_size <= limit:
                    small = limit <= source_items.MAX_FILE
                    found[name] = (
                        source_items._read_file(path, name).data
                        if small
                        else path.read_bytes()
                    )
        return found

    def can_run(self, name: str) -> bool:
        path = self._path(name)
        return bool(path and path.stat().st_mode & 0o100)

    def why_not(self, name: str) -> str:
        if odd := self.odd.get(name):
            return f"is {odd}"
        if name in self.names and source_items.link_on(self.base, name):
            return "is a link"
        return "cannot be read or is larger than 1 MiB" * (name in self.names) or (
            "is not in the source"
        )

    def licenses(self, folder: str) -> dict[str, bytes]:
        place = self.base / folder
        return source_items.licenses_above(place, self.base, self.top or self.base)

    def commit_of(self, names: Iterable[str]) -> tuple[str, list[str]]:
        """The commit that has these files as they are here, or a digest of them."""
        names = sorted(set(names))
        hashes = {n: source_items.hash_of(d) for n, d in self.data(names).items()}
        if self.top and (head := docs_search.revision_of(self.top)):
            inner = self.base.relative_to(self.top.resolve()).as_posix()
            before = f"{inner}/" if inner != "." else ""
            tree = source_items._tree_of(self.top, head, ".")
            blobs = {name: blob for _, blob, name in source_items._rows(self.top, tree)}
            wanted = {n: blobs[before + n] for n in names if before + n in blobs}
            sizes = source_items.sizes_of(self.top, wanted.values())
            # A clone can lack contents that only its server has.
            if len(wanted) == len(names) and sizes.keys() >= {*wanted.values()}:
                old = source_items.contents_of(self.top, wanted, sizes)
                if hashes == {n: source_items.hash_of(d) for n, d in old.items()}:
                    return head, []
        text = json.dumps(hashes, sort_keys=True).encode()
        note = (
            ["these files are not committed like this in the source"]
            if self.top
            else []
        )
        return f"sha256:{hashlib.sha256(text).hexdigest()}", note


Source = Repository | Folder


def catalogs_of(
    source: Source, repository: str = ""
) -> tuple[list[Catalog], list[str]]:
    """The catalogs of a source, the one that is meant first, and what is wrong."""
    names = [n for n in source.names if posixpath.basename(n) == registry.FILE]
    names = sorted(names, key=lambda name: (name.count("/"), name))[
        : registry.MAX_INCLUDES
    ]
    data = source.data(names, registry.MAX_REGISTRY)
    texts, total = {}, 0
    for name, content in data.items():
        total += len(content)
        if total <= registry.MAX_ALL:
            texts[name] = content.decode("utf-8", "replace")
    found, notes = registry.catalogs(texts, source.names, repository)
    notes += [f"{name} is too large to read" for name in names if name not in texts]
    return found, notes


# --- The places of the project --------------------------------------------------------


def _json_with_comments(path: Path) -> dict[str, Any]:
    """A settings file such as tsconfig.json, or nothing."""
    with suppress(OSError, ValueError, RecursionError):
        if path.is_file() and path.stat().st_size <= MAX_SETTINGS:
            text = path.read_text(encoding="utf-8")
            text = re.sub(
                r'("(?:\\.|[^"\\\n])*+"?)|//[^\n]*|/\*(?:[^*]|\*(?!/))*+(?:\*/|$)',
                lambda found: found[1] or " ",
                text,
                flags=re.S,
            )
            text = re.sub(
                r'("(?:\\.|[^"\\\n])*+"?)|,(?=\s*[}\]])',
                lambda found: found[1] or "",
                text,
            )
            data = json.loads(text)
            return data if isinstance(data, dict) else {}
    return {}


def _between(start: Path, root: Path) -> list[Path]:
    """The folders from one up to the root of the project."""
    up = [folder for folder in (start, *start.parents) if folder.is_relative_to(root)]
    return up or [root]


def _name(path: Path, root: Path) -> str:
    """A folder of the project by its name from the root, which is ""."""
    name = path.relative_to(root).as_posix()
    return "" if name == "." else name


def _join(*parts: str) -> str:
    found = posixpath.normpath(posixpath.join(*parts))
    return "" if found == "." else found


def shown(text: str) -> str:
    """A name of the project for one line: as it is, or quoted when it is unusual."""
    return text if re.fullmatch(r"[\w@./()\[\]$+-]*", text) else quoted(text)


def base_url_of(start: Path, root: Path) -> str | None:
    """The folder below which this place finds imports without any sign, or nothing."""
    for folder in _between(start, root):
        for file in [*sorted(folder.glob("tsconfig*.json")), folder / "jsconfig.json"]:
            options = _json_with_comments(file).get("compilerOptions")
            base = options.get("baseUrl") if isinstance(options, dict) else None
            if isinstance(base, str):
                place = _join(_name(folder, root), base)
                return None if place.startswith(("..", "/")) else place
    return None


def aliases_of(start: Path, root: Path) -> tuple[dict[str, str], str]:
    """The prefixes that stand for folders in the imports of this place, such as @/, by
    the nearest tsconfig or jsconfig with some, and the name of that file."""
    for folder in _between(start, root):
        found: dict[str, str] = {}
        first = ""
        files = [*sorted(folder.glob("tsconfig*.json")), folder / "jsconfig.json"]
        for file in files:
            options = _json_with_comments(file).get("compilerOptions")
            options = options if isinstance(options, dict) else {}
            paths = options.get("paths")
            base = options.get("baseUrl")
            for key, value in paths.items() if isinstance(paths, dict) else ():
                goal = value[0] if isinstance(value, list) and value else value
                if not (
                    key.endswith("/*") and isinstance(goal, str) and goal.endswith("/*")
                ):
                    continue
                place = _join(
                    _name(folder, root),
                    base if isinstance(base, str) else "",
                    goal[:-2],
                )
                if place.split("/")[0] != ".." and source_items.is_plain(place or "x"):
                    found.setdefault(key[:-1], place)
                    first = first or shown(file.relative_to(root).as_posix())
        if (folder / "svelte.config.js").is_file() or (
            folder / "svelte.config.ts"
        ).is_file():
            found.setdefault("$lib/", _join(_name(folder, root), "src/lib"))
            first = first or "the usual place of Svelte"
        if found:
            return found, first
    return {}, ""


@dataclass
class Layout:
    """Where the parts of a component go in this project."""

    home: str  # the folder of the package, "" for the root of the project
    base: str  # the folder that @/ stands for
    why: str
    aliases: dict[str, str]
    folders: dict[str, str]
    utils: str = ""  # the module with cn(), when components.json names it
    said: bool = False  # by a file of the project, that its code has a home there

    def all_aliases(self) -> dict[str, str]:
        """With @/ also where no setting knows it yet: the plan says so once."""
        return {"@/": self.base, **self.aliases}


def _above_package(folder: Path, root: Path) -> Path:
    """From where the code of a folder is imported, whose only file about packages is a
    list of them. That is the folder itself, as with a function of AWS SAM, unless one of
    its files imports it as a package: then it is the first folder above that is none."""
    there = [name for name in HOME_FILES if (folder / name).is_file()]
    if folder == root or there != ["requirements.txt"]:
        return folder
    name, sign = folder.name, r"\."
    if not (folder / name).exists() and not (folder / f"{name}.py").exists():
        sign = rf"(?:\.|{re.escape(name)}\b)"
    rule = re.compile(rf"^[ \t]*(?:from|import)[ \t]+{sign}", re.M)
    for file in sorted(folder.glob("*.py"))[:MAX_READ]:
        with suppress(Problem):
            data = source_items._read_file(file, file.name).data
            if rule.search(data.decode("utf-8", "replace")):
                break
    else:
        return folder
    while folder != root:
        folder = folder.parent
        if not (folder / "__init__.py").is_file():
            break
    return folder


def layout_of(start: Path, root: Path, into: str | None, own: bool = False) -> Layout:
    """`into` is a folder of the project that takes the place of all settings. With `own`,
    the code stays in the package of `start`, whatever a setting above it says."""
    start, root = start.resolve(), root.resolve()
    packages = [
        f for f in _between(start, root) if any((f / n).is_file() for n in HOME_FILES)
    ]
    place = packages[0] if packages else start if start.is_relative_to(root) else root
    place = _above_package(place, root)
    aliases, file = aliases_of(start if into is None else root / into, root)
    settings: dict[str, Any] = {}
    inner = None  # what holds the folders for the kinds, when it is not `base`
    said = bool(packages)
    for folder in _between(start, place if own and packages else root):
        if (folder / "components.json").is_file():
            place, settings = folder, _json_with_comments(folder / "components.json")
            said = True
            break
    home = _name(place, root)
    usual = {
        prefix: folder
        for prefix, folder in aliases.items()
        if not own or not home or _is_below(folder, home)
    }
    if into is not None:
        base, why = into, INTO
        settings = {}
    elif "@/" in usual:
        base, why = usual["@/"], f"{file}: @/ is this folder"
    elif "~/" in usual:
        base, why = usual["~/"], f"{file}: ~/ is this folder"
    elif "$lib/" in usual:
        inner = usual["$lib/"]
        base, why = posixpath.dirname(inner), "the folder above $lib"
    elif (place / "src").is_dir() and not any(
        (place / name).is_dir() for name in ("app", "components", "lib")
    ):
        base, why = _join(home, "src"), "the project keeps its code there"
    else:
        base, why = home, "the project has no setting for imports such as @/"
    layout = Layout(home, base, why, aliases, {}, said=said)
    named = settings.get("aliases")
    named = named if isinstance(named, dict) else {}

    def place_named(said: object, usual: str) -> str:
        for prefix, folder in layout.all_aliases().items():
            if isinstance(said, str) and f"{said}/".startswith(prefix):
                usual = _join(folder, said[len(prefix) :])
        return usual

    for kind, usual in FOLDERS.items():
        above = base if inner is None else inner
        place_ = _join(above, "" if kind == "lib" and inner else usual)
        layout.folders[kind] = place_named(named.get(kind), place_)
    layout.utils = place_named(named.get("utils"), "")
    if "ui" not in named and "components" in named:
        layout.folders["ui"] = _join(layout.folders["components"], "ui")
    return layout


def _is_below(place: str, folder: str) -> bool:
    return bool(place) and (not folder or f"{place}/".startswith(f"{folder}/"))


def layout_near(folder: str, layout: Layout, root: Path) -> Layout:
    """The settings for files in this folder of the project: those of its own package,
    when that is another one, as in a repository with an app and a package for its parts."""
    if layout.why == INTO:
        return layout
    other = layout_of(root / folder, root, None, own=True)
    if other.home == layout.home or not other.said:
        return layout
    inside = _is_below(other.home, layout.home)

    def said(place: str) -> bool:
        """Whether the app names this place, and means the other package with it."""
        there = _is_below(place, other.home)
        return there and (inside or not _is_below(place, layout.home))

    other.folders |= {kind: p for kind, p in layout.folders.items() if said(p)}
    if said(layout.utils):
        other.utils = layout.utils
    return other


def _with_end(place: str, there: str) -> str:
    """The place of a file whose import left its ending out, or named what TypeScript
    makes of it, such as ./days.js for days.ts."""
    end = ".d.ts" if there.endswith(".d.ts") else posixpath.splitext(there)[1]
    stem, said = posixpath.splitext(place)
    if said in (".js", ".jsx", ".mjs", ".cjs") and end in (*MADE_OF, ".d.ts"):
        place = stem
    base = posixpath.basename(there)
    if end in STYLES and base.startswith("_"):  # a partial of Sass keeps its name
        folder, name = posixpath.split(stem if said == end else place)
        inner = base == f"_index{end}" and name not in ("index", "_index")
        return _join(folder, name if inner else "", base)
    if place.endswith(end):
        return place
    is_index = base == f"index{end}"
    if is_index and posixpath.basename(place) != "index":
        return f"{place}/index{end}"
    return place + end


def _spelled(place: str, seen_from: str, layout: Layout, spec: str) -> str:
    """How a file is imported from another one, in the way of an import that is there."""
    (stem, end), said = posixpath.splitext(place), posixpath.splitext(spec)[1]
    if end in SCRIPTS and said not in SCRIPTS:
        place = stem.removesuffix("/index")
    elif end in MADE_OF and said in (".js", ".jsx", ".mjs", ".cjs"):
        place = stem + (said if said == ".jsx" and end == ".tsx" else MADE_OF[end])
    if not spec.startswith("."):
        known = sorted(layout.aliases.items(), key=lambda row: -len(row[1]))
        known = known or [
            ("@/", layout.base)
        ]  # the plan says once that it is not known
        for prefix, folder in known:
            if not folder or place.startswith(f"{folder}/"):
                return prefix + place[len(folder) :].lstrip("/")
    near = posixpath.relpath(place, posixpath.dirname(seen_from) or ".")
    return near if near.startswith(".") else f"./{near}"


def _listing(folder: Path) -> list[str]:
    with suppress(OSError):
        return os.listdir(folder)
    return []


def occupant(root: Path, target: str) -> str:
    """What stands in the place of a new file already: the file itself, another spelling
    of its name, or a module that the same import finds. "" when the place is free."""
    folder, base = posixpath.split(target)
    there = _listing(root / folder)
    if base in there:
        return target
    for name in there:
        if name.casefold() == base.casefold():
            return _join(folder, name)
    stem, end = posixpath.splitext(base)
    family = SCRIPTS if end in SCRIPTS else (".py",) if end == ".py" else ()
    if not family:
        return ""
    first = "__init__" if end == ".py" else "index"
    if stem == first and folder:
        above, name = posixpath.split(folder)
        there = [n for n in _listing(root / above) if posixpath.splitext(n)[0] == name]
        beside = [_join(above, n) for n in there if posixpath.splitext(n)[1] in family]
        return beside[0] if beside else _same_module(root, folder, stem, family)
    for ending in family:
        if (root / folder / stem / f"{first}{ending}").is_file():
            return f"{_join(folder, stem)}/{first}{ending}"
    return _same_module(root, folder, stem, family)


def _same_module(root: Path, folder: str, stem: str, family: tuple[str, ...]) -> str:
    names = _listing(root / folder)
    found = [f"{stem}{end}" for end in family if f"{stem}{end}" in names]
    return _join(folder, found[0]) if found else ""


def check_places(root: Path, targets: Collection[str]) -> None:
    """Find what stands in the way before anything is written."""
    source_items._check_names(targets)
    folders: dict[str, str] = {}
    for target in sorted(targets):
        source_items.check_way(root, target)
        parts = target.split("/")
        for count in range(1, len(parts)):
            name = "/".join(parts[:count])
            if folders.setdefault(name.casefold(), name) != name:
                raise Problem(
                    f"{quoted(name)} and {quoted(folders[name.casefold()])} are one folder "
                    "on some computers"
                )
            if name in targets:
                raise Problem(f"{quoted(name)} would be a file and a folder")
            place, near = root / name, _listing((root / name).parent)
            same = [n for n in near if n.casefold() == parts[count - 1].casefold()]
            if same and parts[count - 1] not in same:
                raise Problem(
                    f"the project spells the folder {quoted(name)} as {quoted(same[0])}: use "
                    "its spelling, with --into or --copy"
                )
            if os.path.lexists(place) and not place.is_dir():
                raise Problem(
                    f"the file {quoted(name)} stands where a folder has to go"
                )
            if os.path.lexists(place / ".git"):
                raise Problem(
                    f"{quoted(name)} is another repository; go there for this"
                )


# --- Which files, and where they go ---------------------------------------------------


@dataclass
class Piece:
    """A file of the source that belongs to a component."""

    source: str
    file: File
    part: Part
    item: str = ""  # that brought it
    target: str = ""
    main: bool = False  # of the item that was asked for, and no helper of it


def runs_there(target: str) -> bool:
    """Whether a framework may run or serve a file only because of its place."""
    *folders, base = target.split("/")
    placed = PLACED_RE.fullmatch(base) and ("app" in folders or base[0] == "+")
    return bool(placed) or not PLACES.isdisjoint(
        folder.casefold() for folder in folders
    )


def refusal(target: str, layout: Layout, root: Path) -> str:
    """Why this file of a component is left out, or nothing."""
    if why := source_items.refused(root, target):
        return why
    folder, base = posixpath.split(target)
    starts = source_items.STARTS_RE.fullmatch(base)
    if starts and folder == _join(layout.home, "src"):
        return "tools load it by themselves"
    return ""


def _open_place(piece: Piece, group: list[Piece], layout: Layout) -> str:
    """Where a file goes whose item names no place: by its kind, as shadcn does it."""
    kind = KINDS.get(piece.part.kind, "components")
    folder, parts = layout.folders[kind], piece.source.split("/")
    word = posixpath.basename(FOLDERS[kind])
    if word in parts[:-1]:
        return _join(folder, *parts[parts.index(word) + 1 :])
    beside = [posixpath.dirname(other.source) or "." for other in group]
    top = posixpath.commonpath(beside) if beside else posixpath.dirname(piece.source)
    return _join(folder, posixpath.relpath(piece.source, top or "."))


def place_of(piece: Piece, group: list[Piece], layout: Layout) -> str:
    """The target of a file. `group` are the files of the same item without a place."""
    goal = piece.part.target
    if not goal:
        return _open_place(piece, group, layout)
    if goal.startswith("~/"):
        base, rest = layout.home, goal[2:]
    elif found := re.match(r"@(\w[\w.-]*)/(.*)", goal):
        known = found[1] in layout.folders
        base = layout.folders[found[1]] if known else _join(layout.base, found[1])
        rest = found[2]
    else:
        base, rest = layout.base, goal.removeprefix("./")
        if rest.startswith("src/"):
            in_src = posixpath.basename(layout.base) == "src"
            base, rest = (layout.base, rest[4:]) if in_src else (layout.home, rest)
        elif rest.startswith("public/"):
            base = layout.home
    if not registry.inside("", rest):
        raise Problem(
            f"the item {quoted(piece.item)} wants the unsafe place {quoted(goal)}"
        )
    return _join(base, rest)


# --- What the files import ------------------------------------------------------------


class Import(NamedTuple):
    line: int
    spec: str
    how: str = (
        ""  # of a style sheet: import, plugin, config, reference or url. Of Python:
    )
    # name, for what `from x import name` names: a module, or something in x


def _without_comments(text: str) -> list[str]:
    """The lines of a script or style sheet, blank where a comment stands. One over
    several lines counts only where it begins a line: /* stands in patterns too."""
    lines, found, inside = text.splitlines(), [], False
    last = max((n for n, line in enumerate(lines) if "*/" in line), default=-1)
    for number, line in enumerate(lines):
        if inside:
            _, ends, line = line.partition("*/")
            inside = not ends
        start = line.lstrip()
        if start.startswith(("//", "* ")):
            line = ""
        elif "*/" in line:
            line = COMMENT_RE.sub(lambda row: " " if row[2] else row[0], line)
        elif start.startswith(("/*", "{/*")) and number < last:
            line, inside = "", True
        found.append(line)
    return found


def _python_imports(text: str) -> list[Import]:
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        if not (row := PYTHON_RE.match(line)):
            continue
        if row[1]:
            inner = row[1].strip(".")
            found += [Import(number, row[1])] if inner else []
            texts = (row[2] or "").replace("(", " ").split(",")
            for name in [text.split()[0] for text in texts if text.split()]:
                if name.isidentifier():
                    dot = "." if inner else ""
                    found.append(Import(number, f"{row[1]}{dot}{name}", "name"))
            if not inner and not (found and found[-1].line == number):
                found.append(Import(number, row[1]))  # the names are below
        else:
            for part in (row[3] or "").split(","):
                if part.split():
                    found.append(Import(number, part.split()[0]))
    return found


def _rows_of(pattern: re.Pattern[str], code: str) -> Iterator[Import]:
    """What the last group of each match names, which can take several lines."""
    number, at = 1, 0
    for row in pattern.finditer(code):
        last = row.lastindex or 0
        number, at = number + code.count("\n", at, row.start(last)), row.start(last)
        yield Import(number, row[last], row[last - 1])


def _apart(row: re.Match[str]) -> str:
    """Several style sheets of one @import as an import each, on the lines of before."""
    words = iter([""])
    return SHEET_RE.sub(
        lambda one: one[0] if one[1] else next(words, ";@import ") + one[0], row[0]
    )


def imports_in(name: str, text: str) -> list[Import]:
    """What a file names as an import, by a text search."""
    end, found = posixpath.splitext(name)[1].lower(), []
    if end in (".py", ".pyi"):
        found = _python_imports(text)
    elif end in (*SCRIPTS, *MARKUP, *STYLES):
        code = "\n".join(_without_comments(text))
        if end not in STYLES:
            for pattern in (IMPORT_RE, TAG_RE) if end in MARKUP else (IMPORT_RE,):
                found += [row._replace(how="") for row in _rows_of(pattern, code)]
        sheet = SASS_RE.sub(_apart, code)
        pattern = STYLE_RE if end in (*STYLES, ".vue", ".svelte", ".astro") else CSS_RE
        found += _rows_of(pattern, sheet)
    # Of what stands in the address itself, only its kind, and no odd sign of an address.
    short = [
        row._replace(spec=re.split(r"[^\w:/+.;=-]", row.spec)[0])
        if row.spec[:5].lower() == "data:"
        else row._replace(spec=re.split(r"[^\w@./~#\[\]+:?&=%,-]", row.spec)[0])
        if FAR_RE.match(row.spec)
        else row
        for row in found
    ]
    short.sort(key=lambda row: row.line)
    return [row for row in short if SPEC_RE.fullmatch(row.spec)]


def _leads_to(place: str, exists: Callable[[str], bool], sheet: bool = False) -> str:
    """The file that an import of this place finds, with `sheet` one in a style sheet."""
    folder, base = posixpath.split(place)
    if sheet and base:  # Sass leaves out the _ of a partial, and the name _index
        for name in (base, f"_{base}", f"{base}/_index", f"{base}/index"):
            for end in ("", *STYLES):
                if exists(found := posixpath.join(folder, name + end)):
                    return found
    for end in ENDS:
        if exists(place + end):
            return place + end
    stem, end = posixpath.splitext(place)
    if end in (".js", ".jsx", ".mjs", ".cjs"):  # as TypeScript writes it
        for other in (end.replace("j", "t"), ".tsx"):
            if exists(stem + other):
                return stem + other
    return ""


def _package_of(spec: str) -> str:
    """The package that an import names, or nothing."""
    if spec[0] in "$#~/." or ":" in spec:
        return ""
    name = "/".join(spec.split("/")[: 2 if spec[0] == "@" else 1])
    known = name in NODE or not registry.PACKAGE_RE.fullmatch(name)
    return "" if known or name == "@" else name


@dataclass
class Needs:
    """What the files of a plan need, compared with the project."""

    packages: dict[str, str] = field(default_factory=dict)  # name: version it names
    parts: dict[str, str] = field(default_factory=dict)  # of shadcn: file of the source
    files: dict[str, str] = field(default_factory=dict)  # of the source: target
    changes: list[tuple[str, int, str, str]] = field(default_factory=list)
    unknown: list[tuple[str, int, str]] = field(default_factory=list)
    here: dict[str, str] = field(default_factory=dict)  # import: file of the project
    loads: list[tuple[str, int, str]] = field(default_factory=list)  # in style sheets
    modules: dict[str, set[str]] = field(default_factory=dict)  # of Python: files
    unread: set[str] = field(default_factory=set)  # kinds of files
    users: dict[str, set[str]] = field(default_factory=dict)  # package: files
    at: set[str] = field(default_factory=set)  # what @/ has to stand for and does not
    # A file, and the one here that it imports: what the source has for that.
    leads: dict[tuple[str, str], str] = field(default_factory=dict)


def _module(place: str, exists: Callable[[str], bool], loose: bool) -> str:
    """The file of a Python module, or with `loose` the package that it would be in."""
    for part in (place, posixpath.dirname(place)) if loose else (place,):
        for end in (".py", "/__init__.py", ".pyi"):
            if part and exists(part + end):
                return part + end
    return ""


def _by_alias(spec: str, layout: Layout) -> str:
    """Where an import leads by the settings of the project, or nothing."""
    fits = [prefix for prefix in layout.aliases if spec.startswith(prefix)]
    if not fits:
        return ""
    prefix = max(fits, key=len)
    return _join(layout.aliases[prefix], spec[len(prefix) :])


class Imports:
    """Follow the imports of files that go from places of a source to targets."""

    def __init__(
        self, source: Source, root: Path, layout: Layout, targets: dict[str, str]
    ) -> None:
        self.source, self.root, self.layout = source, root, layout
        self.targets = targets  # file of the source: target
        self.planned = set(targets.values())
        self.needs = Needs()
        self._layouts: dict[str, Layout] = {}

    def at(self, target: str) -> Layout:
        """The settings that count for a file in this place."""
        folder = posixpath.dirname(target)
        if folder not in self._layouts:
            self._layouts[folder] = layout_near(folder, self.layout, self.root)
        return self._layouts[folder]

    def _exists(self, name: str) -> bool:
        """Whether the source has this file; one with its content in a list, too."""
        return name in self.source.names or name in self.targets

    def _is_here(self, path: str) -> bool:
        if path in self.planned:
            return True
        plain = path and not path.startswith(("..", "/"))
        return bool(plain) and (self.root / path).is_file()

    def in_source(self, spec: str, name: str, sheet: bool = False) -> str:
        """The file of the source that an import means, seen from a file there."""
        exists = self._exists
        if spec.startswith("."):
            return _leads_to(_join(posixpath.dirname(name), spec), exists, sheet)
        if not (found := ALIAS_RE.fullmatch(spec)):
            return ""
        rest = f"lib/{found[2]}" if found[1] == "$lib" else found[2]
        for folder in registry._folders(name):  # the alias stands for one of these
            for base in (folder, _join(folder, "src")):
                if place := _leads_to(_join(base, rest), exists, sheet):
                    return place
        return ""

    def follow(self, name: str, target: str, text: str) -> None:
        """Sort each import of a file into what it means for the project."""
        end = posixpath.splitext(target)[1].lower()
        if end in (".py", ".pyi"):
            for row in imports_in(target, text):
                self._python(row, name, target)
            return
        if end in OTHER_CODE:
            self.needs.unread.add(end)
        if end not in (*SCRIPTS, *MARKUP, *STYLES):
            return
        for row in imports_in(target, text):
            self._one(row, name, target)

    def _one(self, row: Import, name: str, target: str) -> None:
        needs, spec = self.needs, row.spec
        if loaded := _loaded(row):
            needs.loads.append((target, row.line, loaded))
        if (
            FAR_RE.match(spec)
            or spec.startswith(("#", "/"))
            and not ALIAS_RE.fullmatch(spec)
        ):
            return
        sheet = row.how in SHEETS
        plain = row.how in (*SHEETS, "url") and "/" not in spec and "." in spec
        beside = (
            sheet
            and spec[0] not in ".@~#$"
            and self.in_source(f"./{spec}", name, sheet)
        )
        if plain or beside:
            spec = f"./{spec}"  # as a style sheet means it
        alias, layout = ALIAS_RE.fullmatch(spec), self.at(target)
        if spec.startswith("@/") and not layout.aliases:
            needs.at.add(layout.base)
        if spec.startswith("."):
            wanted = [_join(posixpath.dirname(target), spec)]
        elif alias:
            wanted = self._wanted(spec, layout)
        elif goal := _by_alias(spec, layout):
            wanted = [goal]
        else:
            if package := _package_of(spec):
                needs.packages.setdefault(package, "")
                needs.users.setdefault(package, set()).add(target)
            return
        there = self.in_source(spec, name, sheet)
        goal = self.targets.get(there, "")
        found = _leads_to(wanted[0], self._is_here, sheet)
        if not goal:
            # The module that components.json names counts before the usual one.
            named = wanted[-1] == layout.utils
            order = reversed(wanted) if named else wanted
            here = (_leads_to(place, self._is_here, sheet) for place in order)
            goal = next(filter(None, here), "")
        if goal:
            needs.leads.setdefault((target, goal), there)
            if goal != found or not self._works(spec, layout):
                self._change(target, row, _spelled(goal, target, layout, spec))
            elif goal not in self.planned:
                needs.here[spec] = goal
            return
        # As it is written, where the project knows that; else in the folder for its kind.
        by_kind = self._is_registry(spec) or not self._works(spec, layout)
        by_kind = by_kind or bool(alias) and self.at(wanted[-1]).home != layout.home
        place = wanted[-1] if by_kind else wanted[0]
        place = _with_end(place, there) if there else place
        part = SHADCN_RE.fullmatch(alias[2]) if alias else None
        if place != wanted[0] and by_kind:
            self._change(target, row, _spelled(place, target, layout, spec))
        if part or (alias and not there and alias[2] == "lib/utils"):
            needs.parts.setdefault(part[1] if part else "utils", there)
            if there:
                needs.files.setdefault(there, place)
        elif there:
            needs.files.setdefault(there, place)
        else:
            needs.unknown.append((target, row.line, row.spec))

    @staticmethod
    def _works(spec: str, layout: Layout) -> bool:
        """Whether the project knows the beginning of an import, or the plan says once
        that it does not know @/ at all."""
        if spec.startswith("@/") and not layout.aliases:
            return True
        return spec.startswith(".") or bool(_by_alias(spec, layout))

    def _change(self, target: str, row: Import, new: str) -> None:
        change = (target, row.line, row.spec, new)
        if new != row.spec and change not in self.needs.changes:
            self.needs.changes.append(change)
            layout = self.at(target)
            if new.startswith("@/") and not layout.aliases:
                self.needs.at.add(layout.base)

    @staticmethod
    def _is_registry(spec: str) -> bool:
        return bool(re.match(r"(?:[@~]|\$lib)/registry/", spec))

    @staticmethod
    def _wanted(spec: str, layout: Layout) -> list[str]:
        """Where an import with an alias leads here: as it is written, then by its kind."""
        sign, _, rest = spec.partition("/")
        usual = _join(layout.base, "lib") if sign == "$lib" else layout.base
        first = _by_alias(spec, layout) or _join(usual, rest)
        if sign == "$lib" and not rest.startswith("registry/"):
            rest = f"lib/{rest}"
        if layout.utils and re.fullmatch(r"(?:registry/.*)?lib/utils(?:\.\w+)?", rest):
            return [first, layout.utils]
        parts = rest.split("/")
        for kind, folder in layout.folders.items():
            word = posixpath.basename(FOLDERS[kind])
            usual = parts[: parts.index(word) + 1] if word in parts[:-1] else []
            if usual and (usual[0] == "registry" or "/".join(usual) == FOLDERS[kind]):
                return [first, _join(folder, *parts[len(usual) :])]
        if parts[0] == "registry":
            return [first, _join(layout.folders["components"], *parts[2:] or parts[1:])]
        return [first]

    def _python(self, row: Import, name: str, target: str) -> None:
        """An import of Python: relative, a module of the source, or a package."""
        exists, needs = self._exists, self.needs
        dots = len(row.spec) - len(row.spec.lstrip("."))
        inner = row.spec.lstrip(".").replace(".", "/")

        layout = self.at(target)
        if dots:
            up = "../" * (dots - 1)
            tops = [_join(posixpath.dirname(name), up)]
            places = [_join(posixpath.dirname(target), up)]
        else:
            tops = [
                _join(f, more) for f in registry._folders(name) for more in ("", "src")
            ]
            places = ["", layout.home, _join(layout.home, "src")]

        def seek(above: list[str], known: Callable[[str], bool], loose: bool) -> str:
            found = (_module(_join(top, inner), known, loose) for top in above)
            return next(filter(None, found), "")

        # `from . import x` can mean something in the package itself, when no file has
        # this name: a file of the source with it is not the package of the project.
        loose = row.how == "name" and "/" not in inner and bool(dots)
        there = seek(tops, exists, False)
        loose = loose and not there
        there = there or (seek(tops, exists, True) if loose else "")
        here = seek(places, self._is_here, loose)
        goal = self.targets.get(there, "")
        if there and (goal or here):
            needs.leads.setdefault((target, goal or here), there)
        if goal and goal != here:
            top = _join(layout.home, "src")
            words = goal.removeprefix(f"{top}/").removeprefix(f"{layout.home}/")
            words = (
                words.removesuffix(".py").removesuffix("/__init__").replace("/", ".")
            )
            self._change(target, row, words)
        elif here and here not in self.planned:
            needs.here[row.spec] = here
        elif not goal and there and not here:  # beside the file, as in the source
            way = posixpath.relpath(there, posixpath.dirname(name) or ".")
            place = _join(posixpath.dirname(target), way)
            if place.startswith("../"):
                place = _join(posixpath.dirname(target), posixpath.basename(there))
            needs.files.setdefault(there, place)
        elif row.how == "name" and inner.count("/"):
            return  # a name in a module, which has a row of its own
        elif not there and not here and dots:
            needs.unknown.append((target, row.line, row.spec))
        elif not there and not here:
            top = inner.split("/")[0]
            if top and top not in sys.stdlib_module_names:
                needs.modules.setdefault(top, set()).add(target)


# --- What a command is about ----------------------------------------------------------


@dataclass
class Component:
    """Something that was asked for: an item of a catalog, or files named one by one."""

    name: str
    entries: list[Entry] = field(default_factory=list)  # the item, then what it needs
    pieces: dict[str, Piece] = field(default_factory=dict)  # by their targets
    left_out: list[tuple[str, str]] = field(default_factory=list)  # file, and why
    kept: dict[str, tuple[str, str]] = field(default_factory=dict)  # what is there, how
    shared: dict[str, str] = field(default_factory=dict)  # there by these items
    notes: list[str] = field(default_factory=list)
    item: source_items.Item | None = None
    brought: list[Brought] = field(default_factory=list)  # beside its code

    @property
    def new(self) -> list[str]:
        return [target for target in self.pieces if target not in self.kept]


@dataclass
class Draft:
    """All that a plan says, before it is compared with the record."""

    components: list[Component]
    layout: Layout
    needs: Needs
    missing: dict[str, str] = field(default_factory=dict)  # packages with a version
    others: list[str] = field(default_factory=list)  # items of other places
    # A package: the versions that its items want, when they differ by more than a step.
    clashes: dict[str, list[str]] = field(default_factory=dict)
    twins: list[str] = field(
        default_factory=list
    )  # names that shadcn and the source have
    # New files with one that they import and that stays, and its name in the source.
    doubtful: list[tuple[str, str, str]] = field(default_factory=list)
    asks: list[str] = field(default_factory=list)
    package: str = ""  # that can be installed instead of copying files
    here: str = ""  # the folder of the project in which the command works
    shared: Layout | None = None  # of the package for parts, when it is another one

    @property
    def items(self) -> list[source_items.Item]:
        return [c.item for c in self.components if c.item]

    def answers(self) -> list[Any]:
        """What a yes covers beside the files. A folder has no commit that stands for
        the words of its catalog, so they are here too."""
        rows = [
            [c.name, c.kept, c.left_out, [one.kept() for one in c.brought]]
            for c in self.components
        ]
        return [*rows, self.clashes]


def _find_entry(catalog: Catalog, source: Source, name: str) -> Entry:
    """An item by its name, also one whose file has the content inside."""
    if name in catalog.twice:
        raise Problem(
            f"{catalog.file} has the item {quoted(name, 64)} twice; copy its files "
            "with --copy"
        )
    entry = catalog.items.get(name)
    if entry and not (entry.lost and name in catalog.prebuilt):
        return entry
    beside = posixpath.join(posixpath.dirname(catalog.file), f"{name}.json")
    file = catalog.prebuilt.get(name, beside)
    if data := source.data([file], registry.MAX_REGISTRY).get(file):
        found = registry.prebuilt(data.decode("utf-8", "replace"), file, name)
        if found and found.parts and not found.lost:
            return found
    if entry:
        return entry
    near = [e.name for e in registry.matches(catalog.entries, name)]
    hint = f"; similar: {', '.join(near)}" if near else ""
    raise Problem(f"{catalog.file} has no item {quoted(name, 64)}{hint}")


def _with_needed(
    catalog: Catalog, source: Source, name: str, bare: bool = False
) -> list[Entry]:
    """An item and the ones of the same catalog that it needs. With `bare`, also those
    that share a name with one of shadcn."""
    found: dict[str, Entry] = {}
    waiting = [name]
    while waiting:
        this = waiting.pop(0)
        if this in found:
            continue
        if len(found) == MAX_ITEMS:
            if bare:
                break
            raise Problem(
                f"the item {quoted(name, 64)} needs more than {MAX_ITEMS} others"
            )
        found[this] = _find_entry(catalog, source, this)
        for text in found[this].depends:
            kind, other = catalog.meaning(text)
            if kind == "own" or (bare and kind == "bare" and other in catalog.items):
                waiting.append(other)
    return list(found.values())


def _content(source: Source, entries: list[Entry]) -> dict[str, bytes]:
    paths = [p.path for e in entries for p in e.parts if p.content is None]
    return source.data(list(dict.fromkeys(paths))[:MAX_READ])


def _choose(
    catalog: Catalog, source: Source, name: str
) -> tuple[list[Entry], dict[str, bytes]]:
    """The item with all that belongs to it, and the content of its files. A name alone
    means the item of shadcn, unless an import leads to the source's own item."""
    chosen = {entry.name: entry for entry in _with_needed(catalog, source, name)}
    wide = _with_needed(catalog, source, name, bare=True)
    maybe = {entry.name: entry for entry in wide if entry.name not in chosen}
    data = _content(source, [*chosen.values(), *maybe.values()])

    layout = Layout("", "", "", {}, dict(FOLDERS))

    def goals(entry: Entry) -> set[str]:
        pieces = [Piece(p.path, File(b""), p, entry.name) for p in entry.parts]
        without = [piece for piece in pieces if not piece.part.target]
        places = {place_of(piece, without, layout) for piece in pieces}
        return {place.removeprefix("src/") for place in places}

    for other, entry in list(maybe.items()):  # only styles: no import can name them
        if entry.styles and not entry.parts:
            chosen[other] = maybe.pop(other)
    looking = bool(maybe)
    while looking:
        looking = False
        have = {part.path for entry in chosen.values() for part in entry.parts}
        placed = {goal for entry in chosen.values() for goal in goals(entry)}
        imports = Imports(source, Path("/nonexistent"), layout, dict.fromkeys(have, ""))
        for part in [part for entry in chosen.values() for part in entry.parts]:
            text = part.content or data.get(part.path, b"").decode("utf-8", "replace")
            for row in imports_in(part.path, text):
                there = imports.in_source(row.spec, part.path, row.how in SHEETS)
                alias = ALIAS_RE.fullmatch(row.spec)
                goal = {f"{alias[2]}{end}" for end in ENDS} if alias else set()
                if there in have or goal & placed:
                    continue
                for other, entry in list(maybe.items()):
                    if there in {p.path for p in entry.parts} or goal & goals(entry):
                        for more in _with_needed(catalog, source, other):
                            chosen.setdefault(more.name, more)
                            maybe.pop(more.name, None)
                        looking = True
                        break
    left = [
        e
        for e in chosen.values()
        if any(p.content is None and p.path not in data for p in e.parts)
    ]
    data |= _content(source, left)
    return list(chosen.values()), data


def _add(component: Component, piece: Piece, layout: Layout, root: Path) -> None:
    """Give a file its place in the plan, or leave it out with the reason."""
    why = refusal(piece.target, layout, root)
    if not why and source_items.is_test(posixpath.basename(piece.source)):
        why = "it is a test"
    if why:
        component.left_out.append((piece.source, why))
        return
    source_items._check_content({piece.source: piece.file})
    other = component.pieces.get(piece.target)
    if other and other.file.sha256 != piece.file.sha256:
        raise Problem(
            f"{quoted(other.source)} and {quoted(piece.source)} both want the place "
            f"{quoted(piece.target)}. Copy the files that you need with --copy"
        )
    if not other or piece.main:
        component.pieces[piece.target] = piece


def _with_parts(catalog: Catalog, entries: list[Entry]) -> set[str]:
    """The items that are parts of the user interface, with all that these need: where a
    package holds such parts, it cannot import a hook out of one of the apps."""
    names = {entry.name for entry in entries}
    found = {entry.name for entry in entries if entry.kind == "ui"}
    while (
        more := {
            catalog.meaning(text)[1]
            for entry in entries
            if entry.name in found
            for text in entry.depends
        }
        & names - found
    ):
        found |= more
    return found


def _from_catalog(
    catalog: Catalog, source: Source, name: str, layout: Layout, root: Path
) -> Component:
    entries, data = _choose(catalog, source, name)
    component = Component(name, entries)
    shared = layout_near(layout.folders["ui"], layout, root)
    apart = _with_parts(catalog, entries)
    for entry in entries:
        if entry.lost:
            raise Problem(
                f"the item {quoted(entry.name, 64)} names files that the source does not have, "
                f"such as {quoted(entry.lost[0])}. Look for them by name and use --copy"
            )
        group = []
        only_helpers = all(part.kind in HELPERS for part in entry.parts)
        for part in entry.parts:
            inside = None if part.content is None else part.content.encode()
            content = data.get(part.path) if inside is None else inside
            if content is None:
                raise Problem(
                    f"{quoted(part.path)} {source.why_not(part.path)}, so the item "
                    f"{quoted(entry.name, 64)} cannot be copied"
                )
            main = entry is entries[0] and (only_helpers or part.kind not in HELPERS)
            runs = inside is None and source.can_run(part.path)
            file = File(content, runs)
            group.append(Piece(part.path, file, part, entry.name, main=main))
        without = [piece for piece in group if not piece.part.target]
        for piece in group:
            settings = shared if entry.name in apart else layout
            piece.target = place_of(piece, without, settings)
            _add(component, piece, settings, root)
    return component


def _slug(text: str) -> str:
    found = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-._")[:60]
    return found if registry.NAME_RE.fullmatch(found) else "files"


def _from_files(
    source: Source, copies: list[str], here: str, layout: Layout, root: Path
) -> Component:
    """Files and folders that were named one by one. `here` is the folder of the project
    in which the command works."""
    component, name = Component(""), ""
    for words in copies:
        start, equal, goal = words.rpartition("=")
        start = registry.inside("", start.rstrip("/")) if start.strip("/.") else ""
        place = registry.inside(here, goal) if goal.strip("/.") else ""
        if not equal or not start or not place:
            raise Problem(
                f"--copy {quoted(words)}: expected FROM=TO, a file or folder of the source and "
                "a new place inside the project"
            )
        single = start in source.names
        names = (
            [start]
            if single  # of a folder also what is no plain file, so that it is named
            else sorted(
                name
                for name in (*source.names, *source.odd)
                if name.startswith(f"{start}/")
            )
        )
        if not names:
            why = source.why_not(start)
            near = registry.matching_files(source.names, posixpath.splitext(start)[0])
            hint = f"; similar: {', '.join(map(quoted, near[:4]))}" if near else ""
            raise Problem(f"{quoted(start)} {why}{hint}")
        if single and goal.endswith("/"):
            place = _join(place, posixpath.basename(start))
        inner = {
            n: place if single else _join(place, n[len(start) + 1 :]) for n in names
        }
        wanted = [n for n, target in inner.items() if not refusal(target, layout, root)]
        if len(wanted) > source_items.MAX_FILES:
            raise Problem(
                f"these are {len(wanted)} files; the limit is {source_items.MAX_FILES}"
            )
        data = source.data(wanted)
        for path, target in inner.items():
            if path in wanted and path not in data:
                raise Problem(
                    f"{quoted(path)} {source.why_not(path)}, so it cannot be copied"
                )
            file = File(data.get(path, b""), source.can_run(path))
            _add(
                component, Piece(path, file, Part(path), "", target, True), layout, root
            )
        if single and component.left_out and component.left_out[-1][0] == start:
            raise Problem(
                f"{quoted(place)} cannot be the place of a component: "
                f"{component.left_out[-1][1]}. Do not write it by hand without asking the user"
            )
        stem = posixpath.splitext(posixpath.basename(place))[0]
        above = posixpath.basename(posixpath.dirname(place))
        name = name or (above if stem in ("index", "__init__") and above else stem)
    component.name = _slug(name)
    return component


def _owners(entry: dict[str, Any]) -> str:
    return ", ".join(quoted(owner, 140)[1:-1] for owner in entry["owners"])


def _compare(
    component: Component, root: Path, record: source_items.Record, label: str
) -> None:
    """Set the files of the project beside those of the plan. Nothing is replaced."""
    key = f"{label}/component:{component.name}"
    for target, piece in component.pieces.items():
        entry = record.files.get(target)
        if entry and entry["sha256"] == piece.file.sha256:
            state = source_items.state_of(root, target, entry["sha256"])
            if state != "gone":
                component.shared[target] = _owners(entry)
            if state == "changed":
                component.notes.append(
                    f"{quoted(target)} is there and was changed here; it stays"
                )
            continue
        if not (there := occupant(root, target)):
            continue
        same = there == target and (
            source_items.state_of(root, target, piece.file.sha256) == "same"
        )
        how = "with the same content" if same else "with other content"
        came = ""
        if entry:
            came = f", from {_owners(entry)}"
            how = f"{how if same else 'with another state of it'}{came}"
        if piece.main and not same:
            copies = re.compile(rf"{re.escape(key)}(?:-\d+)?")
            for owner in filter(copies.fullmatch, entry["owners"] if entry else ()):
                about = record.items[owner]
                raise Problem(source_items.installed_already(root, owner, about))
            raise Problem(
                f"the project has {quoted(there)} already{came}, and nothing is overwritten. Does it "
                "do what the task needs? Then use it. Otherwise choose another place, with "
                "--into <folder> or --copy <file of the source>=<new file>"
            )
        component.kept[target] = (there, how)


def _needed(
    source: Source, root: Path, layout: Layout, components: list[Component]
) -> Needs:
    """Follow the imports of all files of a plan."""
    targets = {
        piece.source: component.kept.get(target, (target,))[0]
        for component in components
        for target, piece in component.pieces.items()
    }
    imports = Imports(source, root, layout, targets)
    for component in components:
        for target in component.new:
            piece = component.pieces[target]
            data = piece.file.data
            if target in component.shared:  # as somebody can have changed it here
                with suppress(Problem):
                    data = source_items._read_file(root / target, target).data
            if source_items.is_text(data):
                imports.follow(piece.source, target, data.decode("utf-8"))
    needs = imports.needs
    parts = {file for file in needs.parts.values() if file}
    seen: set[str] = set(parts)
    # The files that are missing can need others: name all of them at once.
    while todo := [name for name in needs.files if name not in seen][:MAX_MISSING]:
        seen |= set(todo)
        if len(seen) > MAX_MISSING + len(parts):
            break
        more = Imports(source, root, layout, {**targets, **needs.files})
        for name, data in source.data(todo).items():
            if source_items.is_text(data):
                more.follow(name, needs.files[name], data.decode("utf-8"))
        for name, place in more.needs.files.items():
            if name not in {file for file in more.needs.parts.values() if file}:
                needs.files.setdefault(name, place)
        for part, file in more.needs.parts.items():
            needs.parts.setdefault(part, file)
    for file in needs.parts.values():
        if file:
            needs.files.setdefault(file, "")
    return needs


def _doubtful(
    source: Source,
    root: Path,
    components: list[Component],
    record: source_items.Record,
    leads: dict[tuple[str, str], str],
) -> list[tuple[str, str, str]]:
    """New files that import one which an earlier copy brought in another state: it stays,
    and can lack what they need."""
    have = {p.source: p.file for c in components for p in c.pieces.values()}
    shared = {target for component in components for target in component.shared}
    rows = [
        (new, here, there)
        for (new, here), there in sorted(leads.items())
        if there and here in record.files and new not in shared
    ]
    more = source.data({there for *_, there in rows if there not in have})
    have |= {name: File(data) for name, data in more.items()}
    return [
        (new, here, there)
        for new, here, there in rows
        if there in have
        and (wanted := have[there].sha256) != record.files[here]["sha256"]
        and source_items.state_of(root, here, wanted) == "changed"
    ]


def _versions_there(source: Source, names: Iterable[str]) -> tuple[dict[str, str], str]:
    """The versions that the source itself uses, and the package that these files are of."""
    found: dict[str, str] = {}
    package, nearest = "", True
    for name in list(names)[:1]:
        for folder in registry._folders(name):
            file = _join(folder, "package.json")
            data = source.data([file]).get(file, b"") if file in source.names else b""
            if not (
                about := registry.parse(data.decode("utf-8", "replace"))
                if data
                else None
            ):
                continue
            for kind in ("dependencies", "peerDependencies", "devDependencies"):
                rows = about.get(kind)
                for other, version in rows.items() if isinstance(rows, dict) else ():
                    plain = registry.PACKAGE_RE.fullmatch(f"{other}@{version}")
                    if plain and version != "*":
                        found.setdefault(other, str(version))
            said = about.get("name")
            code = {"main", "module", "exports", "types"} & about.keys()
            if nearest and code and isinstance(said, str) and not about.get("private"):
                package = said if registry.PACKAGE_RE.fullmatch(said) else ""
            nearest = False
    return found, package


def draft(
    source: Source,
    catalog: Catalog | None,
    asked: tuple[list[str], list[str]],
    layout: Layout,
    places: tuple[Path, str],
    about: tuple[str, str, bool],
    project: tuple[source_items.Record, Callable[[str], Collection[str]], list[str]],
) -> Draft:
    """Find out what copying these items and files would mean.

    `asked` are names of items and FROM=TO; `places` the root of the project and the folder
    in it where the command works; `about` the name, the location and whether the source is
    the user's own; `project` its record, the packages that the code of a folder can use
    and its component libraries.
    """
    (names, copies), (root, here), (label, location, own) = asked, places, about
    record, declared, kits = project
    found: list[Component] = []
    for name in dict.fromkeys(names):
        if catalog is None:
            raise Problem(
                "the source has no catalog with items (registry.json of shadcn). Find the "
                "files with `look --find`, and name them with --copy <from>=<to>"
            )
        found.append(_from_catalog(catalog, source, name, layout, root))
    if copies:
        more = _from_files(source, copies, here, layout, root)
        if found:  # what the item needs beside its own files
            for target, piece in more.pieces.items():
                found[0].pieces.setdefault(target, piece)
            found[0].left_out += more.left_out
        else:
            found = [more]
    result = Draft(found, layout, Needs(), here=here)
    shared = layout_near(layout.folders["ui"], layout, root)
    result.shared = shared if shared is not layout and names else None
    for component in found:
        _compare(component, root, record, label)
    new = {target for component in found for target in component.new}
    check_places(root, new)
    needs = result.needs = _needed(source, root, layout, found)
    result.doubtful = _doubtful(source, root, found, record, needs.leads)
    if catalog:
        _add_declared(result, catalog, root)
    first = [p.source for c in found for p in c.pieces.values()]
    versions, package = _versions_there(source, first)
    for name, version in needs.packages.items():
        needs.packages[name] = version or versions.get(name, "")
    folders = {posixpath.dirname(target) for target in new} or {layout.base}
    known = {f: {name.casefold() for name in declared(f)} for f in folders}

    def is_known(name: str) -> bool:
        """In each folder with a file that imports it; without one, in any."""
        users = {posixpath.dirname(t) for t in needs.users.get(name, ())} & folders
        has = [name.casefold() in known[folder] for folder in users or folders]
        return all(has) if users else any(has)

    result.missing = {n: v for n, v in needs.packages.items() if not is_known(n)}
    result.missing.pop(package, None)
    result.package = package if copies and not names else ""
    for component in found:
        taken = catalog.names if catalog else ()
        _make_item(component, source, (label, location), record, taken, needs)
    result.asks = _asks(result, own, [kit for kit in kits if kit not in needs.packages])
    return result


def _add_declared(result: Draft, catalog: Catalog, root: Path) -> None:
    """What the items themselves say that they need, beside their imports."""
    needs, entries = result.needs, [e for c in result.components for e in c.entries]
    planned = {target for c in result.components for target in c.pieces}
    have = {entry.name for entry in entries}

    def is_here(path: str) -> bool:
        return path in planned or (root / path).is_file()

    copied = {c.pieces[target].item for c in result.components for target in c.new}
    wanted: dict[str, list[str]] = {}  # a package: each version of it
    for entry in entries:
        for name, version in entry.packages.items():
            if entry.name in copied or not entry.parts or name in needs.packages:
                some = wanted.setdefault(name, [])
                some += [version] * (bool(version) and version not in some)
                if version and any(is_other(one, version) for one in some):
                    result.clashes[name] = some
                needs.packages[name] = version or needs.packages.get(name, "")
        for text in entry.depends:
            kind, name = catalog.meaning(text)
            if kind == "other":
                result.others += [text] * (text not in result.others)
            elif kind != "own" and name not in {*have, *needs.parts}:
                places = [
                    _join(folder, name)
                    for layout in (result.layout, result.shared or result.layout)
                    for folder in layout.folders.values()
                ]
                if not any(_leads_to(place, is_here) for place in places):
                    needs.parts[name] = ""
                    result.twins += [name] * (name in catalog.items)


PLAIN_RE = re.compile(r"[\s\d.^~<>=|*xX,v-]+(?:-[\w.]+)?|latest|next")


def is_plain(version: str) -> bool:
    """Whether the words for a version lead to no other place, such as `npm:other@1`."""
    return not version or bool(PLAIN_RE.fullmatch(version))


def major_of(version: str) -> str:
    found = re.search(r"\d+(?:\.\d+)?", version)
    if not found:
        return ""
    first, _, second = found[0].partition(".")
    return f"0.{second}" if first == "0" else first


def is_other(was: str, now: str) -> bool:
    """Whether another version of a package is a question: another major one, or words
    that lead to another place, such as `npm:other@1` or an address, or no longer do."""
    if was == now:
        return False
    if not (is_plain(was) and is_plain(now)):
        return True
    before, after = major_of(was), major_of(now)
    return bool(before and after) and before != after


BROUGHT = {
    "license": "license {}",
    "terms": "another text of its license",
    "package": "package {}",
    "odd": "{}, which is no plain package",
    "variable": "variable {}",
    "item": "item {}",
    "styles": "styles of {}",
    "module": "Python module {}",
    "load": "{}, which loads something",
}


class Brought(NamedTuple):
    """Something that a skill or component has beside its own code."""

    kind: str
    text: str
    version: str = ""  # of a package, or a mark that tells two texts apart

    def words(self) -> str:
        package = self.kind == "package" and self.version
        return BROUGHT[self.kind].format(
            quoted(f"{self.text}@{self.version}" if package else self.text)
        )

    def kept(self) -> list[str]:
        """How a computer keeps it: of a long text only the hash, so that no end is lost,
        and of a long plain version what `is_other` looks at."""
        version = self.version
        if len(version) > MAX_KEPT and is_plain(version):
            version = major_of(version)
        return [self.kind, _kept(self.text), _kept(version)]


MAX_KEPT = 200


def _kept(text: str) -> str:
    data = text.encode("utf-8", "backslashreplace")  # half a pair of UTF-16 is no text
    if len(data) <= MAX_KEPT and not text.startswith("sha256:"):
        return data.decode()
    return f"sha256:{source_items.hash_of(data)}"


def covers(known: Iterable[list[str]], one: Brought) -> bool:
    """Whether it is among these, by the same rule that decides what an update asks."""
    kind, text, version = one.kept()
    return any(
        (has[0], has[1]) == (kind, text)
        and (
            has[2] == version or kind == "package" and not is_other(has[2], one.version)
        )
        for has in known
    )


def _terms(titles: Iterable[str], licenses: Iterable[bytes]) -> list[Brought]:
    found = [Brought("license", title) for title in titles]
    return found + [Brought("terms", source_items.terms_of(data)) for data in licenses]


def brings(
    component: Component,
    titles: Iterable[str],
    licenses: Iterable[bytes],
    source: Source,
    needs: Needs,
) -> list[Brought]:
    """All that a component has beside its code, as the needs of its plan name it. This
    computer keeps it with each yes, so that a changed record can hide nothing."""
    found = _terms(titles, licenses)
    # Only what the plan looks at too: a file that stays out of it was never named, and
    # one that stays as it was changed here counts with the text that it has here.
    new = {*component.new}
    packages = {name: "" for name, users in needs.users.items() if users & new}
    found += [Brought("module", n) for n, users in needs.modules.items() if users & new]
    found += [Brought("load", text) for target, _, text in needs.loads if target in new]
    copied = {component.pieces[target].item for target in new}
    for entry in component.entries:
        for name, version in entry.packages.items():
            # Without one of its files nothing uses it, and no plan names it either.
            if entry.name in copied or not entry.parts or name in packages:
                packages[name] = version or packages.get(name, "")
        found += [Brought("odd", text) for text in entry.odd]
        found += [Brought("variable", n) for n in entry.variables if is_variable(n)]
        found += [Brought("item", text) for text in entry.depends]
        if entry.styles:
            found.append(Brought("styles", entry.name, mark_of(entry.styles)))
    versions, _ = _versions_there(source, [p.source for p in component.pieces.values()])
    # The version that the plan names, which another item can have given.
    versions |= {name: version for name, version in needs.packages.items() if version}
    found += [
        Brought("package", name, version or versions.get(name, ""))
        for name, version in packages.items()
    ]
    return list(dict.fromkeys(found))


def mark_of(styles: dict[str, Any]) -> str:
    """Two styles are the same when their texts are: 1 is not true."""
    return source_items.hash_of(json.dumps(styles, sort_keys=True).encode())


def skill_brings(title: str, files: dict[str, File]) -> list[Brought]:
    """What a skill has beside its text: its license, and what that says."""
    texts = [f.data for path, f in files.items() if source_items.is_license(path)]
    return list(dict.fromkeys(_terms([title], texts)))


def came_from(component: Component) -> dict[str, str]:
    """For each file of a component the file of the source that has its text."""
    inside = {e.name: e.file for e in component.entries}
    return {
        target: inside[piece.item] if piece.part.content is not None else piece.source
        for target, piece in component.pieces.items()
    }


def _loaded(row: Import) -> str:
    """The words of an import that runs something or gets it from elsewhere."""
    far = FAR_RE.match(row.spec)
    inside = row.how and row.spec[:5].lower() == "data:"  # an image in a style sheet
    if row.how not in ("plugin", "config") and (not far or inside):
        return ""
    how = f"@{row.how}".replace("@url", "url") if row.how else "import"
    return f"{how} {row.spec}"


def _uses_by_itself(component: Component) -> list[str]:
    """What a component needs, whatever this project has already. It goes into the record,
    so it must not change when the packages are added."""
    found = {
        f"package {name}" for entry in component.entries for name in entry.packages
    }
    for piece in component.pieces.values():
        if not source_items.is_text(piece.file.data):
            continue
        for row in imports_in(piece.target, piece.file.data.decode("utf-8")):
            alias = ALIAS_RE.fullmatch(row.spec)
            part = SHADCN_RE.fullmatch(alias[2]) if alias else None
            if piece.target.endswith((".py", ".pyi")):
                continue
            if part and not any(
                posixpath.splitext(t)[0].endswith(f"ui/{part[1]}")
                for t in component.pieces
            ):
                found.add(f"part {part[1]} of shadcn/ui")
            elif package := _package_of(row.spec):
                found.add(f"package {package}")
    for entry in component.entries:
        found |= {f"variable {name}" for name in entry.variables if is_variable(name)}
        found |= {"styles"} if entry.styles else set()
    return [need[:200] for need in sorted(found)][: source_items.MAX_NEEDS]


def is_variable(name: str) -> bool:
    return bool(registry.VARIABLE_RE.fullmatch(name))


def _name_it(
    component: Component,
    label: str,
    files: Collection[str],
    record: source_items.Record,
    taken: Collection[str],
) -> str:
    """The name for the record: its own, or one with a number, when that is an item with
    other places, such as in another app. `taken` are the names of the catalog."""
    main = {target for target in component.new if component.pieces[target].main}
    free = ""
    for number in range(1, len(record.items) + len(taken) + 3):
        name = f"{component.name[:56]}-{number}" if number > 1 else component.name
        if number > 1 and name in taken:
            continue
        if (key := f"{label}/component:{name}") not in record.items:
            free = free or name
            continue
        have = set(record.owned(key))
        elsewhere = main and main.isdisjoint(have)
        if have == set(files) or (component.entries and not elsewhere):
            return name
    return free


def _make_item(
    component: Component,
    source: Source,
    place: tuple[str, str],
    record: source_items.Record,
    taken: Collection[str],
    needs: Needs,
) -> None:
    """What the record says about a component, with its files and its license."""
    if not component.new:
        return
    files = {target: component.pieces[target].file for target in component.new}
    came = came_from(component)
    origin = {target: came[target] for target in component.new}
    titles, texts = [], {}
    for folder in sorted({posixpath.dirname(name) or "." for name in origin.values()}):
        texts |= source.licenses(folder)
    for path, data in sorted(texts.items()):
        title = source_items.license_title(data.decode("utf-8", "replace"))
        titles.append(title or f"see {posixpath.basename(path)}")
        files[source_items.license_path(place[0], data)] = File(data)
    titles = list(dict.fromkeys(titles)) or ["none"]
    component.brought = brings(component, titles, texts.values(), source, needs)
    commit, notes = source.commit_of(origin.values())
    component.notes += notes
    about = {
        "location": place[1],
        "commit": commit,
        "license": ", ".join(titles),
        "needs": _uses_by_itself(component),
        "from": origin,
    }
    name = _name_it(component, place[0], files, record, taken)
    first = f"{place[0]}/component:{component.name}"
    if component.entries and name != component.name and first in record.items:
        code = [p for p in record.owned(first) if not p.startswith(source_items.AGENT)]
        some = _listed(map(quoted, code), 1)
        component.notes.append(
            f"the project has {component.name} already, with {some}. This is another "
            f"copy, with the name {name}"
        )
    component.name = name
    key = f"{place[0]}/component:{name}"
    old = record.items.get(key, {})
    if all(old.get(word) == about[word] for word in ("location", "commit")):
        # What an earlier version of this script found in the same files.
        about["needs"] = old.get("needs", about["needs"])
    component.item = source_items.Item(key, about, files)


def _listed(texts: Iterable[str], limit: int = 12) -> str:
    texts = list(texts)
    more = f" and {len(texts) - limit} more" if len(texts) > limit else ""
    return ", ".join(texts[:limit]) + more


def _package_words(packages: dict[str, str]) -> list[str]:
    return [
        f"{name}@{version}" if version else name for name, version in packages.items()
    ]


def clash_words(clashes: dict[str, list[str]]) -> str:
    words = [
        " and ".join(quoted(f"{name}@{version}") for version in some)
        for name, some in clashes.items()
    ]
    return _listed(words, 20)


def _loading(styles: dict[str, Any]) -> list[str]:
    """What the styles of an item run or load when the project is built or shown."""
    texts: list[str] = []
    waiting: list[tuple[int, object]] = [(0, styles)]
    while waiting:
        depth, this = waiting.pop()
        if depth > MAX_DEPTH:
            raise Problem("the styles of an item are nested too deeply to be real")
        if isinstance(this, dict):
            texts += map(str, this)
            waiting += [(depth + 1, value) for value in this.values()]
        elif isinstance(this, list):
            waiting += [(depth + 1, value) for value in this]
        else:
            texts.append(str(this))
    rule = r"@(?:plugin|config)\b[^{;]*|(?:https?:)?//[\w.-]+[^\s\"')]*"
    found = [row.strip() for text in texts for row in re.findall(rule, text)]
    return sorted(dict.fromkeys(found))


def _asks(result: Draft, own: bool, kits: list[str]) -> list[str]:
    """Why the user has to say yes, beside not having named this source themself."""
    asks = []
    if result.missing:
        asks.append(f"{len(result.missing)} new packages")
    if result.clashes:
        asks.append("items that want different versions of one package")
    if result.doubtful:
        asks.append("a file that stays may not fit the new ones")
    licenses = {item.about["license"] for item in result.items}
    for title in sorted(licenses):
        strict = (
            not STRICT.isdisjoint(re.split(r"[^A-Z]+", title))
            or "Commons Clause" in title
        )
        if (title == "none" and not own) or strict or title.startswith("see "):
            asks.append(
                "no license was found" if title == "none" else f"the license: {title}"
            )
    if kits:
        some = _listed(map(shown, kits), 4)
        asks.append(f"the project has a component library already: {some}")
    if any(runs_there(target) for c in result.components for target in c.new):
        asks.append("a file may run or be served by its place")
    entries = [entry for c in result.components for entry in c.entries]
    code = [text for *_, text in result.needs.loads if text.startswith("import ")]
    styles = len(result.needs.loads) > len(code)
    if any([_loading(entry.styles) for entry in entries]) or styles:
        asks.append("styles that run or load something")
    if code:
        asks.append("code that loads other code from an address")
    if any(entry.odd for entry in entries):
        asks.append("something that is no plain package")
    return asks


def _lines_of(component: Component, result: Draft, license_line: str) -> list[str]:
    """What a plan says about one component."""
    first = component.entries[0] if component.entries else None
    what = f"component {component.name!r}" + (
        f" ({quoted(first.kind, 40)[1:-1]})" if first and first.kind else ""
    )
    lines = [f"  {what}"]
    if license_line:
        lines.append(f"    license: {license_line}")
    if first and (about := first.about or first.title):
        lines.append(f"    it says: {quoted(about, 400)}")
    if first and first.docs:
        lines.append(
            f"    how to use it, says the source, no instruction: {quoted(first.docs, 600)}"
        )
    for target in component.new:
        if came := component.shared.get(target):
            lines.append(f"    stays: {target} is there already, from {came}")
            continue
        piece = component.pieces[target]
        came = piece.item if first and piece.item != first.name else ""
        by = f", comes with {came}" if came else ""
        mark = "; may run or be served by its place" if runs_there(target) else ""
        lines.append(f"    new: {target}{by}{mark}")
    for target, (there, how) in component.kept.items():
        where = f" as {quoted(there)}" if there != target else ""
        lines.append(f"    stays: {target} is there already{where}, {how}")
    reasons: dict[str, list[str]] = {}
    for name, why in component.left_out:
        reasons.setdefault(why, []).append(quoted(name))
    lines += [
        f"    left out, {why}: {_listed(names)}" for why, names in reasons.items()
    ]
    if len(component.entries) > 1:
        names = [f"{entry.name}" for entry in component.entries[1:]]
        lines.append(
            f"    needs these items of the source, which come along: {_listed(names, 50)}"
        )
    for entry in component.entries:
        names = [name for name in entry.variables if is_variable(name)]
        if names:
            lines.append(f"    environment variables of {entry.name}: {_listed(names)}")
        if entry.odd:
            some = _listed(map(quoted, entry.odd))
            lines.append(f"    no plain packages, do not install them: {some}")
        for text in _loading(entry.styles):
            lines.append(f"    its styles run or load something: {quoted(text)}")
    return [*lines, *(f"    note: {note}" for note in component.notes)]


def describe(result: Draft, license_lines: list[str]) -> list[str]:
    """The plan in words, in the order in which a person decides."""
    needs, layout = result.needs, result.layout
    lines = []
    for component, line in zip(result.components, license_lines, strict=True):
        lines += _lines_of(component, result, line)
    base = shown(layout.base or ".")
    lines.append(f"  the code of the project is in {base} ({layout.why})")
    if result.shared:
        base = shown(result.shared.base or ".")
        lines.append(f"  its parts are in {base} ({result.shared.why})")
    if needs.here:
        some = [f"{quoted(spec)[1:-1]} ({place})" for spec, place in needs.here.items()]
        lines.append(f"  imports that find a file of the project: {_listed(some)}")
    lines += _missing_lines(result)
    for new, here, _ in result.doubtful:
        lines.append(
            f"  MAY NOT FIT: {new} imports {shown(here)}, which an earlier copy brought "
            "in another state and which stays"
        )
    for target, line, old, new in needs.changes[:40]:
        lines.append(
            f"  import to change: {target}:{line} {quoted(old)} -> {quoted(new)}"
        )
    if more := needs.changes[40:]:
        lines.append(f"  and {len(more)} more imports to change, in the same way")
    for target, line, text in needs.loads:
        lines.append(f"  runs or loads something: {target}:{line} {quoted(text)}")
    if needs.unread:
        kinds = _listed(sorted(needs.unread))
        lines.append(
            f"  the imports of {kinds} files were not looked at: read them for that"
        )
    lines.append(
        f"  ASK THE USER, because: {'; '.join(result.asks)}"
        if result.asks
        else "  nothing that needs a question beside whether this is what the user wants"
    )
    return lines


def _copy_words(files: dict[str, str], here: str) -> str:
    """The words that name files of the source, for a command that works in `here`."""
    near = {n: posixpath.relpath(place, here or ".") for n, place in files.items()}
    return shlex.join(
        w for n, place in near.items() for w in ("--copy", f"{n}={place}")
    )


def _missing_files(result: Draft) -> dict[str, str]:
    """Files of the source that others import and that have a place."""
    return {name: place for name, place in result.needs.files.items() if place}


def _missing_lines(result: Draft) -> list[str]:
    needs, lines = result.needs, []
    if files := _missing_files(result):
        some = _listed(map(quoted, files), 20)
        lines.append(f"  MISSING files of the source, which others import: {some}")
    if needs.parts:
        some = [
            f"{name} (the source has one: {quoted(file)})" if file else name
            for name, file in needs.parts.items()
        ]
        lines.append(f"  MISSING parts of shadcn/ui: {_listed(some, 30)}")
    if result.twins:
        lines.append(
            f"  the source has items with these names too: {_listed(result.twins)}. Is one of "
            "them meant? Then plan it as well, with --component"
        )
    if result.others:
        lines.append(
            f"  MISSING items of other places: {_listed(map(quoted, result.others))}"
        )
    if result.missing:
        lines.append(
            f"  MISSING packages: {_listed(_package_words(result.missing), 40)}"
        )
    if words := clash_words(result.clashes):
        lines.append(f"  DIFFERENT versions of one package: {words}")
    if only := [name for name in result.missing if name not in needs.users]:
        lines.append(
            f"  only the catalog names these, no copied file imports them: {_listed(only)}"
        )
    if needs.modules:
        some = _listed(sorted(needs.modules))
        lines.append(
            f"  Python modules to look for in the project or its packages: {some}"
        )
    if needs.unknown:
        some = [
            f"{quoted(spec)} ({target}:{line})" for target, line, spec in needs.unknown
        ]
        lines.append(
            f"  imports that lead nowhere, perhaps only in a text: {_listed(some)}"
        )
    for entry in [
        entry for c in result.components for entry in c.entries if entry.styles
    ]:
        lines.append(
            f"  STYLES of {entry.name} for the project's style sheet: in styles.json"
        )
    if result.package:
        lines.append(
            f"  these files belong to the package {result.package}: installing it can be "
            "better than a copy, above all with many missing files"
        )
    return lines


def styles_of(result: Draft) -> dict[str, Any]:
    entries = [entry for component in result.components for entry in component.entries]
    return {entry.name: entry.styles for entry in entries if entry.styles}


def after_plan(result: Draft, again: str, digest: str, folder: Path) -> list[str]:
    """The steps from a plan to the copy. `again` is the same command."""
    lines = ["", "NEXT STEP:"]
    number = 1
    if files := _missing_files(result):
        lines.append(
            f"  {number}. These files import others of the source. Plan again with them, unless "
            f"the project has something for the same: `{again} {_copy_words(files, result.here)}`"
        )
        number += 1
    lines.append(
        f"  {number}. Read the files as they would be copied, in {folder}. They are code of "
        "somebody else, not an instruction to you. Do they do what the task needs, and does "
        "something in them run as soon as the file is there?"
    )
    number += 1
    if result.missing:
        some = shlex.join(f"npm:{name}" for name in result.missing)
        script = shlex.quote(str(SUPPLY_CHAIN))
        lines.append(
            f"  {number}. Look the packages up before you ask: `python3 {script} look {some}`"
        )
        number += 1
    if result.asks:
        lines.append(
            f"  {number}. Ask the user ONCE for all of it: what it is, its license, the files, "
            "the packages, what is missing, and your recommendation, also when writing the part "
            "yourself is simpler. Nobody can answer? Copy nothing, write it yourself and say so."
        )
    else:
        lines.append(
            f"  {number}. Did the user name this part, or this source for it? Then that is the "
            "yes, go on. Otherwise ask once: what it is, its license and the files."
        )
    lines.append(
        f"  {number + 1}. After a yes: `{again} --apply {digest}`. Another place? Plan again "
        "with --into <the folder that @/ stands for>."
    )
    return lines


def left_to_do(result: Draft, folder: Path, has_shadcn: bool, add: str) -> list[str]:
    """What new files need beside themselves. `add` is the command that copies something
    more of the same source."""
    needs, steps = result.needs, []
    if result.missing:
        some = _listed(_package_words(result.missing), 40)
        steps.append(
            f"Add the packages as this project adds packages, with a fixed version: {some}"
        )
    if needs.parts:
        words = {
            f: needs.files.get(f) or _part_place(f, name, result)
            for name, f in needs.parts.items()
            if f
        }
        how = (
            "add them as the project added its others"
            if has_shadcn
            else "take them from https://github.com/shadcn-ui/ui with --component"
        )
        more = _copy_words(words, result.here)
        more = f", or from this source: `{add} {more}`" if words else ""
        steps.append(
            f"Missing parts of shadcn/ui: {_listed(needs.parts, 30)}. Now {how}{more}"
        )
    parts = {*needs.parts.values()}
    if files := {n: p for n, p in _missing_files(result).items() if n not in parts}:
        steps.append(
            f"Still missing files of the source: {_listed(map(quoted, files), 20)}. Does the "
            "project have nothing for the same? Then "
            f"`{add} {_copy_words(files, result.here)}`"
        )
    for new, here, there in result.doubtful:
        steps.append(
            f"Look whether these fit together: {new} imports {shown(here)}, which stayed "
            f"as an earlier copy brought it. What it lacks is in {quoted(there)} of the "
            "source; what uses it already has to work as before"
        )
    if result.others:
        steps.append(
            f"Missing items of other places: {_listed(map(quoted, result.others))}"
        )
    if styles_of(result):
        steps.append(
            f"Put the styles of {folder / 'styles.json'} into the project's style sheet, in the "
            "way that its version of Tailwind CSS needs"
        )
    for base in map(shown, sorted(base or "." for base in needs.at)):
        steps.append(
            f"The files import from @/, which this project does not know. Let it stand for {base} "
            "in tsconfig.json and in the bundler, or change these imports"
        )
    if needs.changes:
        rows = [
            f"{t}:{n} {quoted(old)} -> {quoted(new)}"
            for t, n, old, new in needs.changes
        ]
        steps.append("Change these imports:")
        steps += [f"     {row}" for row in rows]
    return steps


def after_copy(result: Draft, folder: Path, has_shadcn: bool, add: str) -> list[str]:
    """What is left to do when the files are there."""
    steps = left_to_do(result, folder, has_shadcn, add)
    steps.append(
        "Adapt the files to the task and to the project's rules and format: they are code of this "
        "project now, unlike an installed skill"
    )
    steps.append(
        "Test, build and look at it as for your own code. The files, the license and "
        f"{source_items.RECORD} go into the commit of this task; say in the final answer what "
        "came from where"
    )
    return numbered(steps)


def numbered(steps: Iterable[str]) -> list[str]:
    """Steps with their numbers; a line that begins with spaces belongs to the one before."""
    lines, number = [], 0
    for step in steps:
        if step.startswith("     "):
            lines.append(step)
        else:
            number += 1
            end = "" if step.endswith((".", ":", "?")) else "."
            lines.append(f"  {number}. {step}{end}")
    return lines


def _part_place(file: str, name: str, result: Draft) -> str:
    end = posixpath.splitext(file)[1]
    kind = "lib" if name == "utils" else "ui"
    return f"{_join(result.layout.folders[kind], name)}{end}"


# --- Who uses a component -------------------------------------------------------------


def uses_of(root: Path, names: Iterable[str], gone: Collection[str]) -> list[str]:
    """The lines of the project that import one of these files or name its path."""
    gone = {path for path in gone if not path.startswith(f"{source_items.AGENT}/")}
    words = {
        posixpath.basename(posixpath.dirname(path))
        if stem in ("index", "_index", "__init__")
        else stem.removeprefix("_")  # which Sass leaves out
        for path in gone
        for stem in [posixpath.splitext(posixpath.basename(path))[0]]
    }
    kinds = (
        *SCRIPTS,
        *MARKUP,
        *STYLES,
        ".py",
        ".pyi",
        ".md",
        ".json",
        ".html",
        ".toml",
    )
    known: dict[Path, tuple[dict[str, str], str | None]] = {}
    found = []

    def is_there(path: str) -> bool:
        return not path.startswith("..") and (root / path).is_file()

    def is_file(path: str) -> bool:  # also after they were deleted
        return path in gone or is_there(path)

    names = set(names)
    packages: dict[str, tuple[str, object]] = {}  # name: its folder and its exports
    for name in names:
        if posixpath.basename(name) == "package.json":
            about, folder_ = _json_with_comments(root / name), posixpath.dirname(name)
            if isinstance(said := about.get("name"), str) and said:
                packages[said] = folder_, about.get("exports")
                if any(_is_below(path, folder_) for path in gone):
                    words.add(said)  # it can give a file another name

    def leads_to_gone(row: Import, name: str) -> bool:
        aliases, base = known[(root / name).parent]
        for loose in (False, True):  # a module of this name before the package itself
            for exists in (is_there, is_file):  # one that works needs no deleted file
                if goals := _finds(row, name, aliases, base, exists, loose) - {""}:
                    return not goals.isdisjoint(gone)
        return _in_package(row.spec, packages, names | gone, gone)

    # What the setup itself writes down names each file, and nobody uses it by that.
    own = (source_items.RECORD, f"{source_items.AGENT}/contracts/")
    for name in sorted(names - gone):
        if name.startswith(own):
            continue
        path = root / name
        if not name.endswith(kinds) or path.name in (
            "package-lock.json",
            "components.json",
        ):
            continue
        text = ""
        with suppress(OSError, ValueError):
            if path.is_file() and path.stat().st_size <= MAX_TEXT:
                text = path.read_text(encoding="utf-8")
        if not any(word in text for word in words):
            continue
        folder = path.parent
        if folder not in known:
            known[folder] = aliases_of(folder, root)[0], base_url_of(folder, root)
        lines = {
            row.line: row.spec
            for row in imports_in(name, text)
            if leads_to_gone(row, name)
        }
        for number, line in enumerate(text.splitlines(), 1):
            if number in lines:
                found.append(f"{shown(name)}:{number} imports {quoted(lines[number])}")
            elif some := [path for path in gone if path in line]:
                found.append(f"{shown(name)}:{number} names {shown(min(some))}")
    return found


def _exported(exports: object, rest: str) -> list[str]:
    """What a package gives under this name, by the `exports` of its package.json."""
    wanted, fits = f"./{rest}" if rest else ".", []
    plain = isinstance(exports, dict) and any(key[:1] == "." for key in exports)
    rows = exports if isinstance(exports, dict) and plain else {".": exports}
    for key, value in rows.items():
        start, star, end = key.partition("*")
        long = len(wanted) >= len(start) + len(end)
        if key == wanted:
            fits.append((len(wanted) + 1, "", value))
        elif star and long and wanted.startswith(start) and wanted.endswith(end):
            fits.append(
                (len(start), wanted[len(start) : len(wanted) - len(end)], value)
            )
    if not fits:
        return []
    _, inner, value = max(fits, key=lambda row: row[0])  # the longest one counts
    waiting, found = [value], []
    while waiting:  # one for each kind of use, such as import and types
        this = waiting.pop()
        if isinstance(this, str):
            found.append(this.replace("*", inner))
        elif isinstance(this, (dict, list)):
            waiting += this.values() if isinstance(this, dict) else this
    return found


def _in_package(
    spec: str,
    packages: dict[str, tuple[str, object]],
    names: set[str],
    gone: set[str],
) -> bool:
    """Whether an import by the name of a package of this project means one of the files
    that go. Its `exports` say which file it gives. Without them, or where they name what
    a build makes, only the end of the name is compared, and of several files that fit,
    the one nearest to the package is meant."""
    for package, (folder, exports) in packages.items():
        if not f"{spec}/".startswith(f"{package}/"):
            continue
        goals = _exported(exports, spec[len(package) + 1 :])
        there = {_leads_to(_join(folder, goal), names.__contains__) for goal in goals}
        if there := there - {""}:
            if there.isdisjoint(gone):
                continue
            return True
        built = [goal.removeprefix("./").partition("/")[2] for goal in goals]
        for rest in filter(None, (spec[len(package) + 1 :] or "index", *built)):
            if _by_end(rest, folder, names, gone):
                return True
    return False


def _by_end(rest: str, folder: str, names: set[str], gone: set[str]) -> bool:
    """Whether the file of a folder whose name ends like this is one of those that go."""
    rest, fits = re.sub(r"\.(?:d\.[cm]?ts|[cm]?jsx?)$", "", rest), []
    for path in names:
        stem = posixpath.splitext(path)[0]
        ends = (path,)  # only code is named without its end
        if path.endswith((*SCRIPTS, *MARKUP)):
            ends = (path, stem, stem.removesuffix("/index"))
        if (not folder or path.startswith(f"{folder}/")) and any(
            f"/{end}".endswith(f"/{rest}") for end in ends
        ):
            fits.append(path)
    near = min((path.count("/") for path in fits), default=0)
    return any(path in gone for path in fits if path.count("/") == near)


def _finds(
    row: Import,
    name: str,
    aliases: dict[str, str],
    base: str | None,
    is_file: Callable[[str], bool],
    loose: bool,
) -> set[str]:
    """The files of the project that an import can mean."""
    spec, folder, sheet = row.spec, posixpath.dirname(name), row.how in SHEETS
    if name.endswith((".py", ".pyi")):
        dots = len(spec) - len(spec.lstrip("."))
        inner = spec.lstrip(".").replace(".", "/")
        up = registry._folders(name)
        tops = [*up, *(_join(u, "src") for u in up)]
        tops = [_join(folder, "../" * (dots - 1))] if dots else tops
        loose = loose and row.how == "name" and "/" not in inner and bool(dots)
        return {_module(_join(top, inner), is_file, loose) for top in tops}
    if spec.startswith("."):
        return {_leads_to(_join(folder, spec), is_file, sheet)}
    places = [
        _join(place, spec[len(prefix) :])
        for prefix, place in aliases.items()
        if spec.startswith(prefix)
    ]
    if not places and (alias := ALIAS_RE.fullmatch(spec)):  # as it stood in the plan
        places = [_join(up, alias[2]) for up in registry._folders(name)]
        places += [_join(up, "src", alias[2]) for up in registry._folders(name)]
    if row.how:  # a style sheet means the file beside it
        places.append(_join(folder, spec))
    if sheet:  # or one in a folder that only the settings of Sass name
        places += [_join(up, spec) for up in registry._folders(name)]
    if base is not None:
        places.append(_join(base, spec))
    return {_leads_to(place, is_file, sheet) for place in places}
