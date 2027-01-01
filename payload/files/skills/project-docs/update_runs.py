#!/usr/bin/env python3
"""Carry out an update of installed items, finish one that was stopped, or take it back.

An update is data: for each file and each entry of the record what was there before and
what is there afterwards. It lies with all texts in a private folder outside the project,
so carrying it out needs no network and no decision. This file knows places and two
states. What an update means is decided in source_updates.py, which uses this.

The states of the files decide what a command does, never only its own marks: a run can be
killed between any two steps, and somebody can edit a file or change the branch between
any two commands.

Stdlib only.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import time
from collections.abc import Callable, Collection, Generator, Iterable
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import docs_search
import docs_sources
import source_items
from source_items import Problem, quoted

RUN_VERSION = 1
KEEP_DAYS = 30  # what an update replaced
FIRST_DAY = 1767225600  # 2026-01-01: a clock that said less was wrong
ODD = "odd"  # a link, a folder, or a file that is too large to read
MAX_READ = 2 * source_items.MAX_FILE
MAX_KEPT = 20  # texts of one file that this computer wrote, and words for one item
DIGEST_RE = re.compile(r"[0-9a-f]{32}")
STARTED, DONE, CLOSED = "started", "done", "closed"
BUSY = (
    "another session writes an update into this project just now. Nothing was changed "
    "here. Try again in a moment"
)
NOT_KEPT = "its private folder has no longer all texts, such as after a cleaner took a part of it"

State = dict[str, Any] | str | None  # of a file: there, ODD or not there


def digest_of(data: object) -> str:
    text = json.dumps(data, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()[:32]


# --- The states -----------------------------------------------------------------------


def look(root: Path, path: str, modes: bool = True) -> tuple[State, bytes]:
    """What is in this place now, with its content. Without `modes`, as where Git does not
    track them, nobody compares whether the file can run."""
    file = root / path
    if source_items.link_on(root, path):
        return ODD, b""
    try:
        about = file.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None, b""
    except OSError:
        return ODD, b""
    if not stat.S_ISREG(about.st_mode) or about.st_size > MAX_READ:
        return ODD, b""
    try:
        data = file.read_bytes()
    except OSError:
        return ODD, b""
    return state_of(data, about.st_mode, modes), data


def text_name(data: bytes) -> str:
    """The name of a kept text. The hash of the record is the same for all line ends."""
    return hashlib.sha256(data).hexdigest()


def state_of(data: bytes, mode: int, modes: bool = True) -> dict[str, Any]:
    return {
        "sha256": source_items.hash_of(data),
        "bytes": text_name(data),
        "runs": bool(mode & 0o100),
        "modes": modes,
        "mode": stat.S_IMODE(mode) & 0o777,
    }


def same(one: State, other: State) -> bool:
    """Whether two states of a file are the same, apart from what nobody compares."""
    if not isinstance(one, dict) or not isinstance(other, dict):
        return one == other and one != ODD
    modes = one["modes"] and other["modes"]
    return one["sha256"] == other["sha256"] and not (
        modes and one["runs"] != other["runs"]
    )


def entry_of(
    record: source_items.Record, path: str, keys: Collection[str]
) -> dict[str, Any] | None:
    """What the record says about a file, with only those owners that are in `keys`."""
    entry = record.files.get(path)
    if not entry:
        return None
    return {**entry, "owners": sorted({*entry["owners"]} & {*keys})}


def others_beside(record: source_items.Record, run: Run) -> dict[str, list[str]]:
    """Which items beside those of a run have its files, before it is carried out."""
    found = {}
    for path in sorted({*run.files, *run.entries}):
        owners = {*record.files.get(path, {}).get("owners", ())}
        if outside := sorted(owners - {*run.items}):
            found[path] = outside
    return found


def same_entry(one: dict[str, Any] | None, other: dict[str, Any] | None) -> bool:
    if not one or not other:  # an entry that only others need is none for a run
        return not (one or other or {"owners": []})["owners"]
    return one["owners"] == other["owners"] and one["sha256"] == other["sha256"]


# --- The private folder ---------------------------------------------------------------


@dataclass
class Run:
    """An update, or what takes one back. Every pair is a state before and one after."""

    root: str
    items: dict[str, list[Any]] = field(default_factory=dict)
    entries: dict[str, list[Any]] = field(default_factory=dict)
    files: dict[str, list[Any]] = field(default_factory=dict)
    words: list[str] = field(default_factory=list)  # what it is, a line for each item
    steps: list[str] = field(default_factory=list)  # what the agent changes beside it
    then: list[str] = field(default_factory=list)  # what it does after that
    agreed: dict[str, Any] = field(default_factory=dict)  # see `agree`
    others: dict[str, list[str]] = field(
        default_factory=dict
    )  # who has a file beside it
    edited: list[str] = field(default_factory=list)  # what was changed after that run
    back_of: str = ""  # the run that this one takes back
    texts: dict[str, bytes] = field(default_factory=dict)  # by their names
    mark: dict[str, Any] = field(default_factory=dict)  # how far it came

    def data(self) -> dict[str, Any]:
        names = (
            "root",
            "items",
            "entries",
            "files",
            "words",
            "steps",
            "then",
            "agreed",
            "others",
            "edited",
        )
        found = {name: getattr(self, name) for name in names}
        return {"version": RUN_VERSION, **found, "back_of": self.back_of}

    @property
    def digest(self) -> str:
        return digest_of(self.data())

    @property
    def step(self) -> str:
        return str(self.mark.get("step", ""))

    @property
    def number(self) -> int:
        return int(self.mark.get("number", 0))

    @property
    def when(self) -> str:
        """When something happened to it last, for a person."""
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(self.mark.get("time", 0)))


@contextmanager
def private() -> Generator[None, None, None]:
    """What is written meanwhile can be read only by the user."""
    before = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(before)


def folder_of(root: Path) -> Path:
    """The private folder of a checkout. It lies beside the copies of documentation, where
    the cleaner of this setup deletes it once the checkout is gone."""
    root = Path(os.path.realpath(root))
    folder = Path(docs_sources.copy_folder(Path.home(), "updates", str(root)))
    if Path(os.path.realpath(folder)).is_relative_to(root):
        raise Problem(
            f"the cache folder {folder} lies inside the project, so nothing can be kept "
            "there. Ask the user to set XDG_CACHE_HOME to a folder outside it"
        )
    return folder


def make_folder(root: Path) -> Path:
    folder = folder_of(root)
    if folder.is_symlink():
        raise Problem(f"{folder} is a link; delete it")
    real = Path(os.path.realpath(root))
    with private():
        try:
            docs_search.prepare(folder, f"updates:{real}", real)
        except docs_search.CopyError as exc:
            raise Problem(f"{folder} cannot be used: {exc}") from None
        (folder / "runs").mkdir(exist_ok=True)
    folder.chmod(0o700)
    return folder


def _sync(folder: Path) -> None:
    """Without this, a power loss can forget that a file was renamed."""
    with suppress(OSError):  # not every file system can
        handle = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)


def write_private(file: Path, data: bytes) -> None:
    """Write a file of the private folder, whole or not at all."""
    part = file.with_name(f"{file.name}.part")
    with private():
        file.parent.mkdir(parents=True, exist_ok=True)
        part.unlink(missing_ok=True)
        with part.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        part.replace(file)
    _sync(file.parent)


def read_json(file: Path) -> dict[str, Any]:
    with suppress(OSError, ValueError, RecursionError):
        data = json.loads(file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    return {}


def save(root: Path, run: Run) -> str:
    """Keep a plan with all its texts, and return its digest."""
    digest = run.digest
    place = make_folder(root) / "runs" / digest
    for name, text in sorted(run.texts.items()):
        if _text(place, name) is None:
            write_private(place / "texts" / name, text)
    write_private(place / "plan.json", json.dumps(run.data()).encode())
    return digest


def _text(place: Path, name: str) -> bytes | None:
    with suppress(OSError):
        data = (place / "texts" / name).read_bytes()
        if text_name(data) == name:
            return data
    return None


def _wanted(run: Run) -> set[str]:
    pairs = run.files.values()
    return {state["bytes"] for pair in pairs for state in pair if state}


def read(root: Path, digest: str, texts: bool = True) -> Run | None:
    """A run with this digest as it was kept, or nothing when a part of it is missing or is
    not what the digest covers."""
    if not DIGEST_RE.fullmatch(digest):
        return None
    place = folder_of(root) / "runs" / digest
    data = read_json(place / "plan.json")
    if data.pop("version", None) != RUN_VERSION:
        return None
    try:
        run = Run(**data, mark=read_json(place / "mark.json"))
        if run.digest != digest or run.root != os.path.realpath(root):
            return None
    except TypeError:
        return None
    for name in sorted(_wanted(run)) if texts else ():
        found = _text(place, name)
        if found is None:
            return None
        run.texts[name] = found
    return run


def all_runs(root: Path) -> list[Run]:
    """All runs that were begun, the last one first, without their texts."""
    folder = folder_of(root) / "runs"
    found = []
    with suppress(OSError):
        for place in folder.iterdir():
            if (place / "mark.json").is_file() and (
                run := read(root, place.name, texts=False)
            ):
                found.append(run)
    return sorted(found, key=lambda run: -run.number)


def _mark(root: Path, run: Run, step: str) -> None:
    """Say how far a run came. The number gives their order, as a clock can go back."""
    number, branch = run.number, run.mark.get("branch", "")
    if step == STARTED:
        number = 1 + max((other.number for other in all_runs(root)), default=0)
        branch = branch_of(root)
    now = int(time.time())
    run.mark = {"step": step, "number": number, "time": now, "branch": branch}
    place = folder_of(root) / "runs" / run.digest
    write_private(place / "mark.json", json.dumps(run.mark).encode())


def branch_of(root: Path) -> str:
    """The branch that is checked out, or "" for none."""
    if not (root / ".git").exists():
        return ""
    with suppress(Problem):
        return source_items.git(root, "symbolic-ref", "-q", "HEAD").strip()
    return ""


def tidy(root: Path) -> None:
    """Forget what is older than a month, apart from a run that is not finished and the
    one that it takes back."""
    folder = folder_of(root)
    limit = time.time() - KEEP_DAYS * 24 * 3600
    begun = [run for run in all_runs(root) if run.step == STARTED]
    needed = {name for run in begun for name in (run.digest, run.back_of)}
    for place in [*folder.glob("runs/*"), *folder.glob("merge/*")]:
        mark = read_json(place / "mark.json")
        with suppress(OSError):
            last = mark.get("time") or place.stat().st_mtime
            if mark.get("step") == STARTED or place.name in needed:
                continue
            if FIRST_DAY < last < limit:
                shutil.rmtree(place)


# --- What the user agreed to ----------------------------------------------------------


def agreed(root: Path) -> dict[str, Any]:
    """For each item that this computer wrote into this project: the address, the ref and
    the words that led to it, the hashes of its files and all that it brings beside them.
    It counts for all worktrees."""
    return _entries(_agreed_file(root))


def _entries(file: Path) -> dict[str, Any]:
    """What `agree` wrote. An entry of another form counts as none: then a plan asks."""
    return {key: about for key, about in read_json(file).items() if _is_entry(about)}


def _is_entry(about: Any) -> bool:
    def texts(value: Any) -> bool:
        return isinstance(value, list) and all(isinstance(v, str) for v in value)

    if not isinstance(about, dict) or not isinstance(about.get("location"), str):
        return False
    also, wrote, has = (about.get(name) for name in ("also", "wrote", "has"))
    if not isinstance(also, list) or not all(isinstance(led, dict) for led in also):
        return False
    return (
        all(
            isinstance(led.get("asked"), (dict, type(None)))
            and isinstance(led.get("folder"), (str, type(None)))
            for led in (about, *also)
        )
        and isinstance(wrote, dict)
        and all(map(texts, wrote.values()))
        and isinstance(has, list)
        and all(texts(one) and len(one) == 3 for one in has)
    )


def agreement(about: dict[str, Any]) -> dict[str, Any]:
    """What a yes to a source covers: the address, and the words that lead to the item."""
    asked, folder = about.get("asked", {}), about.get("folder", "")
    return {"location": about["location"], "asked": asked, "folder": folder}


def text_of(commit: str, sha256: str) -> str:
    """How `agree` keeps that a file of this commit had this text. A branch or a run that
    was taken back can have an older commit than the last one."""
    return f"{commit} {sha256}"


def _agreed_file(root: Path) -> Path:
    return folder_of(docs_sources.project_of(root)) / "agreed.json"


def agree(root: Path, new: dict[str, Any], gone: Iterable[str] = ()) -> None:
    """Remember what was carried out, and forget what was taken out."""
    if not new and not _agreed_file(root).is_file():
        return
    with _own_lock(docs_sources.project_of(root)) as folder:
        file = folder / "agreed.json"
        known = _entries(file)
        before = json.dumps(known, sort_keys=True)
        for key in gone:
            known.pop(key, None)
        for key, about in new.items():
            old = known.get(key, {})
            if "wrote" not in about:  # an update was taken back
                if old and about["before"]:
                    known[key] = _taken_back(old, about)
                else:
                    known.pop(key, None)
                continue
            wrote = old.get("wrote", {})
            hashes = {}
            for path in {*wrote, *about["wrote"]}:
                some = [*wrote.get(path, []), *about["wrote"].get(path, [])]
                hashes[path] = list(dict.fromkeys(reversed(some)))[:MAX_KEPT][::-1]
            words = {name: about.get(name) for name in ("asked", "folder")}
            also = [words, *about.get("also", [])]  # and those that it replaced
            also += old.get("also", []) if same_source(old, about) else []
            also = [w for n, w in enumerate(also) if w not in also[:n]][:MAX_KEPT]
            known[key] = {"has": [], **about, "also": also, "wrote": hashes}
            known[key].pop("before", None)
        if json.dumps(known, sort_keys=True) != before:
            write_private(file, json.dumps(known).encode())
        if not known and not any(any(folder.glob(f"{n}/*")) for n in ("runs", "merge")):
            docs_search.delete(folder)  # nothing of this project is left


def _taken_back(old: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
    """An entry without what only this update added to it. Another worktree can have
    carried out more meanwhile, and that stays."""
    before = run["before"]
    if not same_source(before, old):
        return {**before, "wrote": old["wrote"]}
    less = [one for one in run["has"] if one not in before["has"]]
    words = {name: run.get(name) for name in ("asked", "folder")}
    also = [w for w in old["also"] if w != words or w in before["also"]]
    return {
        **old,
        **(also[0] if also else {}),
        "has": [one for one in old["has"] if one not in less],
        "also": also or old["also"],
    }


def same_source(one: dict[str, Any], other: dict[str, Any]) -> bool:
    return one.get("location") == other.get("location")


@contextmanager
def _own_lock(project: Path) -> Generator[Path, None, None]:
    """The private folder of a project, for one process at a time."""
    while True:
        folder = make_folder(project)
        lock = folder / "agreed.lock"
        with private():
            handle = os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            with suppress(OSError):  # another process can have deleted the folder
                if os.path.samestat(os.fstat(handle), os.stat(lock)):
                    yield folder
                    return
        finally:
            os.close(handle)


# --- Where a run stands ---------------------------------------------------------------


@dataclass
class Stand:
    """The project beside the two states of a run."""

    files: dict[str, str]  # for each file: before, after or other
    entries: str  # of the record: before, after, both or other

    def files_are(self, *kinds: str) -> bool:
        return all(kind in kinds for kind in self.files.values())

    @property
    def others(self) -> list[str]:
        return [path for path, kind in self.files.items() if kind == "other"]


def _side(fits: tuple[bool, bool]) -> str:
    return {(True, True): "both", (True, False): "before", (False, True): "after"}.get(
        fits, "other"
    )


def stand_of(root: Path, run: Run, record: source_items.Record) -> Stand:
    files = {}
    for path, (old, new) in run.files.items():
        here, _ = look(root, path)
        files[path] = _side((same(here, old), same(here, new)))
    return Stand(files, _entries_stand(run, record))


def _entries_stand(run: Run, record: source_items.Record) -> str:
    fits = [True, True]
    for key, pair in run.items.items():
        for side in (0, 1):
            fits[side] &= record.items.get(key) == pair[side]
    for path, pair in run.entries.items():
        here = entry_of(record, path, run.items)
        for side in (0, 1):
            fits[side] &= same_entry(here, pair[side])
    return _side((fits[0], fits[1]))


def _later_back(run: Run, runs: list[Run]) -> Run | None:
    """The last run that has begun to take this one back, or to do so in its place."""
    of = {run.digest, run.back_of} - {""}
    return next((r for r in runs if r.back_of in of and r.number > run.number), None)


def is_busy(root: Path) -> bool:
    """Whether another session writes just now. Not for one that holds the lock itself."""
    with suppress(OSError):
        handle = os.open(root / source_items.AGENT, os.O_RDONLY)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(handle)
    return False


def unfinished(
    root: Path, record: source_items.Record | None = None
) -> tuple[Run, str] | None:
    """The run that was stopped in this checkout, and why it cannot go on, if so. One that
    belongs to another branch is not named: its entries are not those of this one. One that
    lacks only its last mark gets it."""
    try:
        runs = all_runs(root)
    except Problem:  # the cache lies inside the project: no run was ever kept
        return None
    begun = [r for r in runs if r.step == STARTED and not _later_back(r, runs)]
    if not begun:
        return None
    record = source_items.load(root) if record is None else record
    for run in begun:
        stand = stand_of(root, run, record)
        if stand.entries == "other":
            continue
        if _is_done(run, stand):
            # Another branch can have the same from elsewhere: that says nothing about
            # the files of the branch where it stopped.
            if run.mark.get("branch", "") == branch_of(root):
                _finish(root, run)
        elif read(root, run.digest) is not None:  # a damaged one stops nobody
            return run, _why_not(stand)
    return None


def _is_done(run: Run, stand: Stand) -> bool:
    """Whether only the mark is missing. An update writes its entries after all files, so
    these can have been edited since."""
    if stand.files_are("after", "both") and stand.entries in ("after", "both"):
        return True
    return run.step == STARTED and not run.back_of and stand.entries == "after"


def close_damaged(root: Path) -> list[str]:
    """Close the stopped runs that lost a part of their texts, and say what they wrote."""
    lines = []
    for run in all_runs(root):
        if run.step == STARTED and read(root, run.digest) is None:
            lines.append(_lost(root, run.digest))
    return lines


def _why_not(stand: Stand) -> str:
    if others := stand.others:
        some = ", ".join(map(quoted, others[:3])) + " and more" * (len(others) > 3)
        return f"{some} changed since"
    return ""


def commands_for(run: Run, why: str, command: Callable[..., str]) -> list[str]:
    """How to go on with a run that was stopped."""
    what = "taking back an update" if run.back_of else "an update"
    lines = [f"{what[0].upper()}{what[1:]} of {run.when} was stopped halfway:"]
    lines += [f"  {line}" for line in run.words[:8]]
    if why:
        lines.append(f"It cannot go on, because {why}.")
    else:
        lines.append(f"  finish it:    {command('--apply', run.digest)}")
    back = run.back_of or run.digest
    lines.append(f"  take it back: {command('--undo', back)}")
    return lines


MOVE_IT = (
    "Nothing was changed now. It is not from this update, so nothing touches it: ask the "
    "user whether you may move it to another place, then run the same command again"
)


def _what_is_there(root: Path, path: str) -> str:
    link = source_items.link_on(root, path)
    if link and link != root / path:
        place = link.relative_to(root).as_posix()
        return f"{quoted(place)}, where {quoted(path)} lies, is a link now"
    return f"{quoted(path)} is a link, a folder or a large file now"


class Halfway(Problem):
    """An update was stopped: what it is and the ways on, each in a line of its own."""

    def __init__(self, lines: list[str]) -> None:
        super().__init__("\n".join(lines))
        self.lines = lines


def check_finished(
    root: Path,
    record: source_items.Record,
    command: Callable[..., str],
    locked: bool = True,
) -> None:
    """Stop any other change of the record while an update is half done. `locked`: this
    process holds the lock, so no other one can be at it."""
    if found := unfinished(root, record):
        if not locked and is_busy(root):
            raise Problem(BUSY)
        lines = commands_for(*found, command)
        raise Halfway([*lines, "Do one of both first; nothing was changed."])


# --- The writer -----------------------------------------------------------------------


@dataclass
class Outcome:
    run: Run
    already: bool = False
    wrote: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)


def carry_out(root: Path, digest: str, command: Callable[..., str]) -> Outcome:
    """Do what a plan says, or the rest of it."""
    again = f"Plan again: {command()}"
    with source_items.locked(root):
        run = read(root, digest)
        if run is None:
            raise Problem(f"{_lost(root, digest)}. {again}")
        record = source_items.load(root)
        other = unfinished(root, record)
        if other and other[0].digest not in (digest, run.back_of):
            if not run.back_of or other[0].back_of != run.back_of:
                check_finished(root, record, command)
        run.mark = read_json(folder_of(root) / "runs" / digest / "mark.json")
        stand = stand_of(root, run, record)
        begun = run.step == STARTED and not _later_back(run, all_runs(root))
        if _is_done(run, stand) and (
            begun or stand.files_are("after", "both") and stand.entries != "before"
        ):
            # Another branch can have the same from elsewhere, see `unfinished`.
            if not begun or run.mark.get("branch", "") == branch_of(root):
                _finish(root, run)
            return Outcome(run, already=True)
        if stand.entries == "other" and begun:
            raise Problem(
                "the record has another state of these items than before or after this "
                "update, such as on another branch. Nothing was changed. Go on with it on "
                f"its branch. {again}"
            )
        if begun and (why := _why_not(stand)):
            lines = commands_for(run, why, command)
            raise Halfway([*lines, "Nothing was changed now."])
        as_before = stand.files_are("before", "both") and stand.entries != "after"
        if stand.entries != "other" and (begun or as_before):
            _check_way_free(root, run)
            return _write(root, run, record, command)
        if run.step:
            raise Problem(
                f"this update was carried out on {run.when}, and the project has changed "
                f"since. Nothing was changed. {again}"
            )
        raise Problem(
            f"the project has changed since this plan{_some(stand)}. Nothing was changed. "
            f"{again}"
        )


def _check_way_free(root: Path, run: Run) -> None:
    """Stop before the first write when a file stands where a folder has to be."""
    goes = {path for path, (_, new) in run.files.items() if new is None}
    for path, (_, new) in run.files.items():
        for up in PurePosixPath(path).parents if new else ():
            place = root / up
            if os.path.lexists(place) and not place.is_dir() and str(up) not in goes:
                raise Problem(
                    f"{quoted(str(up))} is a file now, and {quoted(path)} needs a folder "
                    f"there. {MOVE_IT}"
                )


def _some(stand: Stand) -> str:
    return f": {', '.join(map(quoted, stand.others[:3]))}" if stand.others else ""


def _lost(root: Path, digest: str) -> str:
    """Why there is no such run any more. A run that had begun is closed."""
    run = read(root, digest, texts=False)
    if run is None:
        return f"there is no plan {quoted(digest, 40)}"
    words = f"the update {digest} cannot go on: {NOT_KEPT}"
    if run.step != STARTED:
        return f"{words}. Nothing was changed"
    wrote = _written(root, run)
    _mark(root, run, CLOSED)
    return f"{words}. It is closed now. {wrote}. A new plan goes on from there"


def _written(root: Path, run: Run) -> str:
    wrote = [
        path
        for path, (old, new) in run.files.items()
        if same(look(root, path)[0], new) and not same(old, new)
    ]
    return f"It had written: {', '.join(map(quoted, wrote)) or 'nothing'}"


def _finish(root: Path, run: Run) -> None:
    for path, (_, new) in (
        run.files.items() if run.step == STARTED or run.back_of else ()
    ):
        if new is None:  # a stop can come between two folders, or before the first file
            _drop_folders(root, path)
    agree(root, run.agreed)
    if run.step != DONE:
        if not run.step:  # a teammate brought the same files and entries
            _mark(root, run, STARTED)
        _mark(root, run, DONE)
    for other in all_runs(root) if run.back_of else ():
        if other.step == STARTED and run.back_of in (other.digest, other.back_of):
            _mark(root, other, CLOSED)


def _write(
    root: Path, run: Run, record: source_items.Record, command: Callable[..., str]
) -> Outcome:
    after = _record_after(run, record)
    done = Outcome(run)
    _mark(root, run, STARTED)
    with source_items._stage(root) as stage:
        if run.back_of:
            source_items._save(root, after, stage)
        # What goes first: it can stand where something else comes.
        for path in sorted(run.files, key=lambda p: (run.files[p][1] is not None, p)):
            old, new = run.files[path]
            if same(look(root, path)[0], new):
                pass
            elif new is None:
                _check_still(root, path, run, command)
                _delete(root, path)
                done.deleted.append(path)
            else:
                _replace(root, stage, path, run, command)
                done.wrote.append(path)
            if new is None:  # also after a stop between the file and its folders
                _drop_folders(root, path)
        for folder in {(root / path).parent for path in run.files}:
            _sync(folder)
        if not run.back_of:
            source_items._save(root, after, stage)
            _sync(root / source_items.AGENT)
    _finish(root, run)
    return done


def _check_still(root: Path, path: str, run: Run, command: Callable[..., str]) -> None:
    """Somebody can save a file while this runs."""
    if not same(look(root, path)[0], run.files[path][0]):
        back = run.back_of or run.digest
        raise Problem(
            f"{quoted(path)} changed just now. It was not overwritten, and the rest was not "
            f"done. Take back what was done: {command('--undo', back)}"
        )


def _replace(
    root: Path, stage: Path, path: str, run: Run, command: Callable[..., str]
) -> None:
    new = run.files[path][1]
    source_items.check_way(root, path)
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    stage.unlink(missing_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    handle = os.open(stage, flags, 0o777 if new["runs"] else 0o666)
    with os.fdopen(handle, "wb") as stream:
        stream.write(run.texts[new["bytes"]])
        stream.flush()
        if new.get("mode") is not None:
            os.fchmod(handle, new["mode"])
        os.fsync(handle)
    _check_still(root, path, run, command)
    stage.replace(target)


def _delete(root: Path, path: str) -> None:
    source_items.check_way(root, path)
    file = root / path
    made = file.parent / "__pycache__"  # what Python made from it
    if path.endswith(".py") and not made.is_symlink():
        for old in made.glob(f"{PurePosixPath(path).stem}.*.pyc"):
            if old.is_file() and not old.is_symlink():
                old.unlink()
        with suppress(OSError):
            made.rmdir()
    file.unlink(missing_ok=True)


def _drop_folders(root: Path, path: str) -> None:
    """Delete the folders on the way to a file that are empty without it."""
    if source_items.link_on(root, path):
        return
    for up in PurePosixPath(path).parents:
        if up.as_posix() in (".", source_items.SKILL_FOLDER, source_items.AGENT):
            break
        try:
            (root / up).rmdir()
        except FileNotFoundError:
            continue
        except OSError:
            break


def _record_after(run: Run, record: source_items.Record) -> source_items.Record:
    """The record with the entries of a run; all others stay as they are now."""
    after = record.copy()
    for key, (_, new) in run.items.items():
        if new is None:
            after.items.pop(key, None)
        else:
            after.items[key] = new
    for path, (_, new) in run.entries.items():
        here = after.files.get(path)
        others = {*here["owners"]} - {*run.items} if here else set()
        owners = sorted(others | {*(new["owners"] if new else ())})
        if not owners:
            after.files.pop(path, None)
        elif new:
            after.files[path] = {**(here or {}), **new, "owners": owners}
        elif here:
            after.files[path] = {**here, "owners": owners}
    if damage := source_items._damage(after.data()):
        raise Problem(f"this cannot be recorded, so nothing was changed: {damage}")
    if len(after.text()) > max(source_items.NEW_RECORD, len(record.text())):
        raise Problem(
            f"{source_items.RECORD} would get larger than 1 MB, which other scripts of this "
            "setup do not read. Nothing was changed"
        )
    return after


# --- Take back ------------------------------------------------------------------------


@dataclass
class Back:
    run: Run | None
    edited: list[str] = field(default_factory=list)  # since the update: a yes is needed
    closed: str = ""  # why it was only closed


def plan_back(root: Path, digest: str, command: Callable[..., str]) -> Back:
    """The run that brings back what was there before another one."""
    runs = all_runs(root)
    run = next((r for r in runs if r.digest == digest), None)
    if run is None:
        raise Problem(
            f"there is no update {quoted(digest, 40)} that was carried out here"
        )
    if run.back_of:
        raise Problem(
            "this took an update back. To have the update again, plan it again: "
            f"{command()}"
        )
    later = _later_back(run, runs)
    if later and later.step == DONE:
        raise Problem(f"this update was taken back already, on {later.when}")
    texts = folder_of(root) / "runs" / digest / "texts"
    if run.step == CLOSED:
        raise Problem(
            f"this update was stopped, and closed on {run.when}. A new plan goes on from "
            f"what is here now; what it replaced is in {texts}"
        )
    is_open = run.step == STARTED or later is not None
    run = read(root, digest) or run
    if not _wanted(run) <= run.texts.keys():
        why = f"{NOT_KEPT}. {_written(root, run)}" if is_open else NOT_KEPT
        return _closed(root, run, is_open, why)
    record = source_items.load(root)
    entries = _entries_stand(run, record)
    if entries == "other" or (entries == "before" and not is_open):
        return _closed(root, run, is_open, _moved_on(run, runs, texts, command))
    for path, (old, new) in run.entries.items():
        others = {*record.files.get(path, {}).get("owners", ())} - {*run.items}
        others -= {*run.others.get(path, ())}  # they had it before the update too
        hash_changed = old and new and old["sha256"] != new["sha256"]
        if others and (path in run.files or hash_changed):
            why = (
                f"{quoted(path)} also belongs to {', '.join(sorted(others))} now. The old "
                f"files are in {texts}"
            )
            return _closed(root, run, is_open, why)
    back = Run(
        root=run.root,
        words=[f"back: {line}" for line in run.words],
        steps=run.steps,
        agreed={
            key: {name: value for name, value in about.items() if name != "wrote"}
            for key, about in run.agreed.items()
            if "before" in about
        },
        back_of=run.digest,
    )
    edited = []
    for path, (old, new) in run.files.items():
        here, data = look(root, path)
        if same(here, old) and old:  # a folder can be left of one that was not there
            continue
        if here == ODD:
            raise Problem(
                f"{_what_is_there(root, path)}. {MOVE_IT}. What the update replaced is in "
                f"{texts}"
            )
        if not same(here, new) and not same(here, old):
            edited.append(path)
        back.files[path] = [here, old]
        if isinstance(here, dict):
            back.texts[here["bytes"]] = data
        if old:
            back.texts[old["bytes"]] = run.texts[old["bytes"]]
    for key, (old, _) in run.items.items():
        back.items[key] = [record.items.get(key), old]
    for path, (old, _) in run.entries.items():
        back.entries[path] = [entry_of(record, path, run.items), old]
    _check_way_free(root, back)
    back.edited = edited
    return Back(back, edited)


def _moved_on(
    run: Run, runs: list[Run], texts: Path, command: Callable[..., str]
) -> str:
    """Why the entries of a run are not those that it wrote."""
    later = [
        r
        for r in runs
        if r.number > run.number
        and not r.back_of
        and r.step == DONE
        and not _later_back(r, runs)
        and {*r.items} & {*run.items}
    ]
    if later:
        last = min(later, key=lambda r: r.number)
        return (
            f"the same items were updated again on {last.when}. Take that back first: "
            f"{command('--undo', last.digest)}"
        )
    return (
        "the record has another state of these items now, such as after they were removed, "
        f"or on another branch. The old files are in {texts}"
    )


def taken_back(root: Path) -> tuple[list[Run], list[Run]]:
    """The updates that can be taken back now, the last one first, and those that cannot
    because their items have another state here."""
    runs, record = all_runs(root), source_items.load(root)
    found: tuple[list[Run], list[Run]] = ([], [])
    for run in runs:
        if not run.back_of and run.step == DONE and not _later_back(run, runs):
            fits = _entries_stand(run, record) in ("after", "both")
            found[not fits].append(run)
    return found


def _closed(root: Path, run: Run, is_open: bool, why: str) -> Back:
    if not is_open:
        raise Problem(f"this update cannot be taken back: {why}")
    _mark(root, run, CLOSED)
    return Back(None, closed=why)
