#!/usr/bin/env python3
"""Understand the catalogs of components that a source has, in the format of shadcn.

A catalog is a registry.json with items, or with a list of others that it includes. The
search and the installation both use this, so it imports nothing of this skill and reads
no file: it gets the texts and the names of the files that the source has.

What a catalog says is data of somebody else. Whatever does not have the usual form is
left out and counted, never followed.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlsplit

FILE = "registry.json"
MAX_REGISTRY = 5 << 20  # bytes of one file; the shadcn CLI has the same limit
MAX_ALL = 20 << 20  # of all of them in one source
MAX_ITEMS = 5_000
MAX_INCLUDES = 100
MAX_TRIES = 10_000  # to find out where the paths of a file start
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# A package of the npm registry, with a version or tag; no address, alias or file.
PACKAGE_RE = re.compile(
    r"((?:@[a-z0-9~][\w.~-]*/)?[a-z0-9~][\w.~-]*)(?:@([\^~]?[\w.*+-]+))?", re.I
)
VARIABLE_RE = re.compile(r"[A-Z][A-Z0-9_]{0,99}")
# On these hosts, the owner and the repository say whose file it is.
SHARED_HOSTS = {
    *("raw.githubusercontent.com", "github.com", "cdn.jsdelivr.net", "gitlab.com"),
    *("gist.githubusercontent.com", "bitbucket.org", "unpkg.com", "esm.sh"),
}
SHADCN = {"ui.shadcn.com", "@shadcn"}
DEMO_RE = re.compile(
    r"(?:^|[^a-z])(?:demos?|examples?|internal|test|stor(?:y|ies))", re.I
)
STOP = {"a", "an", "and", "the", "for", "with", "of", "to", "in", "on", "or", "my"}


@dataclass(frozen=True)
class Part:
    """A file of an item."""

    path: str  # in the source; for a prebuilt item only what it says
    kind: str = ""  # ui, lib, hook, component, block, page, file, ...
    target: str = ""  # where it wants to go
    content: str | None = None  # a prebuilt item has it inside


@dataclass
class Entry:
    """An item of a catalog."""

    name: str
    kind: str = ""
    title: str = ""
    about: str = ""
    words: str = ""  # its categories
    parts: list[Part] = field(default_factory=list)
    depends: list[str] = field(default_factory=list)
    packages: dict[str, str] = field(default_factory=dict)  # with the version it names
    odd: list[str] = field(default_factory=list)  # packages that are no plain names
    variables: list[str] = field(default_factory=list)
    styles: dict[str, Any] = field(default_factory=dict)  # css, cssVars and tailwind
    docs: str = ""
    file: str = ""  # that declares it
    lost: list[str] = field(default_factory=list)  # paths that the source does not have

    @property
    def is_demo(self) -> bool:
        return bool(DEMO_RE.search(self.name) or DEMO_RE.search(self.kind))


def _texts(value: object) -> list[str]:
    """The texts of a list, also of the keys of a mapping."""
    found = list(value) if isinstance(value, (list, dict)) else []
    return [text for text in found if isinstance(text, str) and text.strip()]


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def parse(text: str) -> dict[str, Any] | None:
    """The object that a JSON text describes, or nothing."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def entry_of(raw: object, file: str) -> Entry | None:
    """An item as the format describes it, or nothing when it has no usable name."""
    if not isinstance(raw, dict) or not NAME_RE.fullmatch(_text(raw.get("name"))):
        return None
    entry = Entry(raw["name"], _kind(raw.get("type")), file=file)
    entry.title, entry.about = _text(raw.get("title")), _text(raw.get("description"))
    entry.words = " ".join(_texts(raw.get("categories")))
    entry.docs = _text(raw.get("docs"))
    entry.depends = list(
        dict.fromkeys(map(str.strip, _texts(raw.get("registryDependencies"))))
    )
    for key in ("dependencies", "devDependencies"):
        for package in _texts(raw.get(key)):
            plain = PACKAGE_RE.fullmatch(package.strip())
            if plain and not re.search(
                r"\.(?:tgz|tar(?:\.gz)?)$", package.strip(), re.I
            ):
                entry.packages.setdefault(plain[1], plain[2] or "")
            else:
                entry.odd.append(package)
    entry.variables = _texts(raw.get("envVars"))
    entry.styles = {  # a rule such as @import or @plugin has nothing inside
        key: raw[key]
        for key in ("css", "cssVars", "tailwind")
        if isinstance(raw.get(key), dict)
        and (any(raw[key].values()) or (key == "css" and raw[key]))
    }
    files = raw.get("files")
    for file_ in files if isinstance(files, list) else []:
        about = file_ if isinstance(file_, dict) else {"path": file_}  # an old form
        if path := _text(about.get("path")):
            content = about.get("content")
            entry.parts.append(
                Part(
                    path,
                    _kind(about.get("type")) or entry.kind,
                    _text(about.get("target")).strip(),
                    content if isinstance(content, str) else None,
                )
            )
    return entry


def _kind(value: object) -> str:
    return _text(value).strip().removeprefix("registry:")


def inside(folder: str, path: str) -> str:
    """Where a path leads from a folder of the source, or "" when out of the source."""
    if path.startswith("/") or "\\" in path or "\0" in path:
        return ""
    found = posixpath.normpath(posixpath.join(folder, path))
    return "" if found == "." or found.split("/")[0] == ".." else found


def _folders(file: str) -> list[str]:
    """The folder of a file and those above it, "." for the top."""
    folder, found = posixpath.dirname(file), []
    while folder:
        found.append(folder)
        folder = posixpath.dirname(folder)
    return [*found, "."]


@dataclass
class Catalog:
    """What one registry.json offers, together with those that it includes."""

    file: str
    files: list[str] = field(default_factory=list)
    items: dict[str, Entry] = field(default_factory=dict)
    prebuilt: dict[str, str] = field(
        default_factory=dict
    )  # name: file with the content
    twice: set[str] = field(default_factory=set)
    unnamed: int = 0
    notes: list[str] = field(default_factory=list)
    repository: str = ""  # owner/name of the source, on a host for repositories
    spaces: set[str] = field(
        default_factory=set
    )  # names that this catalog has elsewhere
    addresses: dict[str, str] = field(default_factory=dict)  # of its files: item

    @property
    def names(self) -> list[str]:
        return [
            *self.items,
            *(name for name in self.prebuilt if name not in self.items),
        ]

    @property
    def entries(self) -> list[Entry]:
        """All items; of a prebuilt one that is in no list, only the name is known."""
        more = [Entry(name) for name in self.names if name not in self.items]
        return [*self.items.values(), *more]

    @property
    def usable(self) -> int:
        """How many items have all of their files."""
        return sum(self._is_whole(entry) for entry in self.items.values())

    def _is_whole(self, entry: Entry) -> bool:
        return bool(entry.parts) and (not entry.lost or entry.name in self.prebuilt)

    def meaning(self, text: str) -> tuple[str, str]:
        """What a name in registryDependencies means: an item of this catalog ("own"),
        one of shadcn, a name alone ("bare", which only the imports can tell) or
        something of another place."""
        plain = text.partition("#")[0].strip()
        name = posixpath.basename(plain).removesuffix(".json")
        if own := self.addresses.get(plain):
            return "own", own
        if not NAME_RE.fullmatch(name):
            return "other", text
        space = _space_of(plain)
        known = name in self.items or name in self.prebuilt
        if space in self.spaces and known:
            return "own", name
        if space in SHADCN:
            return "shadcn", name
        if space:
            return "other", text
        if "/" not in plain:
            return "bare", name
        mine = posixpath.dirname(plain).casefold() == self.repository != ""
        return ("own", name) if mine and known else ("other", text)

    def _learn_spaces(self, names: Collection[str]) -> None:
        """Find out which namespaces and hosts mean this catalog: those of which it has
        every item that it names. A source calls itself by names that it says nowhere."""
        used: dict[str, set[str]] = {}
        for entry in self.items.values():
            for text in entry.depends:
                plain = text.partition("#")[0].strip()
                if file := _own_file(plain, self.repository, names):
                    name = posixpath.basename(file).removesuffix(".json")
                    if NAME_RE.fullmatch(name):
                        self.addresses[plain] = name
                        if name not in self.items:
                            self.prebuilt.setdefault(name, file)
                elif space := _space_of(plain):
                    name = posixpath.basename(plain).removesuffix(".json")
                    used.setdefault(space, set()).add(name)
        have = {*self.items, *self.prebuilt}
        self.spaces = {
            space
            for space, wanted in used.items()
            if wanted <= have and space not in SHARED_HOSTS | SHADCN
        }


def _space_of(text: str) -> str:
    """The @namespace or the host of a dependency, or "" for another form."""
    if text.startswith("@"):
        return text.partition("/")[0]
    if re.match(r"https?://", text, re.I):
        try:
            return (urlsplit(text).hostname or "").lower() or "?"
        except ValueError:
            return "?"
    return ""


def _own_file(text: str, repository: str, names: Collection[str]) -> str:
    """The file of this repository that a web address names, at any branch."""
    if not repository or not re.match(r"https?://.{1,500}$", text, re.I):
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    path = [part for part in unquote(parts.path).split("/") if part]
    if (parts.hostname or "").lower() not in SHARED_HOSTS:
        return ""
    if path[:1] == ["gh"]:  # jsdelivr
        path = path[1:]
    owner = "/".join(path[:2]).partition("@")[0].casefold()
    if owner != repository:
        return ""
    for start in range(2, len(path)):  # the name of a branch can have slashes
        name = "/".join(path[start:])
        if name.endswith(".json") and name in names:
            return name
    return ""


def repository_of(location: str) -> str:
    """owner/name of a repository address, in lowercase, or ""."""
    if "://" not in location and "@" not in location:  # a folder
        return ""
    found = re.search(r"[/:]([\w.-]+/[\w.-]+?)(?:\.git)?/?$", location.strip())
    return found[1].casefold() if found else ""


def catalogs(
    texts: Mapping[str, str], names: Collection[str], repository: str = ""
) -> tuple[list[Catalog], list[str]]:
    """The catalogs of a source, the one that is meant first, and what is wrong.

    A source often has several: the one that people write, and copies that a build made.
    The first is one whose files exist, then the one nearest to the top. `texts` has each
    registry.json that was read, `names` every file of the source.
    """
    names = names if isinstance(names, (set, frozenset, dict)) else set(names)
    raw: dict[str, dict[str, Any]] = {}
    notes = []
    for file, text in texts.items():
        if posixpath.basename(file) != FILE:
            continue
        data = parse(text)
        if data is None:
            notes.append(f"{file} cannot be read: it is no JSON object")
        elif isinstance(data.get("items"), list) or isinstance(
            data.get("include"), list
        ):
            raw[file] = data
    included = {
        found
        for file, data in raw.items()
        for path in _texts(data.get("include"))
        if (found := inside(posixpath.dirname(file), path)) != file
    }
    found, seen = [], set()
    # One that others include comes along with them; two can also include each other.
    for file in sorted(raw, key=lambda f: (f in included, f.count("/"), f)):
        if file not in seen:
            catalog = _catalog(file, raw, names, repository)
            seen |= set(catalog.files)
            found += [catalog] if catalog.names else []
    found.sort(key=lambda c: (not c.usable, c.file.count("/"), -c.usable, c.file))
    return found, notes


def _catalog(
    file: str, raw: dict[str, dict[str, Any]], names: Collection[str], repository: str
) -> Catalog:
    catalog = Catalog(file, repository=repository)
    waiting = [file]
    while waiting:
        here = waiting.pop(0)
        if here in catalog.files:
            continue
        if len(catalog.files) == MAX_INCLUDES:
            catalog.notes.append(
                f"only the first {MAX_INCLUDES} files that it includes count"
            )
            break
        catalog.files.append(here)
        for path in _texts(raw[here].get("include")):
            place = inside(posixpath.dirname(here), path)
            if posixpath.basename(place) == FILE and place in raw:
                waiting.append(place)
            else:
                catalog.notes.append(f"it includes {path!r:.200}, which is not there")
        _add_items(catalog, here, raw[here].get("items"), names)
    catalog._learn_spaces(names)
    return catalog


def _add_items(
    catalog: Catalog, file: str, items: object, names: Collection[str]
) -> None:
    entries = []
    for item in items if isinstance(items, list) else []:
        if entry := entry_of(item, file):
            entries.append(entry)
        else:
            catalog.unnamed += 1
    # The paths start in the folder of the file, or in one above it where it was built.
    folders = _folders(file)
    paths = [part.path for entry in entries for part in entry.parts]
    some = paths[:: len(paths) * len(folders) // MAX_TRIES + 1]  # of very many
    counts = Counter(
        folder for folder in folders for path in some if inside(folder, path) in names
    )
    base = max(folders, key=lambda folder: (counts[folder], -folders.index(folder)))
    for entry in entries:
        parts = []
        for part in entry.parts:
            place = inside(base, part.path)
            if part.content is None and place not in names:
                entry.lost.append(part.path)
            parts.append(Part(place or part.path, part.kind, part.target, part.content))
        entry.parts = parts
        beside = posixpath.join(posixpath.dirname(file), f"{entry.name}.json")
        if entry.lost and beside in names:
            catalog.prebuilt.setdefault(entry.name, beside)
        if entry.name in catalog.items:
            catalog.twice.add(entry.name)
        elif len(catalog.items) < MAX_ITEMS:
            catalog.items[entry.name] = entry
        elif not any("the first" in note and "items" in note for note in catalog.notes):
            catalog.notes.append(f"only the first {MAX_ITEMS} items count")


def prebuilt(text: str, file: str, name: str) -> Entry | None:
    """The item of a file that has its content inside, if it is the one with this name."""
    entry = entry_of(parse(text), file)
    if entry is None or entry.name != name:
        return None
    entry.lost = [part.path for part in entry.parts if part.content is None]
    return entry


# --- Find something by what it is called ----------------------------------------------


def _split(text: str) -> list[str]:
    """The words of a name or sentence, in lowercase, without the s of a plural."""
    apart = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    words = re.findall(r"[^\W\d_]+|\d+", apart.lower())
    return [
        w[:-1] if len(w) > 3 and w[-1] == "s" and w[-2] != "s" else w for w in words
    ]


def _fits(word: str, words: Collection[str]) -> float:
    """How well a word fits one of these: form in form 1, in autoform a half."""
    if word in words:
        return 1
    long = [other for other in words if len(other) >= 4 and len(word) >= 4]
    if any(other.startswith(word) or word.startswith(other) for other in long):
        return 1
    return 0.5 * any(other.endswith(word) for other in long)


def matches(entries: Iterable[Entry], words: str, limit: int | None = 8) -> list[Entry]:
    """The items that fit these words best; demos and examples after all others."""
    wanted = [w for w in dict.fromkeys(_split(words)) if w not in STOP]
    ranked = []
    for entry in entries:
        name, title = _split(entry.name), _split(entry.title)
        more = _split(f"{entry.about} {entry.words}")
        named = sum(_fits(word, name) for word in wanted)
        titled = sum(_fits(word, title) for word in wanted)
        said = sum(_fits(word, more) for word in wanted)
        if named or titled or said >= 2:
            score = 3 * named + 2 * titled + said
            ranked.append((entry.is_demo, -score, len(entry.name), entry.name, entry))
    return [entry for *_, entry in sorted(ranked, key=lambda row: row[:4])[:limit]]


def matching_files(
    names: Iterable[str], words: str, limit: int | None = 8
) -> list[str]:
    """The files whose names fit these words best, where there is no catalog."""
    wanted = [w for w in dict.fromkeys(_split(words)) if w not in STOP]
    ranked = []
    for name in names:
        folder, base = posixpath.split(name)
        stem = posixpath.splitext(base)[0]
        if stem in ("index", "__init__"):  # called by its folder
            stem = posixpath.basename(folder)
        there, above = _split(stem), _split(folder)
        named = sum(_fits(word, there) for word in wanted)
        score = 3 * named + sum(_fits(word, above) for word in wanted)
        if named or (wanted and score >= len(wanted)):
            demo = bool(DEMO_RE.search(name))
            ranked.append((demo, -score, name.count("/"), len(name), name))
    return [name for *_, name in sorted(ranked)[:limit]]
