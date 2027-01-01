#!/usr/bin/env python3
"""Decide what an update means for one file, and read and write its text for that.

`fate` is the table of the design as a function without side effects. What is in the
project is only replaced when it is proven to be what the source had, or after an answer
of the user. Stdlib only.
"""

from __future__ import annotations

import posixpath
import re
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

import components
import source_items
from source_items import Problem, quoted

# What the source did with a file between the two commits.
SAME, CHANGED, ADDED, DROPPED, NEVER = "same", "changed", "added", "dropped", "never"
# What is in its place here. SIBLING is another file of the same item in its place.
GONE, ODD, OLD, NEW, OTHER, SIBLING = "gone", "odd", "old", "new", "other", "sibling"
MINE, SOURCE, MERGED = "mine", "source", "merged"
# What an update does with the file, and with its entry in the record.
WRITE, MERGE, DELETE, LEAVE, ASK, STOP = (
    *("write", "merge", "delete", "leave"),
    *("ask", "stop"),
)
KEEP, RENEW, FORGET = "keep", "renew", "forget"
MERGE_SECONDS = 20


class Fate(NamedTuple):
    row: int  # of the table in the design
    act: str
    entry: str


def fate(
    recorded: bool,
    source: str,
    here: str,
    skill: bool = False,
    main: bool = False,
    needed: bool = False,
    answer: str = "",
) -> Fate:
    """What happens to one file. `here` is OLD only when that is proven; `needed` says that
    something which stays still uses the file. The first row that fits counts."""
    there = source in (SAME, CHANGED, ADDED)  # in the new version
    if not recorded:
        return _not_recorded(source, here, main, answer, there)
    if here == GONE:
        if there and answer == SOURCE:
            return Fate(2, WRITE, RENEW)
        return Fate(2, LEAVE, RENEW if there else FORGET)
    if here == ODD:
        if source == SAME:
            return Fate(4, LEAVE, KEEP)
        if answer == MINE:
            return Fate(3, LEAVE, RENEW if there else FORGET)
        return Fate(3, STOP, KEEP)
    if source == SAME:
        if answer == SOURCE and here == OTHER:
            return Fate(4, WRITE, KEEP)
        return Fate(4, LEAVE, KEEP)
    if not there:
        return _dropped(here, skill, needed, answer)
    if here == NEW:
        return Fate(7, LEAVE, RENEW)
    row = 8 if here == OLD else 12
    if answer == MINE:
        return Fate(row, LEAVE, RENEW)
    if answer == MERGED:
        return Fate(row, MERGE, RENEW)
    if here == OLD or answer == SOURCE:
        return Fate(row, WRITE, RENEW)
    return Fate(row, ASK, KEEP)


def _not_recorded(source: str, here: str, main: bool, answer: str, there: bool) -> Fate:
    """A file that the source has and that no update may take for its own."""
    if not there:
        return Fate(0, LEAVE, FORGET)
    if here == GONE:
        if answer == MINE:
            return Fate(5, LEAVE, FORGET)
        return Fate(5, WRITE, RENEW)
    if source == SAME:
        return Fate(4, LEAVE, FORGET)
    if here == NEW:
        return Fate(6, LEAVE, RENEW)
    if main and here == OTHER and answer == MINE:
        return Fate(6, LEAVE, RENEW)
    if here == SIBLING or main:
        return Fate(6, STOP, FORGET)
    return Fate(6, LEAVE, FORGET)


def _dropped(here: str, skill: bool, needed: bool, answer: str) -> Fate:
    """The new version has a recorded file no longer."""
    if here != OLD:  # changed here
        return Fate(11, DELETE if answer == SOURCE else LEAVE, FORGET)
    if skill:
        return Fate(9, LEAVE if answer == MINE else DELETE, FORGET)
    if answer == SOURCE:
        return Fate(10, DELETE, FORGET)
    if needed and answer != MINE:
        return Fate(10, ASK, KEEP)
    return Fate(10, LEAVE, FORGET)


# --- Texts ----------------------------------------------------------------------------


def plain(data: bytes) -> bytes:
    """A text with the line ends of Linux; anything else as it is."""
    return data.replace(b"\r\n", b"\n") if source_items.is_text(data) else data


def with_ends_of(data: bytes, here: bytes) -> bytes:
    """A text with the line ends that the file has in this project."""
    both = source_items.is_text(data) and source_items.is_text(here)
    if not both or b"\n" not in here:
        return data
    if b"\n" not in here.replace(b"\r\n", b""):
        return plain(data).replace(b"\n", b"\r\n")
    return data if b"\r\n" in here else plain(data)


START_RE = re.compile(r"(?<![\w@./~$-])\S")  # where an address can start,
AFTER_RE = re.compile(r"[\w/.-]")  # and what goes on with it
MARK_RE = re.compile(r"""["'`]$|url\($""")  # what stands before one, and no name has


def _respelled(line: str, news: dict[str, list[str]]) -> str:
    """A line with other addresses, each as often as `news` has one for it."""
    sizes: dict[str, set[int]] = {}
    for old in news:
        sizes.setdefault(old[:1], set()).add(len(old))
    places: dict[str, list[int]] = {}
    for row in START_RE.finditer(line):
        for size in sizes.get(row[0], ()):
            at, end = row.start(), row.start() + size
            if line[at:end] in news and not AFTER_RE.match(line, end):
                places.setdefault(line[at:end], []).append(at)
    goals = {}
    for old, found in places.items():
        # In `import { clsx } from "clsx"` the address is the one in quotes.
        found.sort(key=lambda at: not MARK_RE.search(line[max(0, at - 4) : at]))
        for at, new in zip(found, news[old], strict=False):
            goals[at] = (at + len(old), new)
    parts, last = [], 0
    for at, (end, new) in sorted(goals.items()):
        if at >= last:
            parts += [line[last:at], new]
            last = end
    return "".join([*parts, line[last:]])


def respell(data: bytes, changes: Iterable[tuple[int, str, str]]) -> bytes:
    """A text with other addresses in its imports: the line, the old and the new one."""
    if not source_items.is_text(data):
        return data
    lines = data.decode("utf-8").split("\n")
    news: dict[int, dict[str, list[str]]] = {}
    for number, old, new in changes:
        if 0 < number <= len(lines):
            news.setdefault(number - 1, {}).setdefault(old, []).append(new)
    for index, those in news.items():
        lines[index] = _respelled(lines[index], those)
    return "\n".join(lines).encode()


def _specs(name: str, data: bytes) -> list[tuple[int, str]]:
    if not source_items.is_text(data):
        return []
    rows = components.imports_in(name, data.decode("utf-8"))
    return [(row.line, row.spec) for row in rows if row.how != "name"]


def spelling(name: str, old: bytes, here: bytes) -> dict[str, str] | None:
    """Which other addresses the imports of `old` have here, when that is all that differs.
    After a copy somebody has to change them, so this is no change of the user's."""
    old, here = plain(old), plain(here)
    if old == here:
        return {}
    before, now = _specs(name, old), _specs(name, here)
    if len(before) != len(now):
        return None
    found: dict[str, str] = {}
    for (_, was), (_, is_now) in zip(before, now, strict=True):
        if found.setdefault(was, is_now) != is_now:
            return None
    changes = [(line, was, found[was]) for line, was in before if found[was] != was]
    return found if respell(old, changes) == here else None


def spelled(name: str, data: bytes, words: dict[str, str]) -> bytes | None:
    """A text whose imports have the addresses that `words` names for them. None when
    it would not have exactly these, for example because a text in the same line looks
    like an address."""
    rows = _specs(name, plain(data))
    changes = [(n, s, words[s]) for n, s in rows if words.get(s, s) != s]
    if not changes:
        return plain(data)
    text = respell(plain(data), changes)
    goal = [(number, words.get(spec, spec)) for number, spec in rows]
    return text if _specs(name, text) == goal else None


MARKS = "<=>|"
MAX_MARK = 400  # a longer row of these signs makes each mark of a merge as long


def _mark_size(texts: Iterable[bytes]) -> int:
    """Longer than any row of these signs in the texts, so that no text looks like one."""
    rows = [r for text in texts for r in re.findall(rb"<+|=+|>+|\|+", text)]
    return max([6, *map(len, rows)]) + 1


def merged(old: bytes, here: bytes, new: bytes) -> tuple[bytes, int] | None:
    """Both changes in one text, with marks where they meet, and the number of these. None
    when Git cannot do it."""
    texts = [plain(text) for text in (here, old, new)]
    if not all(map(source_items.is_text, texts)):
        return None
    size = _mark_size(texts)
    if size > MAX_MARK:
        return None
    names = ("here", "old", "new")
    with tempfile.TemporaryDirectory() as folder:
        for name, text in zip(names, texts, strict=True):
            (Path(folder) / name).write_bytes(text)
        labels = [word for name in names for word in ("-L", name)]
        options = ["-p", "--no-diff3", f"--marker-size={size}", *labels]
        try:
            done = subprocess.run(  # noqa: S603 - fixed command on copies, no shell
                ["git", "merge-file", *options, *names],  # noqa: S607
                cwd=folder,
                env=source_items.plain_environment(),
                capture_output=True,
                timeout=MERGE_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
    if done.returncode < 0 or done.returncode > 127:
        return None
    return done.stdout, done.returncode


def check_result(data: bytes, texts: Iterable[bytes], path: str) -> None:
    """Refuse a merged text that nobody finished."""
    if not source_items.is_text(data) or not data.strip():
        raise Problem(f"{quoted(path)}: the merged text is empty or no text")
    marks = {bytes([sign]) * _mark_size(texts) for sign in MARKS.encode()}
    for number, line in enumerate(data.splitlines(), 1):
        if any(line.startswith(mark) for mark in marks):
            raise Problem(
                f"{quoted(path)}: line {number} of the merged text still has a mark of "
                "the merge"
            )


def key_name(path: str) -> str:
    """The end of a file's name, so that an editor and a formatter know its kind."""
    return posixpath.splitext(path)[1]
