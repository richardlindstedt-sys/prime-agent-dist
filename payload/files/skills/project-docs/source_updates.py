#!/usr/bin/env python3
"""Say what changed at the source of installed items, and plan to bring that here.

project_sources.py uses this for its command `update`. It compares each item of the record
with its source (source_versions.py), decides for each file what happens to it
(file_fates.py), and turns all of that into one run, which update_runs.py keeps, carries
out and takes back. Nothing in the project changes before `--apply`.
"""

from __future__ import annotations

import argparse
import posixpath
import re
import shlex
from collections.abc import Collection, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import components
import docs_sources
import file_fates
import project_sources as sources
import source_items
import source_versions
import update_runs
from file_fates import GONE, NEW, ODD, OLD, OTHER, SIBLING, Fate
from source_items import Problem, quoted
from source_versions import Copy, Gone, NotChecked, Version, given

say = sources.say
listed = sources.listed
SAME_WORD, GONE_WORD, UNKNOWN_WORD = "same", "gone", "not checked"


@dataclass
class Row:
    """One file of an item: what it was, what it is and what happens to it."""

    path: str
    source: str
    here: str
    fate: Fate
    recorded: str  # the hash, or "" when the file is not in the record
    old: Copy | None
    new: Copy | None
    state: update_runs.State
    data: bytes
    after: tuple[bytes, bool] | None = None  # what is written
    deletes: bool = False
    drops: bool = False  # the user wants it deleted; others can have it too
    merge: Path | None = None  # the folder with the texts for it
    conflicts: int = 0
    by_hand: str = ""  # why Git did not put both changes together
    partner: str = ""  # the item of the same plan that has this file too


@dataclass
class Item:
    """What is known about one installed item."""

    key: str
    about: dict[str, Any]
    word: str = ""
    why: str = ""  # it was not checked, or it stays old
    old: Version | None = None
    new: Version | None = None
    rows: dict[str, Row] = field(default_factory=dict)
    words: dict[str, Any] = field(default_factory=dict)  # for the record
    ref: str = ""
    guessed: bool = False  # the version that was asked for
    agreed: bool = False  # to this source, on this computer
    first: bool = True  # this computer never installed or updated it
    was_at: str = ""  # another address from which this computer installed it
    had: list[list[str]] = field(
        default_factory=list
    )  # what it brought with a yes here
    was_tag: bool = False  # the version that it follows was a tag here
    otherwise: str = ""  # what else the record says than what this computer carried out
    new_ref: bool = False  # the user chose another version just now
    unproven: list[str] = field(default_factory=list)
    lacks: list[str] = field(default_factory=list)  # its files that are not recorded so
    questions: dict[str, str] = field(default_factory=dict)  # by path; "" for a merge
    target: str = ""
    place: sources.Place | None = None

    @property
    def version(self) -> Version:
        """The new one, of an item that was compared."""
        return given(self.new)

    @property
    def writes(self) -> bool:
        return any(row.after or row.deletes for row in self.rows.values())

    @property
    def changed(self) -> bool:
        return self.word.startswith("changed")

    @property
    def name(self) -> str:
        return source_items.words_of(self.key)

    @property
    def is_skill(self) -> bool:
        return bool(source_items.skill_of(self.key))

    def leads_to(self) -> str:
        """The address, the version and the words with which the record leads to it."""
        ref = f" at {quoted(self.ref, 80)}" if self.ref else ""
        parts = [f"{quoted(self.about['location'], 200)}{ref}"]
        words = _led_by(self.about)
        for name in _in_order(words.keys() - {"ref"}):
            value = words[name]
            some = value if isinstance(value, list) else [value or "."]
            shown = sources.listed([quoted(v, 100) for v in some], 20)
            parts.append(f"{_word(name)} {shown}")
        return ", ".join(parts)

    def unseen(self, packages: Collection[str]) -> str:
        """What it brings that no yes on this computer covers. What is new since the
        recorded version is a question of its own; the plan names these `packages` there."""
        found = [b for b in self.version.brought if not components.covers(self.had, b)]
        if self.old:
            there = [one.kept() for one in self.old.brought]
            found = [
                one
                for one in found
                if components.covers(there, one)
                or (one.kind == "package" and one.text not in packages)
            ]
        if any(one.kind == "license" for one in found):
            found = [one for one in found if one.kind != "terms"]
        return ", ".join(dict.fromkeys(one.words() for one in found))

    def versions(self) -> str:
        old = self.about["commit"].removeprefix("sha256:")[:10]
        new = self.new.commit.removeprefix("sha256:")[:10] if self.new else "?"
        when = [f" of {v.when}" if v and v.when else "" for v in (self.old, self.new)]
        return f"{old}{when[0]} -> {new}{when[1]}"


class Check:
    """Compares the items of one project with their sources."""

    def __init__(self, args: argparse.Namespace, start: Path) -> None:
        self.args, self.start = args, start
        self.root = docs_sources._git_root(start)
        self.project = docs_sources.project_of(start)
        self.record = source_items.load(self.root)
        self.known = update_runs.agreed(self.root)
        self.modes = self._has_modes()
        self.answers = _answers(getattr(args, "file", None) or [])
        self.used: set[str] = set()  # the answers that fit a file
        self._files: list[str] | None = None
        self._items: dict[str, Item] = {}
        self.chosen: set[str] = set()  # the items that the user means
        self._origins: dict[tuple[str, str, bool], source_versions.Origin] = {}
        self._lost: dict[tuple[str, str, bool], str] = {}

    def _has_modes(self) -> bool:
        """Whether Git tracks here which files can run."""
        if not (self.root / ".git").exists():
            return False
        with suppress(Problem):
            asked = ("config", "--type=bool", "--default", "true", "core.fileMode")
            return source_items.git(self.root, *asked).strip() == "true"
        return False

    def files(self) -> list[str]:
        if self._files is None:
            found, _ = sources.scan()["list_files"](
                self.root, (self.root / ".git").exists()
            )
            self._files = [path.as_posix() for path in found]
        return self._files

    # --- One item

    def item(self, key: str) -> Item:
        """What changed at the source of this item, and what that means here."""
        if key not in self._items:
            self._items[key] = self._check(key)
        return self._items[key]

    def _check(self, key: str) -> Item:
        item = Item(key, self.record.items[key])
        asked = item.about.get("asked")
        asked = asked if isinstance(asked, dict) else {}
        item.ref = asked.get("ref", "")
        if not asked and "folder" not in item.about:
            item.ref, item.guessed = self._saved_ref(item.about["location"]), True
        if getattr(self.args, "ref", None):
            item.new_ref = self.args.ref != asked.get("ref", "")
            item.ref, item.guessed = self.args.ref, False
        self._agreement(item)
        login = item.agreed or bool(getattr(self.args, "agreed", False))
        try:
            if login:
                self._look(item, login)
            else:
                with docs_sources.without_login():
                    self._look(item, login)
        except NotChecked as exc:
            item.word, item.why = UNKNOWN_WORD, str(exc)
            if not login and "cannot be reached" in item.why:
                item.why += (
                    ". Nobody agreed to this source on this computer yet, so Git asked "
                    "without a login"
                )
        except Gone as exc:
            item.word, item.why = GONE_WORD, str(exc)
        return item

    def _agreement(self, item: Item) -> None:
        """Whether the user agreed to the source of an item on this computer, and what
        the record says of this item that was not carried out here."""
        location = item.about["location"]
        item.agreed = any(a["location"] == location for a in self.known.values())
        if not (mine := self.known.get(item.key)):
            return
        if mine["location"] != location:
            item.was_at = mine["location"]
            return
        item.first, item.had = False, mine["has"]
        now, led = _led_by(item.about), [mine, *mine["also"]]
        item.was_tag = any(
            (about.get("asked") or {}).get("kind") == "tag"
            and _led_by(about).get("ref") == now.get("ref")
            for about in led
        )
        was = _led_by(mine)
        if now not in map(_led_by, led):  # else such as on another branch
            item.otherwise = "; ".join(
                _differs(_word(name), now.get(name), was.get(name))
                for name in _in_order({*now, *was})
                if now.get(name) != was.get(name)
            )

    def _saved_ref(self, location: str) -> str:
        """The version of the only saved entry of this source."""
        with suppress(Problem, docs_sources.CheckError):
            entry = {"type": "git", "location": location}
            place = sources.Place(entry, base=sources.config_of(self.start)[1])
            if location.startswith(".."):
                place.folder = self.project / location
            saved = docs_sources.resolve_sources(self.start)["sources"]
            refs = {s.get("ref", "") for s in saved if sources._is_at(s, place)}
            return refs.pop() if len(refs) == 1 else ""
        return ""

    def _origin(self, item: Item, login: bool) -> source_versions.Origin:
        """The source of an item. Several items of one source ask only once."""
        key = (item.about["location"], item.ref, login)
        if key in self._lost:
            raise NotChecked(self._lost[key])
        if key not in self._origins:
            try:
                self._origins[key] = source_versions.origin_of(
                    item.about, self.start, self.project, item.ref, login
                )
            except Problem as exc:
                self._lost[key] = str(exc)
                raise NotChecked(str(exc)) from exc
        return self._origins[key]

    def _look(self, item: Item, login: bool) -> None:
        origin = self._origin(item, login)
        with sources._as_problem(), sources.patience(sources.FETCH_SECONDS):
            try:
                new = origin.side(None)
            except Problem as exc:
                raise NotChecked(str(exc)) from exc
            new = given(new)
            item.place = origin.place
            item.target, commit = origin.target(), item.about["commit"]
            is_same = bool(item.target) and item.target == commit
            old = new if is_same else origin.side(commit)
            read = self._skill if item.is_skill else self._component
            try:
                read(item, origin, old, new)
            except (Gone, NotChecked):
                raise
            except Problem as exc:  # it does not pass the checks of a first time
                if is_same:
                    raise NotChecked(str(exc)) from exc
                item.word, item.why = "changed", str(exc)
                return
            if item.old is not None:
                item.old.when = origin.when(commit)
            self._compare(item, origin)

    def _hashes(self, item: Item) -> dict[str, str]:
        """The recorded hashes of its files, without the texts of licenses."""
        return {
            path: self.record.files[path]["sha256"]
            for path in self.record.owned(item.key)
            if not path.startswith(f"{source_items.LICENSE_FOLDER}/")
        }

    def _skill(
        self,
        item: Item,
        origin: source_versions.Origin,
        old: source_versions.Side | None,
        new: source_versions.Side,
    ) -> None:
        name, hashes = source_items.skill_of(item.key), self._hashes(item)
        before = f"{source_items.SKILL_FOLDER}/{name}/"
        folder = item.about.get("folder", "")
        if not folder:
            inner = {path[len(before) :]: sha for path, sha in hashes.items()}
            folder = source_versions.folder_of_skill((old or new).source, name, inner)
        if not folder:
            raise NotChecked(
                "no folder of the source has these files at the recorded commit, or more "
                "than one has them"
            )
        if old is not None:
            files = source_versions.old_skill(old.source, name, folder)
            item.old = Version(item.about["commit"], files=files)
            source_versions.add_terms(item.old, old.source, item.key)
        goal = source_versions.place_of_skill(new.source, name, folder)
        item.words = {"folder": goal}
        item.words |= {"asked": asked} if (asked := self._ref(item, origin)) else {}
        item.new = source_versions.new_skill(
            origin, new.source, item.key, item.about["location"], goal
        )
        source_versions.add_terms(item.new, new.source, item.key)
        if goal != folder:
            item.new.notes.append(
                f"the source moved it from {quoted(folder)} to {quoted(goal)}"
            )

    def _component(
        self,
        item: Item,
        origin: source_versions.Origin,
        old: source_versions.Side | None,
        new: source_versions.Side,
    ) -> None:
        hashes = self._hashes(item)
        came = item.about.get("from")
        came = came if isinstance(came, dict) else {}
        came = {p: str(came[p]) for p in hashes if p in came}
        words = source_versions.words_of(item.about)
        if words is None:
            words = source_versions.guess_words(old or new, item.key, came, self.root)
        places = None
        if old is not None:
            with suppress(Problem):
                item.old, places = source_versions.component_at(
                    old, words, None, came, hashes, self.root
                )
                item.old.commit = item.about["commit"]
                source_versions.add_terms(item.old, old.source, item.key)
                if (named := item.old.catalog) and words.item in named.names:
                    words.beside = False  # taken off the list, it is gone
        if places is None:
            places = source_versions.places_of(None, came, hashes)
        item.new, _ = source_versions.component_at(
            new, words, places, came, hashes, self.root
        )
        source_versions.finish_component(
            item.new, origin, new.source, item.key, item.about["location"]
        )
        item.words = {"asked": {**self._ref(item, origin), **words.data()}}

    @staticmethod
    def _ref(item: Item, origin: source_versions.Origin) -> dict[str, str]:
        """The version that an item follows, as the record says it."""
        kind = {"kind": "tag"} if origin.fixed() == "tag" else {}
        return {"ref": item.ref, **kind} if item.ref else {}

    # --- The files

    def _compare(self, item: Item, origin: source_versions.Origin) -> None:
        hashes = self._hashes(item)
        olds = item.old.files if item.old else {}
        if not item.old and item.version.commit == item.about["commit"]:
            olds = item.version.files  # a folder without Git that is as it was
        # Where the source gives the recorded commit, only that one counts.
        known = {} if item.old else self.known.get(item.key, {})
        wrote = known.get("wrote", {})
        for path in sorted({*hashes, *olds, *item.version.files}):
            old, sha = olds.get(path), hashes.get(path, "")
            new = item.version.files.get(path)
            texts = {copy.file.sha256 for copy in (old, new) if copy}
            text = update_runs.text_of(item.about["commit"], sha)
            proven = sha in texts or text in wrote.get(path, [])
            row = self._row(item, path, sha, old, new, proven)
            if sha and not proven:
                item.unproven.append(path)
            item.rows[path] = row
        self._decide_dropped(item)
        self._find_lacks(item)
        says = [source_versions.declared(v.entries) for v in (item.old, item.new) if v]
        changed = len(says) == 2 and says[0] != says[1]
        changed = changed or any(self._is_change(row) for row in item.rows.values())
        commit = item.about["commit"]
        fixed = origin.fixed()
        open_ = [path for path in item.unproven if not self._answer(path)]
        asked = item.about.get("asked") or {}
        was_tag = fixed == "tag" or asked.get("kind") == "tag" or item.was_tag
        moved = was_tag and item.target != commit and not item.new_ref
        if not changed and item.unproven:
            if open_:
                raise NotChecked(
                    "the source had other content at the recorded commit, or does not "
                    f"give it: {_some(open_)}. Did somebody change the record? Compare "
                    "them, then `--file PATH=mine` keeps what is here, and "
                    "`--file PATH=source` takes the text of the source"
                )
            item.word = "changed: the record did not fit its source"
        elif not changed and item.new_ref:
            item.word = f"changed: it follows {quoted(item.ref, 80)} from now on"
        elif not changed and item.lacks:
            item.word = "changed: the record does not name all its files as its own"
        elif not changed:
            item.word = f"stays at {item.ref}" if fixed else SAME_WORD
        elif moved:
            item.word = "changed: the tag was moved"
            if not fixed:
                item.word = "changed: the tag is gone, and a branch has its name"
        elif item.target and origin.is_older(item.target, commit):
            item.word = "changed, OLDER"
        else:
            item.word = "changed"
        if item.changed or self._asked_here(item):
            self._settle(item)

    def _find_lacks(self, item: Item) -> None:
        """Name the files of an item that the record gives only to others, as after a merge
        of two branches that kept the owners of one side."""
        for path, row in item.rows.items():
            entry = self.record.files.get(path)
            if row.recorded or not entry or not row.new:
                continue
            if row.source not in (file_fates.SAME, file_fates.ADDED):
                continue
            if entry["sha256"] == row.new.file.sha256:
                row.fate = Fate(6, file_fates.LEAVE, file_fates.RENEW)
                item.lacks.append(path)
                if self._answer(path) == file_fates.SOURCE and row.here != NEW:
                    if row.state is None and row.here == GONE:
                        row.fate = Fate(2, file_fates.WRITE, file_fates.RENEW)
                    elif isinstance(row.state, dict):
                        row.fate = Fate(4, file_fates.WRITE, file_fates.RENEW)
        mine = {*self.record.owned(item.key)}
        for path in item.old.licenses if item.old else ():
            if path in self.record.files and path not in mine:
                item.lacks.append(path)

    def _is_change(self, row: Row) -> bool:
        """Whether the source did something to this file."""
        if row.source in (file_fates.CHANGED, file_fates.ADDED):
            return True
        if row.source in (file_fates.DROPPED, file_fates.NEVER):
            return bool(row.recorded)
        old, new = row.old, row.new
        return bool(self.modes and old and new and old.file.runs != new.file.runs)

    def _asked_here(self, item: Item) -> bool:
        """Whether an answer names one of its files, also when nothing changed."""
        rows = item.rows.values()
        return any(row.fate.act in (file_fates.WRITE,) and row.recorded for row in rows)

    def _answer(self, path: str) -> str:
        for name, answer in self.answers.items():
            if name in (path, ".") or path.startswith(f"{name}/"):
                self.used.add(name)
                return answer
        return ""

    def _row(
        self,
        item: Item,
        path: str,
        sha: str,
        old: Copy | None,
        new: Copy | None,
        proven: bool,
    ) -> Row:
        state, data = update_runs.look(self.root, path, self.modes)
        if new is None:
            source = file_fates.DROPPED if old or proven else file_fates.NEVER
        elif old:
            same = file_fates.plain(old.file.data) == file_fates.plain(new.file.data)
            source = file_fates.SAME if same else file_fates.CHANGED
        elif sha:
            same = sha == new.file.sha256
            source = file_fates.SAME if same else file_fates.CHANGED
        else:
            source = file_fates.ADDED
        here = self._here(item, path, sha, old, new, proven, (state, data))
        if here == OLD and source == file_fates.CHANGED and old and new:
            if _renewed(path, old, new, data) is None:
                here = OTHER  # the addresses of this project are a change, which meets
        answer, main = self._answer(path), bool(new and new.main)
        if not sha and here == OTHER and state is None:
            answer = ""  # something else has the place: no answer makes that this file
        fate = file_fates.fate(
            bool(sha), source, here, item.is_skill, main, False, answer
        )
        if sha and not proven and source == file_fates.SAME:
            # The source did not change it, but the record has another text. From now on
            # it has the one of the source, and what is here counts as a change.
            act = file_fates.WRITE if answer == file_fates.SOURCE else file_fates.LEAVE
            fate = Fate(4, act, file_fates.RENEW)
        old = old if proven or not sha else None  # nobody knows what was copied
        return Row(path, source, here, fate, sha, old, new, state, data)

    def _here(
        self,
        item: Item,
        path: str,
        sha: str,
        old: Copy | None,
        new: Copy | None,
        proven: bool,
        found: tuple[update_runs.State, bytes],
    ) -> str:
        """What is in the place of a file, beside what the source had and has."""
        state, data = found
        if state == ODD:
            return ODD
        if state is None:
            if sha or not (there := self._occupant(item, path)):
                return GONE
            return SIBLING if there in self.record.owned(item.key) else OTHER
        text = file_fates.plain(data)
        exact = [(OLD, old if proven else None), (NEW, new)]
        for word, copy in exact:
            if copy and text in (file_fates.plain(copy.file.data), _ready(copy)):
                return word
        if sha and proven and source_items.hash_of(data) == sha:
            return OLD
        for word, copy in exact:
            if not sha or not copy or item.is_skill:  # a skill orders no change
                continue
            words = _spelling(path, copy, data)
            if words is None:
                continue
            if word == NEW and _own_words(copy, words):
                if old is None or _spelling(path, old, data) is not None:
                    continue  # it can be an address that only the source changed
            if word == NEW or _goes_on(path, copy, new, words):
                return word
        return OTHER

    def _occupant(self, item: Item, path: str) -> str:
        if not item.is_skill:
            return components.occupant(self.root, path)
        folder, base = posixpath.split(path)
        for name in components._listing(self.root / folder):
            if name != base and name.casefold() == base.casefold():
                other = components._join(folder, name)
                goes = other in self._hashes(item) and not (
                    item.new and other in item.new.files
                )
                if not goes or not self._knows_case():
                    return other
        return ""

    def _knows_case(self) -> bool:
        return not (self.root / source_items.AGENT.upper()).exists()

    def _decide_dropped(self, item: Item) -> None:
        """Ask about a file that the source dropped, when something still needs it here."""
        rows = [r for r in item.rows.values() if r.fate.row == 10 and not item.is_skill]
        rows = [r for r in rows if not self._answer(r.path)]
        rows = [r for r in rows if not self.others_of(r.path, item.key)]
        if not rows:
            return
        written = {r.path for r in item.rows.values() if r.fate.act in _WRITES}
        leads = item.old.needs.leads if item.old else {}
        goes = {*written, *(r.path for r in rows)}
        for row in rows:
            broken = any(goal in written for path, goal in leads if path == row.path)
            uses = components.uses_of(self.root, {*self.files()} - goes, {row.path})
            if broken or any(" imports " in use for use in uses):
                row.fate = file_fates.fate(
                    True, row.source, row.here, False, needed=True
                )

    # --- What is written

    def _settle(self, item: Item) -> None:
        """Work out the bytes of each file, and what stops the item or waits."""
        stops = []
        for row in item.rows.values():
            act = row.fate.act
            if act == file_fates.STOP:
                if not row.recorded and self.others_of(row.path, item.key):
                    continue  # the plan decides, because that item may move too
                stops.append(self._why_stopped(item, row))
            elif act == file_fates.DELETE:
                row.drops = True
                row.deletes = not self.others_of(row.path, item.key)
                if not row.deletes:  # the plan looks whether they let it go too
                    row.fate = Fate(row.fate.row, file_fates.LEAVE, row.fate.entry)
            elif act == file_fates.WRITE and row.new:
                row.after = self._written(item, row, row.new)
                if row.here == OLD and row.old:
                    found = _spelling(row.path, row.old, row.data) or {}
                    for was, now in _own_words(row.old, found).items():
                        item.version.notes.append(
                            f"{quoted(row.path)} keeps your import of {quoted(now)} in "
                            f"place of {quoted(was)}"
                        )
            elif act in (file_fates.MERGE, file_fates.ASK) and row.new:
                self._merge(item, row, row.new)
            elif act == file_fates.ASK:
                item.questions[row.path] = (
                    f"{quoted(row.path)}: the source has it no longer, and something "
                    "here still needs it, or it needs what changes. Keep it as the "
                    f"project's own code, `{option(row.path, 'mine')}`, or delete it, "
                    f"`{option(row.path, 'source')}`"
                )
            elif self._only_mode(row) and row.new:
                row.after = (row.data, row.new.file.runs)
        if why := self._place_problem(item):
            stops.append(why)
        here = [r for r in item.rows.values() if r.recorded and r.here != GONE]
        main = f"{source_items.SKILL_FOLDER}/{source_items.skill_of(item.key)}/SKILL.md"
        lost = (
            item.is_skill and item.rows[main].here == GONE if item.is_skill else False
        )
        if (not here or lost) and not any(r.after for r in item.rows.values()):
            stops.append(
                "its files are not here any more. Did somebody take it out? Then forget "
                f"it: `{sources._remove_command(self.args, item.key)}`"
            )
        if stops:
            item.why = "; ".join(dict.fromkeys(stops))

    def hand_over(self, item: Item, row: Row, other: Item) -> None:
        """A file that an item has no longer and another one has now goes on there, with
        all that is known about it: nobody deletes it or asks whether it can go."""
        path, its = row.path, other.rows[row.path]
        if row.here == GONE and not its.after:  # nothing is here that could go on
            return
        row.fate = Fate(row.fate.row, file_fates.LEAVE, file_fates.FORGET)
        row.deletes, row.drops, row.partner = False, False, other.key
        item.questions.pop(path, None)
        if row.here == GONE:
            return
        proven = path not in item.unproven
        if not proven:
            other.unproven.append(path)
        other.rows[path] = self._row(
            other, path, row.recorded, row.old, its.new, proven
        )
        other.why = ""
        other.questions.clear()
        self._settle(other)

    def _place_problem(self, item: Item) -> str:
        """What stands in the way of new files, as in a first copy."""
        written = [r.path for r in item.rows.values() if r.after]
        new = [r.path for r in item.rows.values() if r.after and r.here == GONE]
        try:
            source_items._check_names(written)
            components.check_places(self.root, new)
        except Problem as exc:
            return str(exc)
        places = {*written, *(r.path for r in item.rows.values() if r.recorded)}
        for path in places:
            if other := places & {*map(str, _parents(path))}:
                return f"{quoted(min(other))} is a file in one version and a folder in the other"
        return ""

    def _why_stopped(self, item: Item, row: Row) -> str:
        if row.fate.row == 3:
            return (
                f"{quoted(row.path)} is a link, a folder or a large file here. Keep it "
                f"with `{option(row.path, 'mine')}`"
            )
        there = self._occupant(item, row.path) or row.path
        why = f"its file {quoted(row.path)} has no place, because the project has {quoted(there)}"
        if there != row.path or row.here != OTHER:
            return why
        return (
            f"{why}. Is that the same thing, such as from an earlier version? Ask the "
            "user. Then it belongs to this item from now on and stays as it is here, and "
            f"what the source changes later is a question: `{option(row.path, 'mine')}`"
        )

    def others_of(self, path: str, key: str) -> list[str]:
        """The other items that the record names for a file."""
        entry = self.record.files.get(path)
        return sorted({*entry["owners"]} - {key}) if entry else []

    def _only_mode(self, row: Row) -> bool:
        """Whether only the right to run changed at the source, and nobody changed it
        here."""
        return bool(
            self.modes
            and row.recorded
            and row.old
            and row.new
            and isinstance(row.state, dict)
            and row.here in (OLD, NEW, OTHER)
            and row.old.file.runs != row.new.file.runs
            and row.state["runs"] == row.old.file.runs
            and self._answer(row.path) != file_fates.MINE
        )

    def _written(self, item: Item, row: Row, new: Copy) -> tuple[bytes, bool]:
        """The new text with the imports of this project, and whether it can run."""
        # With the answer `source`, what the user changed goes, an address too.
        old = row.old if row.here == OLD else None
        text = _renewed(row.path, old, new, row.data)
        if text is None:
            text = new.file.data
            item.version.notes += [  # by hand, as after a first copy
                f"import to change: {row.path}:{line} {quoted(was)} -> {quoted(goal)}"
                for line, was, goal in new.changes
            ]
        return file_fates.with_ends_of(text, row.data), self._runs(row, new)

    def _runs(self, row: Row, new: Copy) -> bool:
        if not isinstance(row.state, dict):
            return new.file.runs
        if self.modes and row.old and row.old.file.runs != new.file.runs:
            return new.file.runs
        return bool(row.state["runs"])

    def _merge(self, item: Item, row: Row, new: Copy) -> None:
        """Lay the texts of a file that both sides changed beside each other, and take
        the result when the agent says that it is done."""
        path, done = row.path, row.fate.act == file_fates.MERGE
        if not all(map(source_items.is_text, (new.file.data, row.data))):
            why = "it is no text, so nothing can be merged"
            answers = f"`{option(path, 'mine')}` or `{option(path, 'source')}`"
            if done:
                raise Problem(f"{quoted(path)}: {why}: answer {answers}")
            item.questions[path] = (
                f"{quoted(path)} differs here and at the source, and {why}. Which one "
                f"stays: {answers}"
            )
            return
        old = row.old if row.old and source_items.is_text(row.old.file.data) else None
        if not old:
            row.by_hand = "the source does not give the old text"
            if path in item.unproven:
                row.by_hand = "what was copied cannot be proven"
        here = file_fates.plain(row.data)
        theirs = _renewed(path, None, new, b"")
        if theirs is None:
            theirs = file_fates.plain(new.file.data)
        texts = {"here": here, "new": theirs}
        if old:
            texts = dict(
                zip(("old", "here", "new"), _sides(row, old, new), strict=True)
            )
        name = update_runs.digest_of(
            {word: source_items.hash_of(text) for word, text in texts.items()}
        )
        end = file_fates.key_name(path)
        folder = update_runs.folder_of(self.root) / "merge" / name
        result = folder / f"result{end}"
        if not result.is_file():
            if done:
                raise Problem(
                    f"{quoted(path)}: there is no merged text of these versions yet. "
                    f"Plan without this answer first, then write {result}"
                )
            update_runs.make_folder(self.root)
            for word, text in texts.items():
                update_runs.write_private(folder / f"{word}{end}", text)
            if old and (both := file_fates.merged(*texts.values())):
                update_runs.write_private(result, both[0])
            elif old:
                update_runs.write_private(folder / "by-hand", b"")
        if (folder / "by-hand").is_file():
            row.by_hand = "Git cannot put both changes together"
        row.merge = folder
        if done:
            data = file_fates.plain(result.read_bytes())
            file_fates.check_result(data, texts.values(), path)
            row.after = (file_fates.with_ends_of(data, row.data), self._runs(row, new))
            return
        if old and not row.by_hand:
            size = file_fates._mark_size(texts.values())
            row.conflicts = len(re.findall(rb"(?m)^<{%d}" % size, result.read_bytes()))
        item.questions[path] = ""


_WRITES = (file_fates.WRITE, file_fates.MERGE, file_fates.ASK)


def _parents(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:n]) for n in range(1, len(parts))]


def _script_words(copy: Copy) -> dict[str, str]:
    return {old: new for _, old, new in copy.changes}


def _ready(copy: Copy) -> bytes:
    """The text of the source with the changes that a copy orders."""
    data = file_fates.plain(copy.file.data)
    return file_fates.respell(data, copy.changes) if copy.changes else data


def _renewed(path: str, old: Copy | None, new: Copy, here: bytes) -> bytes | None:
    """The new text with the addresses that the imports of the old one have here. None
    when it cannot have exactly these."""
    words, text = _script_words(new), new.file.data
    if old and (found := _spelling(path, old, here)):
        words |= {spec: goal for spec, goal in found.items() if spec != goal}
    if not words or not source_items.is_text(text):
        return text
    return file_fates.spelled(path, text, words)


def _spelling(path: str, copy: Copy, data: bytes) -> dict[str, str] | None:
    return file_fates.spelling(path, copy.file.data, data)


def _goes_on(path: str, old: Copy, new: Copy | None, found: dict[str, str]) -> bool:
    """Whether every address that only the user changed is an import of the new version
    too, so that it gets their address again and nothing of them is lost."""
    own = _own_words(old, found).keys()
    return own <= {s for _, s in file_fates._specs(path, new.file.data if new else b"")}


def _own_words(old: Copy, found: dict[str, str]) -> dict[str, str]:
    """The addresses in imports that somebody changed and no copy had ordered."""
    ordered = _script_words(old)
    return {
        was: now for was, now in found.items() if now not in (was, ordered.get(was))
    }


def option(path: str, answer: str) -> str:
    """An answer about a file, as words for a shell."""
    return shlex.join(["--file", f"{path}={answer}"])


WORDS = ("ref", "item", "folder", "catalog", "at", "into", "copy")


def _led_by(about: dict[str, Any]) -> dict[str, Any]:
    """The words that lead to an item. Whether a version is a tag is no other word. An
    empty word is none, apart from `into`: that is the root folder."""
    asked = about.get("asked")
    words = {**asked} if isinstance(asked, dict) else {}
    words |= {"folder": about.get("folder")}
    words = {n: v for n, v in words.items() if v or (n == "into" and v is not None)}
    words.pop("kind", None)
    return words


def _in_order(names: Iterable[str]) -> list[str]:
    """First what says most: the version, and which item or folder."""
    return sorted(names, key=lambda n: (WORDS.index(n) if n in WORDS else 9, n))


def _word(name: str) -> str:
    """The name of such a word. The record can have any, also a whole sentence."""
    return name if name in WORDS else f"{quoted(name, 40)}:"


def _differs(name: str, new: Any, old: Any) -> str:
    """Two words of a record so that one sees what differs, however long they are."""
    said = (f"no {name}, and here it was ", ", and here there was none")
    if isinstance(new, list) and isinstance(old, list):
        said = (f"{name} without ", ", which was not there here")
        both = ([v for v in new if v not in old], [v for v in old if v not in new])
        if not any(both):
            return f"{name} has the same in another order, or one of them twice"
        new, old = (", ".join(map(str, some)) or None for some in both)
    elif new is not None and old is not None:
        new, old = str(new), str(old)
    new, old = (", ".join(v) if isinstance(v, list) else v for v in (new, old))
    texts = ["" if text is None else str(text or ".") for text in (new, old)]
    same = len(posixpath.commonprefix(texts))
    if max(map(len, texts)) > 150 and same > 30:
        texts = [f"...{text[same - 20 :]}" for text in texts]
    now, was = (quoted(text, 200) for text in texts)
    if new is None:
        return f"{said[0]}{was}"
    return (
        f"{name} {now}{said[1]}"
        if old is None
        else (f"{name} {now}, and here it was {was}")
    )


def _sides(row: Row, old: Copy, new: Copy) -> tuple[bytes, bytes, bytes]:
    """The three texts of a merge, with the same addresses in their imports, so that only
    real changes meet."""
    here = file_fates.plain(row.data)
    there = {spec for _, spec in file_fates._specs(row.path, here)}
    words = {}
    for spec, goal in _script_words(old).items():
        words[spec] = goal if goal in there and spec not in there else spec
    base = file_fates.spelled(row.path, old.file.data, words)
    theirs = file_fates.spelled(
        row.path, new.file.data, {**_script_words(new), **words}
    )
    if base is None or theirs is None:  # both or none, or an address would seem new
        base, theirs = map(file_fates.plain, (old.file.data, new.file.data))
    return base, here, theirs


def _answers(options: list[str]) -> dict[str, str]:
    """PATH=mine, source or merged. A folder or . stands for all files below it."""
    found = {}
    for text in options:
        path, equal, answer = text.rpartition("=")
        path = posixpath.normpath(path) if path else ""
        if not equal or not path or answer not in ("mine", "source", "merged"):
            raise Problem(
                f"--file {quoted(text)}: expected PATH=mine, PATH=source or PATH=merged"
            )
        found[path] = answer
    return dict(sorted(found.items(), key=lambda pair: -len(pair[0])))


def _some(paths: Iterable[str], limit: int = 6) -> str:
    return listed([quoted(path) for path in paths], limit)
