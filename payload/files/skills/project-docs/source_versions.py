#!/usr/bin/env python3
"""Read an installed item as its source has it now, and as it had it when it was taken.

The record says where an item came from. It comes with the repository, so somebody can
have changed it: its address, its commit and its paths are checked like those of a source
that is added, and Git gets no login of the user for a source that they never agreed to.
What an update does with the two versions is decided in source_updates.py.
"""

from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TypeVar

import components
import docs_search
import docs_sources
import project_sources as sources
import registry
import source_items
from source_items import File, Problem, quoted

AGENT = f"{source_items.AGENT}/"
COMMIT_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
MAX_SKILLS = 300  # whose SKILL.md is read to find the folder of an older record
NO_COMMIT = "the source does not give the recorded commit"


T = TypeVar("T")


def given(value: T | None) -> T:
    """A part that every plan has at this point."""
    if value is None:
        raise Problem("a part of the plan is missing, a fault of this script")
    return value


class NotChecked(Problem):
    """Nobody can say whether an item changed, and why."""


class Gone(Problem):
    """The source has the item no longer."""


@dataclass
class Copy:
    """A file of an item in one version of its source."""

    path: str  # in the source
    file: File
    main: bool = False
    changes: list[tuple[int, str, str]] = field(default_factory=list)  # to its imports


@dataclass
class Version:
    """An item at one commit, with the places that its files have in this project."""

    commit: str
    when: str = ""
    root: Path = Path()
    files: dict[str, Copy] = field(default_factory=dict)  # by their targets
    licenses: dict[str, bytes] = field(default_factory=dict)  # by their targets
    title: str = ""  # of its licenses
    terms: set[str] = field(default_factory=set)  # what they say, as marks
    brought: list[components.Brought] = field(default_factory=list)  # beside its code
    about: dict[str, Any] = field(default_factory=dict)  # for the record
    entries: list[registry.Entry] = field(default_factory=list)
    needs: components.Needs = field(default_factory=components.Needs)
    left_out: list[tuple[str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    skill: sources.Skill | None = None
    selection: source_items.Selection | None = None
    component: components.Component | None = None
    layout: components.Layout | None = None
    catalog: registry.Catalog | None = None
    versions: dict[str, str] = field(
        default_factory=dict
    )  # that the source itself uses

    def draft(self) -> components.Draft:
        """What a first copy of this version would say beside its files."""
        made, layout = given(self.component), given(self.layout)
        packages, parts = {**self.needs.packages}, {**self.needs.parts}
        needs = replace(self.needs, packages=packages, parts=parts)
        result = components.Draft([made], layout, needs)
        if self.catalog:
            components._add_declared(result, self.catalog, self.root)
        for name, version in packages.items():
            packages[name] = version or self.versions.get(name, "")
        return result


def declared(entries: Iterable[registry.Entry]) -> list[Any]:
    """What the catalog says about an item beside its files."""
    return sorted(
        [
            e.name,
            e.packages,
            e.odd,
            components.mark_of(e.styles),
            sorted(e.variables),
            sorted(e.depends),
        ]
        for e in entries
    )


# --- The source -----------------------------------------------------------------------


class Committed(components.Repository):
    """A folder on this computer as a commit of its own repository has it. Nothing is
    fetched into the repository of the user."""

    def __init__(self, top: Path, inner: str, commit: str) -> None:
        super().__init__(top, "", commit)
        before = "" if inner == "." else f"{inner}/"
        self.blobs = {
            name[len(before) :]: blob
            for name, blob in self.blobs.items()
            if name.startswith(before)
        }
        self.runs = {n[len(before) :] for n in self.runs if n.startswith(before)}
        self.odd = {}
        self.names = self.blobs.keys()

    def _get(self, blobs: list[str], limit: int) -> dict[str, int]:
        return source_items.sizes_of(self.store, blobs)


@dataclass
class Side:
    """A source at one commit."""

    source: components.Source
    catalogs: list[registry.Catalog]


class Origin:
    """The source of an item, at the version that was asked for."""

    place: sources.Place
    ref = ""

    def __init__(self) -> None:
        self._sides: dict[str, Any] = {}

    def side(self, commit: str | None) -> Side | None:
        """The source with its catalogs, now or at a commit. Several items of one source
        read it only once."""
        name = commit or ""
        if name not in self._sides:
            source = self.now() if commit is None else self.at(commit)
            self._sides[name] = None
            if source is not None:
                found = components.catalogs_of(
                    source, sources._repository_of(self.place)
                )
                self._sides[name] = Side(source, found[0])
        side: Side | None = self._sides[name]
        return side

    def target(self) -> str:
        """The commit that counts now, or "" for a folder, which is as it is."""
        raise NotImplementedError

    def now(self) -> components.Source:
        raise NotImplementedError

    def at(self, commit: str) -> components.Source | None:
        """The source at the recorded commit, or nothing when nobody can read that."""
        raise NotImplementedError

    def fixed(self) -> str:
        """What the words name when it is no branch: tag or commit."""
        return ""

    def is_older(self, new: str, old: str) -> bool:
        return False

    def when(self, commit: str) -> str:
        return ""


class Local(Origin):
    """A folder on this computer. It is only read."""

    def __init__(self, location: str, ref: str, start: Path, project: Path) -> None:
        super().__init__()
        folder = Path(os.path.normpath(project / location))
        if not folder.exists():
            raise NotChecked(f"the folder {quoted(location)} is not on this computer")
        base = sources.config_of(start)[1]
        self.place = sources.find_place(str(folder), ref or None, start, base)
        self.ref, self.folder = ref, folder
        sources._check_checked_out(self.place)
        self.top = docs_sources._git_root(folder if folder.is_dir() else folder.parent)

    def target(self) -> str:
        return ""

    def now(self) -> components.Source:
        if self.folder.is_file():
            return components.Folder(self.folder.parent, self.folder.name)
        return components.Folder(self.folder)

    def at(self, commit: str) -> components.Source | None:
        if not COMMIT_RE.fullmatch(commit) or not (self.top / ".git").exists():
            return None
        base = self.folder if self.folder.is_dir() else self.folder.parent
        inner = base.resolve().relative_to(self.top.resolve()).as_posix()
        with suppress(Problem):
            return Committed(self.top, inner, commit)
        return None

    def when(self, commit: str) -> str:
        return _date(self.top, commit) if COMMIT_RE.fullmatch(commit) else ""


class Remote(Origin):
    """A repository that Git asks for. Its objects stay in a private folder, so that the
    next question needs only what is new."""

    def __init__(self, location: str, ref: str, start: Path, project: Path) -> None:
        super().__init__()
        entry = {"type": "git", "location": location, **({"ref": ref} if ref else {})}
        entry = sources._valid(entry)
        if problem := docs_sources._address_problem(entry):
            raise NotChecked(f"{quoted(location)}: {problem}")
        self.place = sources.Place(entry, base=sources.config_of(start)[1])
        self.location, self.ref, self.kind = location, ref, ""
        key = ("source of updates", location, str(project))
        self.store = Path(docs_sources.copy_folder(Path.home(), *key))
        if self.store.is_symlink():
            raise Problem(f"{self.store} is a link; delete it")
        docs_search.prepare(self.store, f"updates of:{location}", project)
        self.address = docs_sources.git_address(location)
        self._git("config", "remote.source.url", self.address)
        self._target = self._resolve()

    def _git(self, *args: str, **more: str) -> str:
        return source_items.git(
            *(self.store, *docs_sources.NO_REDIRECT, *args),
            GIT_SSH_COMMAND=docs_sources._ssh_command(),
            **more,
        )

    def _resolve(self) -> str:
        """Ask the server what the version names now."""
        ref = self.ref
        if COMMIT_RE.fullmatch(ref):  # also when a branch has this name
            self.kind = "commit"
            return ref
        names = [f"refs/tags/{ref}", f"refs/tags/{ref}^{{}}", f"refs/heads/{ref}"]
        asked = [*names, ref, f"{ref}^{{}}"] if ref else ["HEAD"]
        listing = (*docs_sources.NO_REDIRECT, "ls-remote", "--", self.address, *asked)
        done = docs_sources._run_git(
            *listing, GIT_SSH_COMMAND=docs_sources._ssh_command()
        )
        if done.returncode:
            said = docs_sources._git_message(done.stderr)
            raise NotChecked(f"it cannot be reached; the server or Git says {said}")
        rows = (line.partition("\t") for line in done.stdout.splitlines())
        refs = {name: commit for commit, _, name in rows if COMMIT_RE.fullmatch(commit)}
        if not ref:
            if "HEAD" not in refs:
                raise NotChecked("the repository has no default branch")
            return refs["HEAD"]
        for kind, name in (("tag", f"refs/tags/{ref}"), ("", f"refs/heads/{ref}")):
            if commit := refs.get(f"{name}^{{}}") or refs.get(name):
                self.kind = kind
                return commit
        if commit := refs.get(f"{ref}^{{}}") or refs.get(ref):  # its full name
            self.kind = "tag" if ref.startswith("refs/tags/") else ""
            return commit
        raise NotChecked(
            f"the source has no branch or tag {quoted(ref, 80)} any more. Ask the user "
            "which version to follow, then plan with --ref and its name"
        )

    def target(self) -> str:
        return self._target

    def fixed(self) -> str:
        return self.kind

    def _has(self, commit: str) -> bool:
        with suppress(Problem):
            where = ("rev-parse", "-q", "--verify", "--end-of-options")
            tree = f"{commit}^{{tree}}"
            return bool(self._git(*where, tree, **source_items.OFFLINE).strip())
        return False

    def _bring(self, commit: str) -> bool:
        if self._has(commit):
            return True
        fetch = (*source_items.FETCH, "--filter=blob:none")
        try:
            self._git(*fetch, "--depth", "1", "source", commit)
        except Problem as exc:
            # An old server gives only the ends of its branches: take their history.
            if "unadvertised" in str(exc):
                with suppress(Problem):
                    self._git(*fetch, "source", self.ref or "HEAD")
        return self._has(commit)

    def now(self) -> components.Source:
        if not self._bring(self._target):
            raise NotChecked(f"Git did not get commit {self._target[:12]}")
        return components.Repository(self.store, self.location, self._target)

    def at(self, commit: str) -> components.Source | None:
        if not COMMIT_RE.fullmatch(commit) or not self._bring(commit):
            return None
        return components.Repository(self.store, self.location, commit)

    def is_older(self, new: str, old: str) -> bool:
        """Whether the source went back. Only the commits since both dates are asked for."""
        if new == old or not COMMIT_RE.fullmatch(old):
            return False
        with suppress(Problem, ValueError):
            dates = [
                int(self._git("log", "-1", "--format=%ct", commit, **NO_FETCH))
                for commit in (new, old)
            ]
            since = f"--shallow-since={min(dates) - 1}"
            fetch = (*source_items.FETCH, "--filter=tree:0")
            self._git(*fetch, since, "source", old)
            self._git("merge-base", "--is-ancestor", new, old, **NO_FETCH)
            return True
        return False

    def when(self, commit: str) -> str:
        return _date(self.store, commit)


NO_FETCH = source_items.OFFLINE


def _date(store: Path, commit: str) -> str:
    with suppress(Problem):
        return source_items.git(
            store, "log", "-1", "--format=%cs", commit, **NO_FETCH
        ).strip()[:10]
    return ""


def origin_of(
    about: dict[str, Any], start: Path, project: Path, ref: str, login: bool
) -> Origin:
    """Where an item comes from, as the record says it."""
    location, commit = about["location"].strip(), about["commit"]
    if not COMMIT_RE.fullmatch(commit) and not DIGEST_RE.fullmatch(commit):
        raise NotChecked("the record names no commit for it")
    with sources._as_problem():
        if location.startswith(".."):  # from the main checkout, as `add` writes it
            if not login:
                raise NotChecked(
                    "it is a folder of this computer, and nobody agreed to it here"
                )
            return Local(location, ref, start, project)
        if not login and sources.is_nearby(
            sources.Place({"type": "git", "location": location})
        ):
            raise NotChecked(
                "it lies on this computer or in the network near it, and nobody agreed "
                "to it here"
            )
        return Remote(location, ref, start, project)


# --- A skill --------------------------------------------------------------------------


def folder_of_skill(source: components.Source, name: str, files: dict[str, str]) -> str:
    """The folder that this skill came from, by the recorded hashes of its files. "" when
    no folder or more than one fits."""
    found = [n for n in source.names if posixpath.basename(n) == "SKILL.md"]
    found.sort(key=lambda n: (posixpath.basename(posixpath.dirname(n)) != name, n))
    data = source.data(found[:MAX_SKILLS])
    fits = []
    for path, text in data.items():
        folder = posixpath.dirname(path) or "."
        if source_items.hash_of(text) == files.get("SKILL.md"):
            inner = _below(source, folder)
            here = {r: source_items.hash_of(d) for r, d in source.data(inner).items()}
            rest = {n[len(folder) + 1 :] if folder != "." else n for n in here}
            if files.keys() <= rest:
                fits.append(folder)
    near = [f for f in fits if posixpath.basename(f) == name]
    fits = near or fits
    return fits[0] if len(fits) == 1 else ""


def place_of_skill(source: components.Source, name: str, folder: str) -> str:
    """The folder of a skill in this version: the one that it had, or the only one that
    has a skill of this name now."""
    if (f"{folder}/SKILL.md" if folder != "." else "SKILL.md") in source.names:
        return folder
    found = [n for n in source.names if posixpath.basename(n) == "SKILL.md"]
    found.sort(key=lambda n: (posixpath.basename(posixpath.dirname(n)) != name, n))
    fits = [
        posixpath.dirname(path) or "."
        for path, text in source.data(found[:MAX_SKILLS]).items()
        if sources.about_skill(text.decode("utf-8", "replace"))[0] == name
    ]
    return fits[0] if len(fits) == 1 else folder


def _below(source: components.Source, folder: str) -> list[str]:
    before = "" if folder == "." else f"{folder}/"
    return [n for n in source.names if n.startswith(before)]


def old_skill(source: components.Source, name: str, folder: str) -> dict[str, Copy]:
    """What the source had in the folder of a skill, by the targets."""
    before = "" if folder == "." else f"{folder}/"
    names = {n: n[len(before) :] for n in _below(source, folder)}
    names = {
        n: rest for n, rest in names.items() if not source_items._is_left_out(rest)
    }
    if len(names) > source_items.MAX_FILES:
        return {}
    target = f"{source_items.SKILL_FOLDER}/{name}"
    return {
        f"{target}/{names[n]}": Copy(
            n, File(data, source.can_run(n)), names[n] == "SKILL.md"
        )
        for n, data in source.data(names).items()
    }


def new_skill(
    origin: Origin, source: components.Source, key: str, location: str, folder: str
) -> Version:
    """The skill as a first installation would take it now, with all its checks."""
    name = source_items.skill_of(key)
    inside = "" if folder == "." else f"{folder}/"
    if f"{inside}SKILL.md" not in source.names:
        raise Gone(f"the source has no skill in {quoted(folder)} any more")
    if isinstance(source, components.Repository):
        selection = source_items.from_repository(
            *(source.store, source.location, source.commit, folder),
            list(source.names),
        )
    else:
        selection = source_items.from_folder(source.base, folder)
    text = selection.files["SKILL.md"].data.decode("utf-8", "replace")
    found = sources.about_skill(text)[0]
    if found and found != name:
        raise Gone(
            f"the skill in {quoted(folder)} has the name {quoted(found, 64)} now"
        )
    item, skill = sources._item_of(
        source_items.source_of(key),
        location,
        {"name": name, "folder": folder},
        selection,
    )
    target = f"{source_items.SKILL_FOLDER}/{name}/"
    files = {
        path: Copy(f"{inside}{path[len(target) :]}", file, path == f"{target}SKILL.md")
        for path, file in item.files.items()
        if path.startswith(target)
    }
    licenses = {p: f.data for p, f in item.files.items() if p not in files}
    return Version(
        selection.commit,
        origin.when(selection.commit),
        files=files,
        licenses=licenses,
        about=item.about,
        notes=selection.notes,
        skill=skill,
        selection=selection,
    )


# --- Licenses -------------------------------------------------------------------------


def add_terms(version: Version, source: components.Source, key: str) -> None:
    """Add the licenses that hold for an item in this version, as its source has them."""
    texts: dict[str, bytes] = {}
    main = next((c for c in version.files.values() if c.main), None)
    is_skill = bool(source_items.skill_of(key)) and main is not None
    folder = posixpath.dirname(given(main).path) or "." if is_skill else ""
    places = [folder] if is_skill else []
    if not is_skill and version.component:
        came = components.came_from(version.component).values()
        places = sorted({posixpath.dirname(path) or "." for path in came})
    for place in places:
        texts |= source.licenses(place)
    titles = []
    for path, data in sorted(texts.items()):
        text = data.decode("utf-8", "replace")
        title = source_items.license_title(text) or f"see {posixpath.basename(path)}"
        titles.append(title)
        version.terms.add(source_items.terms_of(data))
        if not is_skill or not sources._is_inside(path, folder):
            place = source_items.license_path(source_items.source_of(key), data)
            version.licenses.setdefault(place, data)
    said = given(main).file.data.decode("utf-8", "replace") if is_skill else ""
    named = sources._named_license(said) if is_skill else ""
    titles = list(dict.fromkeys(titles)) or [named or "none"]
    version.title = ", ".join(titles)
    if version.component:
        version.brought = components.brings(
            version.component, titles, texts.values(), source, version.needs
        )
    else:  # a skill, also one without its main file at this commit
        files = {path: copy.file for path, copy in version.files.items()}
        files |= {path: File(data) for path, data in version.licenses.items()}
        version.brought = components.skill_brings(version.title, files)


# --- A component ----------------------------------------------------------------------


@dataclass
class Words:
    """What led to the files of a component, as the record has it or as it looks."""

    item: str = ""
    catalog: str = ""
    at: str = ""  # the folder with the settings for its code
    into: str | None = None
    copy: list[str] = field(default_factory=list)  # FROM=TO, from the root
    known: bool = False  # they were written down, and are not worked out
    beside: bool = True  # the item can lie beside the list, in a file of its own

    def data(self) -> dict[str, Any]:
        found = {"item": self.item, "catalog": self.catalog, "at": self.at}
        found = {name: value for name, value in found.items() if value}
        found |= {"into": self.into} if self.into is not None else {}
        return {**found, **({"copy": self.copy} if self.copy else {})}


def words_of(about: dict[str, Any]) -> Words | None:
    asked = about.get("asked")
    if not isinstance(asked, dict) or not (asked.get("item") or asked.get("copy")):
        return None
    names = {"item", "catalog", "at", "into", "copy"} & asked.keys()
    words = Words(**{name: asked[name] for name in names}, known=True)
    for place in (words.at, words.into or ""):  # the record can say anything
        if place and registry.inside("", place) != place:
            raise Problem(f"the record names {quoted(place)}, which is no folder here")
    if not isinstance(words.copy, list) or not isinstance(words.item, str):
        raise Problem("the record does not say what was copied")
    return words


def _settings_folder(root: Path, targets: Iterable[str]) -> str:
    """The folder whose settings count for these files: as `add` finds it."""
    for target in targets:
        up = posixpath.dirname(target)
        while True:
            folder = root / up
            names = ("components.json", *components.HOME_FILES)
            if any((folder / name).is_file() for name in names):
                return up
            if not up:
                break
            up = posixpath.dirname(up)
    return ""


def guess_words(
    side: Side,
    key: str,
    came: dict[str, str],
    root: Path,
) -> Words:
    """The words for an item of an older version, which did not write them down."""
    at = _settings_folder(root, came)
    name = source_items.component_of(key)
    short = re.sub(r"-\d+$", "", name)
    for catalog in side.catalogs:
        for item in dict.fromkeys((name, short)):
            words = Words(item, catalog.file, at)
            with suppress(Problem):
                made, _ = _pieces(side, words, root)
                paths = {piece.source for piece in made.pieces.values()}
                paths |= {entry.file for entry in made.entries}
                paths |= {path for path, _ in made.left_out}
                if {*came.values()} <= paths:
                    return words
    return Words(at=at, copy=[f"{path}={target}" for target, path in came.items()])


def _layout(words: Words, root: Path) -> components.Layout:
    return components.layout_of(root / words.at, root, words.into, own=not words.item)


def _pieces(
    side: Side,
    words: Words,
    root: Path,
) -> tuple[components.Component, registry.Catalog | None]:
    """The files of a component at this version, in the places of a first copy, and the
    catalog that names it."""
    source, found = side.source, side.catalogs
    layout, made, from_ = _layout(words, root), None, None
    if words.item:
        near = [c for c in found if c.file == words.catalog]
        other = [c for c in found if c not in near]
        for catalog in [*near, *other]:
            if words.item in catalog.names or words.item in catalog.prebuilt:
                made = components._from_catalog(
                    catalog, source, words.item, layout, root
                )
                from_ = catalog
                break
        for catalog in near if made is None and words.beside else ():
            with suppress(Problem):
                made = components._from_catalog(
                    catalog, source, words.item, layout, root
                )
                from_ = catalog
        if made is None:
            raise Gone(f"the source has no item {quoted(words.item, 64)} any more")
    copies = []
    for text in words.copy:
        start = text.rpartition("=")[0].strip("/")
        if start in source.names or any(_below(source, start)):
            copies.append(text)
    if copies:
        more = components._from_files(source, copies, "", layout, root)
        for piece in more.pieces.values():
            piece.main = False
        if made:
            for target, piece in more.pieces.items():
                made.pieces.setdefault(target, piece)
            made.left_out += more.left_out
        made = made or more
    if made is None:
        raise Gone("the source has none of its files any more")
    return made, from_


def places_of(
    old: components.Component | None, came: dict[str, str], hashes: dict[str, str]
) -> dict[str, str]:
    """Where each file of the old version lies here, by its path in the source."""
    free, found = dict(came), {}
    pieces = list(old.pieces.items()) if old else []
    for fits in (
        lambda goal, piece, place: free[place] == piece.source and place == goal,
        lambda goal, piece, place: (
            free[place] == piece.source and hashes[place] == piece.file.sha256
        ),
        lambda goal, piece, place: free[place] == piece.source,
        lambda goal, piece, place: place == goal,
        lambda goal, piece, place: hashes[place] == piece.file.sha256,
    ):
        for goal, piece in pieces:
            if piece.source not in found and (
                place := next((p for p in free if fits(goal, piece, p)), "")
            ):
                found[piece.source] = place
                del free[place]
    for place, path in free.items():  # the old version is not known
        if list(free.values()).count(path) == 1:
            found.setdefault(path, place)
    return found


def _place_anew(
    made: components.Component,
    places: dict[str, str],
    words: Words,
) -> dict[str, components.Piece]:
    """Give each file of the new version its place: the recorded one when it is the same
    file, else one as in a first copy."""
    new = {piece.source: (goal, piece) for goal, piece in made.pieces.items()}
    found = {source: places[source] for source in new if source in places}
    left = {source: place for source, place in places.items() if source not in new}
    names = [posixpath.basename(s) for s in new if s not in found]
    olds = [posixpath.basename(s) for s in left]
    for source in new:
        name = posixpath.basename(source)
        if source in found or names.count(name) != 1 or olds.count(name) != 1:
            continue
        found[source] = next(
            p for s, p in left.items() if posixpath.basename(s) == name
        )
    as_copied = words.known or any(
        new[source][0] == place for source, place in found.items()
    )
    result = {}
    for source, (goal, piece) in new.items():
        place = found.get(source, "")
        if not place:  # a new file: beside its neighbours of the source, if they agree
            folder = posixpath.dirname(source)
            beside = {
                posixpath.dirname(p)
                for s, p in places.items()
                if posixpath.dirname(s) == folder
                and posixpath.basename(s) == posixpath.basename(p)
            }
            if as_copied:
                place = goal
            elif len(beside) == 1:
                place = components._join(*beside, posixpath.basename(source))
            else:
                raise Problem(
                    f"its new file {quoted(source)} has no clear place here, because an "
                    "older version of this setup did not write down how it was copied"
                )
        if place in result and result[place].file.sha256 != piece.file.sha256:
            raise Problem(f"two of its files want the place {quoted(place)} now")
        piece.target = place
        result.setdefault(place, piece)
    return result


def component_at(
    side: Side,
    words: Words,
    places: dict[str, str] | None,
    came: dict[str, str],
    hashes: dict[str, str],
    root: Path,
) -> tuple[Version, dict[str, str]]:
    """A component at one commit. Without `places` it is the version that was copied, and
    they are worked out from it. `came` and `hashes` are what the record says about it."""
    source = side.source
    made, catalog = _pieces(side, words, root)
    names = [piece.source for piece in made.pieces.values()]
    if twice := [name for name in names if names.count(name) > 1]:
        some = [target for target, p in made.pieces.items() if p.source == twice[0]]
        raise NotChecked(
            f"{quoted(twice[0])} of the source belongs at several places, "
            f"{', '.join(map(quoted, some))}, and an update can follow only one of them. "
            "For its new version take the item out and add it again. Copied with --copy, "
            "once for each place, each copy is an item of its own, which has updates"
        )
    if places is None:
        places = places_of(made, came, hashes)
        pieces = {}
        for goal, piece in made.pieces.items():
            piece.target = places.get(piece.source, goal)
            pieces.setdefault(piece.target, piece)
    else:
        pieces = _place_anew(made, places, words)
    made.pieces = pieces
    layout = _layout(words, root)
    for target in pieces:
        if why := components.refusal(target, layout, root):
            raise Problem(f"{quoted(target)} cannot be the place of a file: {why}")
    targets = {piece.source: target for target, piece in pieces.items()}
    for source_path, target in targets.items():
        if target not in hashes:  # a file of the project can have that place
            targets[source_path] = components.occupant(root, target) or target
    follow = components.Imports(source, root, layout, targets)
    for target, piece in pieces.items():
        data = piece.file.data
        if source_items.is_text(data):
            follow.follow(piece.source, target, data.decode("utf-8"))
    versions, _ = components._versions_there(source, list(targets))
    changes: dict[str, list[tuple[int, str, str]]] = {}
    for target, line, old, new in follow.needs.changes:
        changes.setdefault(target, []).append((line, old, new))
    main = bool(words.item)
    files = {
        target: Copy(p.source, p.file, main and p.main, changes.get(target, []))
        for target, p in pieces.items()
    }
    version = Version(
        source.commit if isinstance(source, components.Repository) else "",
        root=root,
        files=files,
        entries=made.entries,
        needs=follow.needs,
        left_out=made.left_out,
        component=made,
        layout=layout,
        catalog=catalog,
        versions=versions,
    )
    return version, places


def finish_component(
    version: Version,
    origin: Origin,
    source: components.Source,
    key: str,
    location: str,
) -> None:
    """Add what the record says about the new version, and its license texts."""
    made = given(version.component)
    came = components.came_from(made)
    add_terms(version, source, key)
    version.commit, notes = source.commit_of(came.values())
    version.notes += notes
    version.when = origin.when(version.commit)
    version.about = {
        "location": location,
        "commit": version.commit,
        "license": version.title,
        "needs": components._uses_by_itself(made),
        "from": came,
    }
