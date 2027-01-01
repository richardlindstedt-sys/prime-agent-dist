"""The writer of updates: killed before every step, then finished or taken back."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parent
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

import source_items  # noqa: E402
import update_runs as runs  # noqa: E402


def COMMAND(*words: str) -> str:
    return " ".join(["update", *words])


FORM, OTHER = "kit/component:form", "kit/component:other"
STEPS = ("replace", "unlink", "rmdir", "mkdir", "fsync")
KILLED = 9


def about(commit: str) -> dict[str, object]:
    return {
        "location": "https://example.com/a/kit",
        "commit": commit * 40,
        "license": "MIT",
    }


def sha(text: str) -> str:
    return source_items.hash_of(text.encode())


class World:
    """A project whose files and record an update changes in every way there is."""

    def __init__(self, top: Path) -> None:
        self.root, self.cache = top / "app", top / "cache"
        self.root.mkdir(parents=True)
        os.environ["XDG_CACHE_HOME"] = str(self.cache)
        self.write("src/form.tsx", "old form\n")
        self.write("src/mine.tsx", "adapted here\n")
        self.write("src/gone/deep/old.tsx", "goes\n")
        self.write("src/run.sh.txt", "tool\n")
        self.write("src/user.ts", "never touched\n")
        (self.root / "src/run.sh.txt").chmod(0o600)
        files = {
            "src/form.tsx": ("old form\n", [FORM]),
            "src/mine.tsx": ("old mine\n", [FORM]),
            "src/gone/deep/old.tsx": ("goes\n", [FORM]),
            "src/run.sh.txt": ("tool\n", [FORM]),
            "src/shared.ts": ("shared\n", [FORM, OTHER]),
        }
        self.write("src/shared.ts", "shared\n")
        record = source_items.Record(
            {FORM: about("a"), OTHER: about("b")},
            {p: {"sha256": sha(t), "owners": o} for p, (t, o) in files.items()},
        )
        self.write(source_items.RECORD, f"{record.text()}\n")
        self.digest = runs.save(self.root, self.plan(record))

    def write(self, path: str, text: str) -> None:
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def plan(self, record: source_items.Record) -> runs.Run:
        run = runs.Run(root=os.path.realpath(self.root), words=["form of kit"])

        def file(path: str, text: str | None, executable: bool = False) -> None:
            here, data = runs.look(self.root, path)
            new = None
            if text is not None:
                mode = (0o755 if executable else 0o644) if here else None
                new = runs.state_of(text.encode(), 0o100 * executable)
                new["mode"] = mode
                run.texts[new["bytes"]] = text.encode()
            if isinstance(here, dict):
                run.texts[here["bytes"]] = data
            run.files[path] = [here, new]

        def entry(path: str, text: str | None) -> None:
            new = {"sha256": sha(text), "owners": [FORM]} if text else None
            run.entries[path] = [runs.entry_of(record, path, [FORM]), new]

        file("src/form.tsx", "new form\n")
        entry("src/form.tsx", "new form\n")
        entry("src/mine.tsx", "new mine\n")  # the answer was `mine`
        file("src/gone/deep/old.tsx", None)
        entry("src/gone/deep/old.tsx", None)
        file("src/run.sh.txt", "tool\n", executable=True)
        file("src/new/a.tsx", "first\n")
        entry("src/new/a.tsx", "first\n")
        file("src/new/deep/b.tsx", "second\n")
        entry("src/new/deep/b.tsx", "second\n")
        entry("src/shared.ts", None)
        run.items[FORM] = [record.items[FORM], about("c")]
        run.agreed = {FORM: {"wrote": {"src/form.tsx": [sha("new form\n")]}}}
        return run

    def tree(self) -> dict[str, tuple[bytes, int]]:
        found = {}
        for path in sorted(self.root.rglob("*")):
            name = path.relative_to(self.root).as_posix()
            if path.is_file():
                found[name] = (path.read_bytes(), path.stat().st_mode & 0o777)
            elif not any(path.iterdir()):
                found[f"{name}/"] = (b"", 0)
        found.pop(source_items.STAGE, None)  # the next one with the lock deletes it
        return found

    def texts(self) -> set[bytes]:
        kept = {f.read_bytes() for f in self.cache.rglob("runs/*/texts/*")}
        return kept | {data for data, _ in self.tree().values()}


def killed_at(step: int, work) -> bool:  # type: ignore[no-untyped-def]
    """Do some work in a process that dies before its n-th step, as with SIGKILL. Returns
    whether it died."""
    child = os.fork()
    if not child:
        count = 0

        def dying(name: str):  # type: ignore[no-untyped-def]
            real = getattr(os, name)

            def call(*args, **more):  # type: ignore[no-untyped-def]
                nonlocal count
                if count == step:
                    os._exit(KILLED)
                count += 1
                return real(*args, **more)

            return call

        for name in STEPS:
            setattr(os, name, dying(name))
        code = 0
        try:
            work()
        except source_items.Problem:
            code = 1
        except BaseException:  # noqa: BLE001
            code = 2
        finally:
            os._exit(code)
    code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    assert code in (0, 1, KILLED), f"step {step}: the work itself failed"
    return code == KILLED


class WriterTest(unittest.TestCase):
    def setUp(self) -> None:
        cache = mock.patch.dict(os.environ)
        cache.start()
        self.addCleanup(cache.stop)
        self.top = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.top, True)
        self.world = World(self.top / "world")
        self.root, self.digest = self.world.root, self.world.digest
        shutil.copytree(self.top / "world", self.top / "template", symlinks=True)
        self.before = self.world.tree()
        self.carry_out()
        self.after = self.world.tree()
        self.reset()

    def reset(self, name: str = "template") -> None:
        shutil.rmtree(self.top / "world")
        shutil.copytree(self.top / name, self.top / "world", symlinks=True)

    def keep(self, name: str) -> None:
        shutil.rmtree(self.top / name, True)
        shutil.copytree(self.top / "world", self.top / name, symlinks=True)

    def carry_out(self, digest: str = "") -> runs.Outcome:
        return runs.carry_out(self.root, digest or self.digest, COMMAND)

    def take_back(self, digest: str = "") -> runs.Back:
        back = runs.plan_back(self.root, digest or self.digest, COMMAND)
        if back.run:
            runs.carry_out(self.root, runs.save(self.root, back.run), COMMAND)
        return back

    def open_run(self) -> runs.Run | None:
        found = runs.unfinished(self.root)
        return found[0] if found else None

    def assert_settled(self, tree: dict[str, tuple[bytes, int]], why: str) -> None:
        self.assertFalse((self.root / source_items.STAGE).exists(), why)
        self.assertEqual(self.world.tree(), tree, why)
        self.assertIsNone(self.open_run(), why)

    def test_the_result_is_what_the_plan_says(self) -> None:
        names = {n for n in self.before if self.before[n] != self.after.get(n)}
        names |= self.after.keys() - self.before.keys()
        new = {"src/new/a.tsx", "src/new/deep/b.tsx"}
        old = {"src/form.tsx", "src/run.sh.txt", "src/gone/deep/old.tsx"}
        self.assertEqual(names, {*new, *old, source_items.RECORD})
        self.assertEqual(self.after["src/form.tsx"][0], b"new form\n")
        self.assertEqual(self.after["src/run.sh.txt"][1], 0o755)
        self.assertNotIn("src/gone/deep/old.tsx", self.after)
        record = json.loads(self.after[source_items.RECORD][0])
        self.assertEqual(record["items"][FORM]["commit"], "c" * 40)
        self.assertEqual(record["items"][OTHER]["commit"], "b" * 40)
        self.assertEqual(record["files"]["src/shared.ts"]["owners"], [OTHER])
        self.assertEqual(record["files"]["src/mine.tsx"]["sha256"], sha("new mine\n"))

    def test_a_kill_before_every_step_can_be_finished_or_taken_back(self) -> None:
        step, seen = 0, 0
        while True:
            self.reset()
            if not killed_at(step, self.carry_out):
                break
            self.keep("stopped")
            why = f"killed before step {step}"
            for path, (data, _) in self.world.tree().items():
                whole = (
                    self.before.get(path, (b"",))[0],
                    self.after.get(path, (b"",))[0],
                )
                self.assertIn(data, whole, why)
            for path, (data, _) in self.before.items():
                if path != source_items.RECORD:  # it goes back entry by entry
                    self.assertIn(data, self.world.texts(), why)
            seen += self.open_run() is not None

            self.carry_out()
            self.assert_settled(self.after, f"{why}, finished")
            self.assertTrue(self.carry_out().already, why)
            self.assert_settled(self.after, f"{why}, finished twice")

            self.reset("stopped")
            self.reset("stopped")
            if runs.all_runs(self.root):
                self.take_back()
            self.assert_settled(self.before, f"{why}, taken back")
            step += 1
        self.assertGreater(step, 15)
        self.assertGreater(seen, 10)

    def test_taking_back_can_be_killed_too(self) -> None:
        for first in (None, 14):  # a whole update and one that was stopped
            self.reset()
            self.carry_out() if first is None else killed_at(first, self.carry_out)
            self.keep("updated")
            step = 0
            while True:
                self.reset("updated")
                if not killed_at(step, self.take_back):
                    break
                self.keep("stopped")
                why = f"update stopped at {first}, back stopped at {step}"
                if (found := self.open_run()) and found.back_of:
                    self.carry_out(found.digest)
                    self.assert_settled(self.before, f"{why}, finished")
                    self.reset("stopped")
                if self.world.tree() != self.before or self.open_run():
                    self.take_back()
                self.assert_settled(self.before, f"{why}, taken back again")
                self.carry_out()
                self.assert_settled(self.after, f"{why}, then updated again")
                step += 1
            self.assertGreater(step, 15)

    def test_an_edit_after_a_stop_is_never_lost(self) -> None:
        edits = {  # of a file that was written, one that waits, a new one and a deleted one
            "src/form.tsx": "form of the user\n",
            "src/run.sh.txt": "tool of the user\n",
            "src/new/a.tsx": "first of the user\n",
            "src/gone/deep/old.tsx": "kept by the user\n",
        }
        step = 0
        while True:
            self.reset()
            if not killed_at(step, self.carry_out):
                break
            self.keep("stopped")
            for path, text in edits.items():
                self.reset("stopped")
                self.world.write(path, text)
                found, tree = self.open_run(), self.world.tree()
                why = f"killed before step {step}, then {path} was edited"
                if not found:
                    continue
                with self.assertRaises(source_items.Problem, msg=why):
                    self.carry_out()
                self.assertEqual(self.world.tree(), tree, why)
                back = self.take_back()
                self.assertEqual(back.edited, [path], why)
                self.assert_settled(self.before, f"{why}, taken back")
                self.assertIn(text.encode(), self.world.texts(), why)
            step += 1

    def test_an_edit_before_the_yes_stops_everything(self) -> None:
        for path in ("src/form.tsx", "src/new/deep/b.tsx", "src/gone/deep/old.tsx"):
            self.reset()
            self.world.write(path, "edited\n")
            tree = self.world.tree()
            with self.assertRaisesRegex(
                source_items.Problem, "changed since this plan"
            ):
                self.carry_out()
            self.assertEqual(self.world.tree(), tree)
            self.assertIsNone(self.open_run())

    def test_an_edit_between_two_writes_is_kept(self) -> None:
        real = runs._replace

        def edit(root, stage, path, run, command):  # type: ignore[no-untyped-def]
            if path == "src/new/deep/b.tsx":
                self.world.write(path, "of somebody\n")
            real(root, stage, path, run, command)

        with (
            mock.patch.object(runs, "_replace", edit),
            self.assertRaisesRegex(source_items.Problem, "changed just now"),
        ):
            self.carry_out()
        self.assertEqual(
            (self.root / "src/new/deep/b.tsx").read_text(), "of somebody\n"
        )
        record = source_items.load(self.root)
        self.assertEqual(record.items[FORM]["commit"], "a" * 40)
        back = self.take_back()
        self.assertEqual(back.edited, ["src/new/deep/b.tsx"])
        self.assert_settled(self.before, "taken back")
        self.assertIn(b"of somebody\n", self.world.texts())

    def test_a_stopped_update_stops_other_changes_of_the_record_only(self) -> None:
        killed_at(20, self.carry_out)
        record = source_items.load(self.root)
        with self.assertRaises(source_items.Problem) as caught:
            runs.check_finished(self.root, record, COMMAND)
        self.assertIn(f"update --apply {self.digest}", str(caught.exception))
        self.assertIn(f"update --undo {self.digest}", str(caught.exception))
        # On a branch where the item has another state, it is not named.
        other = source_items.Record({**record.items, FORM: about("d")}, record.files)
        runs.check_finished(self.root, other, COMMAND)
        self.world.write(source_items.RECORD, other.text())
        tree = self.world.tree()
        with self.assertRaisesRegex(source_items.Problem, "branch"):
            self.carry_out()
        self.assertEqual(self.world.tree(), tree)

    def test_a_missing_or_changed_text_closes_a_stopped_run(self) -> None:
        killed_at(20, self.carry_out)
        place = runs.folder_of(self.root) / "runs" / self.digest
        text = next((place / "texts").iterdir())
        text.write_bytes(b"something else")
        self.assertIsNone(self.open_run())
        tree = self.world.tree()
        lines = runs.close_damaged(self.root)
        self.assertEqual(len(lines), 1)
        self.assertIn("src/gone/deep/old.tsx", lines[0])
        self.assertEqual(runs.close_damaged(self.root), [])
        self.assertEqual(self.world.tree(), tree)

    def test_a_closed_run_says_why_and_where_its_texts_are(self) -> None:
        killed_at(20, self.carry_out)
        place = runs.folder_of(self.root) / "runs" / self.digest
        next((place / "texts").iterdir()).write_bytes(b"something else")
        back = runs.plan_back(self.root, self.digest, COMMAND)
        self.assertIsNone(back.run)
        self.assertIn("It had written: 'src/form.tsx', 'src/gone", back.closed)
        for _ in range(2):
            with self.assertRaisesRegex(source_items.Problem, "closed on") as caught:
                runs.plan_back(self.root, self.digest, COMMAND)
            self.assertIn(str(place / "texts"), str(caught.exception))

    def test_a_link_in_the_way_leaves_a_stopped_run_open(self) -> None:
        killed_at(20, self.carry_out)
        file = self.root / "src/form.tsx"
        text = file.read_bytes()
        file.unlink()
        file.symlink_to("user.ts")
        for _ in range(2):
            with self.assertRaisesRegex(source_items.Problem, "is a link"):
                runs.plan_back(self.root, self.digest, COMMAND)
        self.assertIsNotNone(self.open_run())
        file.unlink()
        file.write_bytes(text)
        self.take_back()
        self.assert_settled(self.before, "taken back")

    def test_a_link_in_place_of_a_folder_is_named(self) -> None:
        """Moving what the message names has to help."""
        self.carry_out()
        (self.root / "src").rename(self.root / "moved")
        (self.root / "src").symlink_to("moved")
        said = r"^'src', where '\S+' lies, is a link now\. Nothing was changed"
        with self.assertRaisesRegex(source_items.Problem, said):
            runs.plan_back(self.root, self.digest, COMMAND)
        (self.root / "src").unlink()
        (self.root / "moved").rename(self.root / "src")
        self.take_back()
        self.assert_settled(self.before, "taken back")

    def test_a_stopped_run_waits_for_its_own_branch(self) -> None:
        """Another branch can have the same items from somebody else."""
        for words in (("init", "-q", "-b", "one"), ("add", "-A")):
            source_items.git(self.root, *words)
        killed_at(20, self.carry_out)
        source_items.git(self.root, "symbolic-ref", "HEAD", "refs/heads/two")
        record = source_items.load(self.root)
        run = runs.all_runs(self.root)[0]
        for key, (_, new) in run.items.items():
            record.items[key] = new
        for path, (_, new) in run.entries.items():
            others = record.files.get(path, {"owners": []})["owners"]
            owners = sorted({*others, *(new["owners"] if new else ())} - {FORM})
            if new:
                record.files[path] = {**new, "owners": sorted({*owners, FORM})}
            elif owners:
                record.files[path]["owners"] = owners
            else:
                record.files.pop(path, None)
        old = (self.root / source_items.RECORD).read_bytes()
        self.world.write(source_items.RECORD, f"{record.text()}\n")
        runs.unfinished(self.root)
        self.assertEqual(runs.all_runs(self.root)[0].step, runs.STARTED)
        (self.root / source_items.RECORD).write_bytes(old)
        source_items.git(self.root, "symbolic-ref", "HEAD", "refs/heads/one")
        self.assertIsNotNone(self.open_run())

    def test_taking_back_what_had_not_begun_leaves_nothing(self) -> None:
        for step in range(12):
            self.reset()
            if not killed_at(step, self.carry_out):
                break
            if (self.root / source_items.STAGE).exists() and self.open_run():
                self.take_back()
                self.assertFalse((self.root / source_items.STAGE).exists(), step)

    def test_one_session_says_that_another_one_writes(self) -> None:
        killed_at(20, self.carry_out)
        record = source_items.load(self.root)
        with (
            source_items.locked(self.root),
            self.assertRaisesRegex(source_items.Problem, "another session writes"),
        ):
            runs.check_finished(self.root, record, COMMAND, locked=False)

    def test_what_a_stopped_undo_needs_is_kept(self) -> None:
        self.carry_out()
        back = runs.plan_back(self.root, self.digest, COMMAND).run
        digest = runs.save(self.root, back)
        killed_at(8, lambda: runs.carry_out(self.root, digest, COMMAND))
        place = runs.folder_of(self.root) / "runs" / self.digest
        mark = json.loads((place / "mark.json").read_text())
        mark["time"] -= 31 * 24 * 3600
        (place / "mark.json").write_text(json.dumps(mark))
        runs.tidy(self.root)
        self.assertTrue(place.is_dir())
        runs.carry_out(self.root, digest, COMMAND)
        self.assert_settled(self.before, "taken back")

    def test_a_clock_that_was_wrong_deletes_nothing(self) -> None:
        self.carry_out()
        place = runs.folder_of(self.root) / "runs" / self.digest
        mark = json.loads((place / "mark.json").read_text())
        (place / "mark.json").write_text(json.dumps({**mark, "time": 1000}))
        runs.tidy(self.root)
        self.assertTrue(place.is_dir())

    def test_a_changed_plan_is_refused(self) -> None:
        place = runs.folder_of(self.root) / "runs" / self.digest
        plan = json.loads((place / "plan.json").read_text())
        plan["files"]["src/user.ts"] = plan["files"]["src/form.tsx"]
        (place / "plan.json").write_text(json.dumps(plan))
        with self.assertRaisesRegex(source_items.Problem, "no plan"):
            self.carry_out()
        self.assertEqual(self.world.tree(), self.before)

    def test_what_came_later_is_taken_back_first(self) -> None:
        self.carry_out()
        record = source_items.load(self.root)
        second = runs.Run(root=os.path.realpath(self.root), words=["form again"])
        second.items[FORM] = [record.items[FORM], about("e")]
        digest = runs.save(self.root, second)
        self.carry_out(digest)
        tree = self.world.tree()
        with self.assertRaisesRegex(source_items.Problem, f"--undo {digest}"):
            self.take_back()
        self.assertEqual(self.world.tree(), tree)
        self.take_back(digest)
        self.take_back()
        self.assert_settled(self.before, "both taken back")
        with self.assertRaisesRegex(source_items.Problem, "taken back already"):
            self.take_back()

    def test_a_file_that_another_item_needs_now_stays(self) -> None:
        self.carry_out()
        record = source_items.load(self.root)
        record.files["src/new/a.tsx"]["owners"] = [FORM, OTHER]
        self.world.write(source_items.RECORD, record.text())
        tree = self.world.tree()
        with self.assertRaisesRegex(source_items.Problem, "also belongs to"):
            self.take_back()
        self.assertEqual(self.world.tree(), tree)

    def test_a_stop_between_two_folders_leaves_none(self) -> None:
        """The file is the only one of the update, so its folders are the last step."""
        path, text = "src/a/b/new.ts", b"new\n"
        before = self.world.tree()
        run = runs.Run(root=os.path.realpath(self.root), words=["form of kit"])
        new = {**runs.state_of(text, 0), "mode": None}
        run.texts[new["bytes"]] = text
        run.files[path] = [None, new]
        digest = runs.save(self.root, run)
        self.keep("planned")
        self.carry_out(digest)
        self.keep("updated")
        step = 0
        while True:
            self.reset("updated")
            if not killed_at(step, lambda: self.take_back(digest)):
                break
            if self.world.tree() != before or self.open_run():
                self.take_back(digest)
            self.assert_settled(before, f"killed before step {step}")
            step += 1
        self.assertGreater(step, 10)
        step = 0
        while True:  # the update itself, right after it made a folder
            self.reset("planned")
            if not killed_at(step, lambda: self.carry_out(digest)):
                break
            if self.world.tree() != before or self.open_run():
                self.take_back(digest)
            self.assert_settled(before, f"update killed before step {step}")
            step += 1
        self.assertGreater(step, 10)

    def test_a_file_that_another_item_had_before_goes_back(self) -> None:
        """It was deleted here, and the update wrote it for one more item."""
        path, text = "src/shared.ts", b"shared\n"
        record = source_items.load(self.root)
        record.files[path]["owners"] = [OTHER]
        self.world.write(source_items.RECORD, f"{record.text()}\n")
        (self.root / path).unlink()
        before = self.world.tree()
        run = runs.Run(root=os.path.realpath(self.root), words=["form of kit"])
        new = {**runs.state_of(text, 0), "mode": None}
        run.texts[new["bytes"]] = text
        run.files[path] = [None, new]
        entry = {**record.files[path], "owners": [FORM]}
        run.entries[path] = [runs.entry_of(record, path, [FORM]), entry]
        run.items[FORM] = [record.items[FORM], about("c")]
        run.others = runs.others_beside(record, run)
        self.assertEqual(run.others, {path: [OTHER]})
        digest = runs.save(self.root, run)
        self.carry_out(digest)
        owners = source_items.load(self.root).files[path]["owners"]
        self.assertEqual(sorted(owners), sorted([FORM, OTHER]))
        self.take_back(digest)
        self.assertEqual(self.world.tree(), before)

    def test_other_items_keep_what_they_got_meanwhile(self) -> None:
        self.carry_out()
        record = source_items.load(self.root)
        third = "kit/component:third"
        record.items[third] = about("f")
        record.files["src/third.ts"] = {"sha256": "0" * 64, "owners": [third]}
        self.world.write(source_items.RECORD, record.text())
        self.take_back()
        now = source_items.load(self.root)
        self.assertEqual(now.files.pop("src/third.ts")["owners"], [third])
        del now.items[third]
        old = json.loads(self.before[source_items.RECORD][0])
        self.assertEqual(now.data(), old)

    def test_no_link_is_followed(self) -> None:
        outside = self.top / "outside"
        outside.mkdir()
        (outside / "form.tsx").write_text("old form\n")
        for path in ("src/form.tsx", "src/new"):
            self.reset()
            place = self.root / path
            place.unlink(missing_ok=True)
            goal = outside / "form.tsx" if path.endswith("tsx") else outside
            place.symlink_to(goal)
            with self.assertRaises(source_items.Problem):
                self.carry_out()
            self.assertEqual([p.name for p in outside.iterdir()], ["form.tsx"])
            self.assertEqual((outside / "form.tsx").read_text(), "old form\n")

    def test_a_link_that_comes_while_an_update_writes(self) -> None:
        """Each write and each deletion looks at the way itself."""
        outside = self.top / "outside"
        made = outside / "__pycache__"
        made.mkdir(parents=True)
        for file in (outside / "old.py", made / "old.cpython-312.pyc"):
            file.write_text("of somebody else\n")
        (self.root / "src/link").symlink_to(outside)
        run = runs.read(self.root, self.digest)
        assert run
        run.files["src/link/deep/a.tsx"] = run.files["src/new/a.tsx"]
        with self.assertRaises(source_items.Problem):
            stage = self.root / source_items.STAGE
            runs._replace(self.root, stage, "src/link/deep/a.tsx", run, COMMAND)
        with self.assertRaises(source_items.Problem):
            runs._delete(self.root, "src/link/old.py")
        self.assertEqual(runs.look(self.root, "src/link/old.py")[0], runs.ODD)
        self.world.write("src/tool/old.py", "x = 1\n")
        (self.root / "src/tool/__pycache__").symlink_to(made)
        runs._delete(self.root, "src/tool/old.py")
        left = sorted(p.relative_to(outside).as_posix() for p in outside.rglob("*"))
        self.assertEqual(
            left, ["__pycache__", "__pycache__/old.cpython-312.pyc", "old.py"]
        )

    def test_a_file_where_a_folder_has_to_be(self) -> None:
        """Nothing is written before the way is free, and then the same command goes on."""
        killed_at(20, self.carry_out)
        self.assertIsNotNone(self.open_run())
        shutil.rmtree(self.root / "src/new", ignore_errors=True)
        self.world.write("src/new", "of the user\n")
        tree = self.world.tree()
        with self.assertRaisesRegex(source_items.Problem, "needs a folder there"):
            self.carry_out()
        self.assertEqual(self.world.tree(), tree)
        (self.root / "src/new").unlink()
        self.carry_out()
        self.world.write("src/gone", "of the user\n")
        tree = self.world.tree()
        with self.assertRaisesRegex(source_items.Problem, "needs a folder there"):
            runs.plan_back(self.root, self.digest, COMMAND)
        self.assertEqual(self.world.tree(), tree)
        (self.root / "src/gone").unlink()
        self.take_back()
        self.assert_settled(self.before, "taken back")

    def test_the_words_of_another_address_are_forgotten(self) -> None:
        """They would save the question when the record leads there again."""
        for where, ref in (("a", "x"), ("a", "y"), ("b", "z")):
            about = {"location": f"https://{where}.example", "asked": {"ref": ref}}
            runs.agree(self.root, {FORM: {**about, "folder": "", "wrote": {}}})
            words = [w["asked"]["ref"] for w in runs.agreed(self.root)[FORM]["also"]]
            self.assertEqual(words, {"x": ["x"], "y": ["y", "x"], "z": ["z"]}[ref])

    def test_the_folders_of_the_agent_stay(self) -> None:
        folder = self.root / source_items.SKILL_FOLDER / "forms/references"
        folder.mkdir(parents=True)
        runs._drop_folders(
            self.root, f"{source_items.SKILL_FOLDER}/forms/references/a.md"
        )
        self.assertEqual([*(self.root / source_items.SKILL_FOLDER).iterdir()], [])

    def test_the_same_update_again_after_it_was_taken_back(self) -> None:
        for _ in range(2):
            self.carry_out()
            self.take_back()
        self.assert_settled(self.before, "taken back twice")

    def test_what_git_took_back_already(self) -> None:
        names = [path for path in self.before if not path.endswith("/")]
        old = {path: (self.root / path).read_bytes() for path in names}
        self.carry_out()
        for path in ("src/new/a.tsx", "src/new/deep/b.tsx"):
            (self.root / path).unlink()
        for path, data in old.items():
            self.world.write(path, data.decode())
        tree = self.world.tree()
        with self.assertRaisesRegex(source_items.Problem, "another state of these"):
            runs.plan_back(self.root, self.digest, COMMAND)
        self.assertEqual(self.world.tree(), tree)

    def test_what_cannot_be_recorded_changes_nothing(self) -> None:
        run = runs.read(self.root, self.digest)
        assert run
        run.items[FORM][1] = {"location": "https://example.com/a/kit"}
        digest = runs.save(self.root, run)
        with self.assertRaisesRegex(source_items.Problem, "cannot be recorded"):
            self.carry_out(digest)
        self.assertEqual(self.world.tree(), self.before)
        self.assertEqual(runs.all_runs(self.root), [])

    def test_the_plan_of_another_checkout_is_none(self) -> None:
        other = self.top / "world/second"
        shutil.copytree(self.root, other, symlinks=True)
        there = runs.make_folder(other) / "runs" / self.digest
        shutil.copytree(runs.folder_of(self.root) / "runs" / self.digest, there)
        self.assertIsNone(runs.read(other, self.digest))

    def test_two_checkouts_have_their_own_runs(self) -> None:
        killed_at(20, self.carry_out)
        other = self.top / "world/second"
        shutil.copytree(self.root, other, symlinks=True)
        self.assertIsNone(runs.unfinished(other))
        with self.assertRaisesRegex(source_items.Problem, "no plan"):
            runs.carry_out(other, self.digest, COMMAND)

    def test_only_the_user_can_read_what_is_kept(self) -> None:
        for path in [runs.folder_of(self.root), *runs.folder_of(self.root).rglob("*")]:
            if ".git" not in path.parts:
                self.assertEqual(path.stat().st_mode & 0o077, 0, path)

    def test_a_cache_inside_the_project_is_refused(self) -> None:
        with (
            mock.patch.dict(os.environ, XDG_CACHE_HOME=str(self.root / ".cache")),
            self.assertRaisesRegex(source_items.Problem, "inside the project"),
        ):
            runs.folder_of(self.root)

    def test_what_is_older_than_a_month_goes_but_no_stopped_run(self) -> None:
        self.carry_out()
        place = runs.folder_of(self.root) / "runs" / self.digest
        mark = json.loads((place / "mark.json").read_text())
        runs.tidy(self.root)
        self.assertTrue(place.is_dir())
        for step, stays in ((runs.STARTED, True), (runs.DONE, False)):
            old = {**mark, "step": step, "time": mark["time"] - 31 * 24 * 3600}
            (place / "mark.json").write_text(json.dumps(old))
            runs.tidy(self.root)
            self.assertEqual(place.is_dir(), stays)

    def test_a_stopped_run_that_lost_its_plan_is_kept(self) -> None:
        """Its texts are the only copy of what it replaced."""
        killed_at(20, self.carry_out)
        place = runs.folder_of(self.root) / "runs" / self.digest
        mark = json.loads((place / "mark.json").read_text())
        mark["time"] -= 31 * 24 * 3600
        (place / "mark.json").write_text(json.dumps(mark))
        (place / "plan.json").write_text("{}")
        runs.tidy(self.root)
        self.assertTrue(place.is_dir())


if __name__ == "__main__":
    unittest.main()
