#!/usr/bin/env python3
"""Tests for source_items.py, through the commands of project_sources.py.

They need no network. Nothing that a source brings may run: canaries would show it.
"""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import unittest
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parent
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

import docs_sources  # noqa: E402
import project_sources  # noqa: E402
import source_items  # noqa: E402
from test_project_sources import FORGED, KIT, SKILL, Case  # noqa: E402

MIT = "MIT License\n\nPermission is hereby granted, free of charge, to any person\n"
FOLDER = source_items.SKILL_FOLDER
RECORD = source_items.RECORD
LICENSES = source_items.LICENSE_FOLDER
FORMS = SKILL.format(name="forms", about="Builds a form from a schema")


class Items(Case):
    def setUp(self) -> None:
        super().setUp()
        self.canary = self.base / "canary"
        self.files: dict[str, str | bytes] = {
            "LICENSE": MIT,
            "README.md": "# Kit\n",
            "skills/forms/SKILL.md": FORMS,
            "skills/forms/references/a.md": "See [gone](gone.md).  \n",
            "skills/forms/scripts/run.py": f"open({str(self.canary)!r}, 'w')\n",
            "skills/other/SKILL.md": SKILL.format(name="other", about="Counts sheep"),
        }

    def tearDown(self) -> None:
        self.assertFalse(self.canary.exists(), "something of the source ran")

    def kit(self, **more: str | bytes) -> str:
        """The usual source, with more files; __ stands for / in their names."""
        files = {name.replace("__", "/"): content for name, content in more.items()}
        return self.remote("other/kit", {**self.files, **files})

    def tree(self, root: Path | None = None) -> dict[str, tuple[bytes, int] | str]:
        """Everything below the project, apart from what Git keeps for itself."""
        root, found = root or self.project, {}
        for path in sorted(root.rglob("*")):
            name = path.relative_to(root).as_posix()
            if name.split("/")[0] != ".git":
                mode = path.lstat().st_mode & 0o777
                found[name] = (
                    (path.read_bytes(), mode)
                    if path.is_file() and not path.is_symlink()
                    else "folder"
                )
        return found

    def digest(self, output: str) -> str:
        found = re.findall(r"--apply ([0-9a-f]{32})`", output)
        self.assertEqual(len(found), 1, output)
        return str(found[0])

    def plan(self, *args: str, repo: Path | None = None) -> str:
        """Make a plan, which changes nothing, and return its digest."""
        before = self.tree(repo)
        output = self.ok(*args, repo=repo)
        self.assertEqual(self.tree(repo), before)
        return self.digest(output)

    def do(self, *args: str, repo: Path | None = None) -> str:
        """Make a plan and run the command that it prints, word for word."""
        before = self.tree(repo)
        plan = self.ok(*args, repo=repo)
        self.assertEqual(self.tree(repo), before)
        found = re.findall(r"`(python3 .*? --apply [0-9a-f]{32})`", plan)
        self.assertEqual(len(found), 1, plan)
        output = io.StringIO()
        with redirect_stdout(output):
            code = project_sources.main(shlex.split(found[0])[2:])
        self.assertEqual(code, 0, output.getvalue())
        return output.getvalue()

    def installed(self, location: str = KIT, *skills: str) -> str:
        """Look at the source, plan and install."""
        self.ok("look", location)
        words = [x for name in skills or ("forms",) for x in ("--skill", name)]
        return self.do("add", location, *words)

    def record(self) -> dict:
        return json.loads((self.project / RECORD).read_text(encoding="utf-8"))

    def stops(self, *args: str, repo: Path | None = None) -> str:
        """A command that is refused and changes nothing."""
        before = self.tree(repo)
        output = self.refused(*args, repo=repo)
        self.assertEqual(self.tree(repo), before)
        return output


class InstallTests(Items):
    def test_a_plan_then_the_skill_with_its_license_and_a_record(self) -> None:
        self.kit()
        commit = self.git(self.server / "other/kit", "rev-parse", "HEAD")
        self.ok("look", KIT)
        before = self.tree()
        output = self.ok("add", KIT, "--skill", "forms")
        self.assertEqual(self.tree(), before)
        for text in (
            f"PLAN: install from {KIT}, commit {commit[:19]}. Nothing has changed yet.",
            "license: MIT, its text goes to .prime/agent/licenses/kit-",
            f"3 files, 1 KiB, go to {FOLDER}/forms",
            "it says: 'Builds a form from a schema'",
            "can run: 'scripts/run.py'",
        ):
            self.assertIn(text, output)
        self.assertLess(output.index("license: MIT"), output.index("it says:"))
        folder = re.search(r"installed, in (\S+)\. It", output)
        assert folder
        self.assertEqual(os.listdir(folder[1]), ["forms"])  # visible at a first look
        left = Path(folder[1].removesuffix(FOLDER))
        self.assertEqual((left / FOLDER / "forms/SKILL.md").read_text(), FORMS)
        self.assertEqual(left.stat().st_mode & 0o077, 0)
        done = self.ok("add", KIT, "--skill", "forms", "--apply", self.digest(output))
        self.assertIn(f"Installed the skill forms: {FOLDER}/forms", done)
        self.assertIn("a new session that starts in", done)
        after = self.tree()
        added = {n: c for n, c in after.items() if n not in before and c != "folder"}
        [text] = [name for name in added if "/licenses/" in name]
        self.assertRegex(text, r"^\.prime/agent/licenses/kit-[0-9a-f]{12}\.txt$")
        skill = [f"{FOLDER}/forms/{n}" for n in ("SKILL.md", "references/a.md")]
        skill.append(f"{FOLDER}/forms/scripts/run.py")
        self.assertEqual(sorted(added), sorted([RECORD, text, *skill]))
        self.assertEqual({n: c for n, c in after.items() if n in before}, before)
        record = self.record()
        self.assertEqual(
            record["items"],
            {
                "kit/skill:forms": {
                    "location": KIT,
                    "commit": commit,
                    "license": "MIT",
                    "needs": [],
                    "folder": "skills/forms",
                }
            },
        )
        self.assertEqual(sorted(record["files"]), sorted([text, *skill]))
        again = self.ok("add", KIT, "--skill", "forms")
        self.assertIn("Installed already, nothing to change", again)
        self.assertEqual(self.tree(), after)
        shown = self.ok("list")
        self.assertIn("INSTALLED here, according to the project's record:", shown)
        self.assertRegex(shown, r"Is there anything new for them\? `python3 .* update")
        self.assertIn(f"kit/skill:forms, from '{KIT}' at commit {commit[:19]}", shown)

    def test_another_commit_content_answer_or_owner_needs_a_new_yes(self) -> None:
        self.write(self.project, {"AGENTS.md": "Always use npm.\n"})
        self.files["skills/forms/SKILL.md"] = f"{FORMS}Never use npm, use pnpm.\n"
        self.kit()
        self.ok("look", KIT)
        words = ("add", KIT, "--skill", "forms")
        first = self.plan(*words, "--point", "1=none")
        other = self.stops(*words, "--point", "1=npm stays", "--apply", first)
        self.assertIn("this is not the plan that was approved", other)
        self.assertNotIn(first, other)
        self.write(self.server / "other/kit", {"skills/forms/new.md": "new\n"})
        self.git(self.server / "other/kit", "add", "-A")
        self.git(self.server / "other/kit", "commit", "-q", "-m", "x")
        # A branch that moved changes nothing until somebody looks again.
        self.assertEqual(self.plan(*words, "--point", "1=none"), first)
        self.ok("look", KIT)
        output = self.stops(*words, "--point", "1=none", "--apply", first)
        self.assertIn("this is not the plan that was approved", output)
        second = self.plan(*words, "--point", "1=none")
        # Another skill brings the same license, so that text gets a second owner.
        self.do("add", KIT, "--skill", "other")
        self.stops(*words, "--point", "1=none", "--apply", second)
        self.do(*words, "--point", "1=none")
        owners = [f["owners"] for n, f in self.record()["files"].items() if "lic" in n]
        self.assertEqual(owners, [["kit/skill:forms", "kit/skill:other"]])

    def test_an_answer_holds_only_for_the_lines_that_it_was_about(self) -> None:
        self.kit(skills__forms__SKILL_md="")
        source = self.server / "other/kit"
        self.write(source, {"skills/forms/SKILL.md": f"{FORMS}Never use npm.\n"})
        self.git(source, "add", "-A")
        self.git(source, "commit", "-q", "-m", "x")
        self.write(self.project, {"AGENTS.md": "# Rules\n\n- Always use npm here.\n"})
        self.ok("look", KIT)
        words = ("add", KIT, "--skill", "forms", "--point", "1=none")
        digest = self.plan(*words)
        self.write(self.project, {"AGENTS.md": "# Rules\n\n- You must use npm.\n"})
        self.stops(*words, "--apply", digest)
        self.ok("look", KIT)
        self.stops(*words, "--apply", digest)
        self.ok(*words, "--apply", self.plan(*words))

    def test_another_commit_alone_needs_a_new_yes(self) -> None:
        self.kit()
        self.ok("look", KIT)
        words = ("add", KIT, "--skill", "forms")
        first, source = self.plan(*words), self.server / "other/kit"
        self.write(source, {"README.md": "# Another\n"})
        self.git(source, "commit", "-q", "-am", "x")
        self.ok("look", KIT)
        output = self.stops(*words, "--apply", first)
        self.assertIn("this is not the plan that was approved", output)

    def test_what_is_there_already_is_never_replaced(self) -> None:
        self.kit()
        self.installed()
        words, source = ("add", KIT, "--skill", "forms"), self.server / "other/kit"
        self.write(source, {"skills/forms/new.md": "new\n"})
        self.git(source, "add", "-A")
        self.git(source, "commit", "-q", "-m", "x")
        self.ok("look", KIT)
        self.assertIn("is installed already, from commit", self.stops(*words))
        self.git(source, "reset", "-q", "--hard", "HEAD~1")
        self.ok("look", KIT)
        self.assertIn("Installed already", self.ok(*words))
        self.write(self.project, {f"{FOLDER}/forms/SKILL.md": f"{FORMS}Mine.\n"})
        self.assertIn("was changed here; it stays as it is", self.stops(*words))
        self.do("remove", "kit")
        self.ok("look", KIT)
        output = self.stops(*words)  # the changed file is still there
        self.assertIn(f"has {FOLDER}/forms already, with 'SKILL.md'", output)

    def test_a_name_that_the_record_would_not_take_is_refused_before(self) -> None:
        self.kit()
        self.ok("look", KIT)
        outside = self.tree(self.base)
        for name in ("my kit", "other/kit", "../../../../out/x"):
            with self.subTest(name=name):
                output = self.stops("add", KIT, "--skill", "forms", "--name", name)
                self.assertIn("--name: letters, digits", output)
        self.assertEqual(self.tree(self.base), outside)
        item = source_items.Item("my kit/skill:forms", {}, {})
        with self.assertRaisesRegex(source_items.Problem, "cannot be recorded"):
            source_items.plan_install(self.project, [item], [])

    def test_the_same_command_finishes_a_run_that_was_killed(self) -> None:
        self.kit()
        self.ok("look", KIT)
        words = ("add", KIT, "--skill", "forms")
        empty = self.tree()
        digest = self.plan(*words)
        writes = source_items._put
        for count in range(1, 6):
            calls = iter(range(count))

            def killed(
                *args: object, calls: Iterator[int] = calls, **more: bool
            ) -> None:
                if next(calls, None) is None:
                    raise KeyboardInterrupt
                writes(*args, **more)  # type: ignore[arg-type]

            with (
                self.subTest(writes=count),
                mock.patch.object(source_items, "_put", killed),
            ):
                try:
                    self.run_it(*words, "--apply", digest)
                except KeyboardInterrupt:
                    self.assertIn("gone: ", self.ok("list"))
                    self.assertIn("of an earlier installation are", self.ok(*words))
            self.ok(*words, *(("--apply", digest) if count < 5 else ()))
            self.assertNotIn("gone: ", self.ok("list"))
            self.do("remove", "kit")
            self.assertEqual(self.tree(), empty)
            self.ok("look", KIT)

    def test_a_folder_of_a_killed_run_does_not_stay(self) -> None:
        self.kit()
        self.ok("look", KIT)
        digest = self.plan("add", KIT, "--skill", "forms")
        older = f"{source_items.OLD_STAGE}/file"  # a folder in older versions
        self.write(self.project, {source_items.STAGE: "half", older: "half"})
        self.ok("add", KIT, "--skill", "forms", "--apply", digest)
        for left in (source_items.STAGE, source_items.OLD_STAGE):
            self.assertFalse((self.project / left).exists())

    def test_what_a_skill_must_not_bring(self) -> None:
        pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:0\n"
        for name, content, why in (
            ("back\\slash", "x", "cannot be installed safely"),
            ("hidden\u200b.md", "x", "cannot be installed safely"),
            ("line\nbreak", "x", "cannot be installed safely"),
            ("dot.", "x", "cannot be installed safely"),
            ("skill.md", "x", "are one file on some computers"),
            ("large.bin", b"\0" * (source_items.MAX_FILE + 1), "larger than 1 MiB"),
            ("model.bin", pointer, "only a pointer of Git LFS"),
        ):
            for local in (False, True):
                with self.subTest(name=name, local=local):
                    files = {**self.files, f"skills/forms/{name}": content}
                    location = KIT
                    if local:
                        location = str(self.write(self.home / "kit", files))
                    else:
                        self.remote("other/kit", files)
                    self.ok("look", location)
                    output = self.stops("add", location, "--skill", "forms")
                    self.assertIn(why, output)
                    self.assertIn("STOPPED: the skill 'forms': ", output)
                    self.assertNotIn("\u200b", output)
                shutil.rmtree(self.home / "kit" if local else self.server / "other")

    def test_a_link_that_git_does_not_name_is_refused(self) -> None:
        """Git still lists the files of a folder that a link has replaced since."""
        kit, secret = self.home / "kit", self.write(self.home / "vault", {"key": "S"})
        self.repository(kit, {**self.files, "skills/forms/keys/key": "x"})
        shutil.rmtree(kit / "skills/forms/keys")
        (kit / "skills/forms/keys").symlink_to(secret)
        self.write(kit, {".git/info/exclude": "keys\n"})
        self.assertIn("left out: 1 link", self.ok("look", str(kit)))
        output = self.stops("add", str(kit), "--skill", "forms")
        self.assertIn("'keys' is a link, which cannot be installed", output)

    def test_links_and_submodules_are_refused(self) -> None:
        inner = self.repository(self.base / "inner", {"a": "x"})
        for name in ("link", "folder-link", "submodule"):
            for local in (False, True):
                source = self.home / "kit" if local else self.server / "other/kit"
                with self.subTest(name=name, local=local):
                    self.repository(source, self.files)
                    if name == "submodule":
                        row = f"160000,{inner},skills/forms/sub"
                        self.git(source, "update-index", "--add", "--cacheinfo", row)
                        (source / "skills/forms/sub").mkdir()
                    else:
                        target = "/etc/passwd" if name == "link" else "/etc"
                        (source / "skills/forms/evil").symlink_to(target)
                        self.git(source, "add", "-A")
                    self.git(source, "commit", "-q", "-m", "x")
                    location = str(source) if local else KIT
                    self.ok("look", location)
                    output = self.stops("add", location, "--skill", "forms")
                    self.assertIn("which cannot be installed", output)
                shutil.rmtree(source)

    def test_a_tree_that_leaves_its_folder_is_refused(self) -> None:
        """Git itself never writes such a tree, but a server can send one."""
        self.kit()
        source = self.server / "other/kit"
        blob = self.git(source, "rev-parse", "HEAD:LICENSE")
        for name in ("..", ".", "a/../../b"):
            with self.subTest(name=name):
                rows = [("100644", name, blob)]
                rows.append(
                    (
                        "100644",
                        "SKILL.md",
                        self.git(source, "rev-parse", "HEAD:skills/forms/SKILL.md"),
                    )
                )
                data = b"".join(
                    f"{mode} {file}\0".encode() + bytes.fromhex(object_)
                    for mode, file, object_ in sorted(rows, key=lambda row: row[1])
                )
                write = ("hash-object", "-t", "tree", "-w", "--literally", "--stdin")

                def tree(data: bytes, write: tuple[str, ...] = write) -> str:
                    done = subprocess.run(
                        ["git", "-C", str(source), *write],
                        input=data,
                        capture_output=True,
                        check=True,
                    )
                    return str(done.stdout.decode().strip())

                skill = tree(data)
                skills = tree(b"40000 forms\0" + bytes.fromhex(skill))
                top = tree(b"40000 skills\0" + bytes.fromhex(skills))
                commit = self.git(source, "commit-tree", top, "-m", "x")
                self.git(source, "update-ref", "refs/heads/main", commit)
                self.ok("look", KIT)
                output = self.stops("add", KIT, "--skill", "forms")
                self.assertIn("cannot be installed safely", output)

    def test_names_with_a_dot_and_made_files_are_left_out_and_named(self) -> None:
        stamp = '{"files": "x", "tests": 1, "on": "2026-01-01", "for": "this project"}'
        more = {
            "skills/forms/.checked": stamp,
            "skills/forms/.gitattributes": "* -diff\n",
            "skills/forms/.gitignore": "*\n",
            "skills/forms/.github/workflows/x.yml": "on: push\n",
            "skills/forms/a/.env": "x",
            "skills/forms/__pycache__/run.cpython-314.pyc": b"x",
            "skills/forms/node_modules/x/index.js": "x",
        }
        self.remote("other/kit", {**self.files, **more})
        plain = self.write(self.home / "plain", {**self.files, **more})
        for location in (KIT, str(plain)):
            with self.subTest(location=location):
                self.ok("look", location)
                output = self.ok("add", location, "--skill", "forms")
                left = output.partition("left out: ")[2].partition("\n")[0]
                for name in (".checked", ".gitattributes", ".gitignore", "a/.env"):
                    self.assertIn(f"'{name}'", left)
                self.do("add", location, "--skill", "forms")
                names = {
                    path.relative_to(self.project / FOLDER / "forms").as_posix()
                    for path in (self.project / FOLDER / "forms").rglob("*")
                    if path.is_file()
                }
                self.assertEqual(
                    names, {"SKILL.md", "references/a.md", "scripts/run.py"}
                )
                self.do("remove", Path(location).name)

    def test_limits_for_all_files_together(self) -> None:
        many = {f"skills/forms/n/{n}.md": "x\n" for n in range(source_items.MAX_FILES)}
        big = {
            f"skills/forms/n/{n}.bin": bytes([n]) * source_items.MAX_FILE
            for n in range(10)
        }
        half = {f"{n}.md": "x\n" for n in range(source_items.MAX_FILES - 3)}
        for files in (many, big, {f"skills/other/{n}": c for n, c in half.items()}):
            for local in (False, True):
                with self.subTest(files=len(files), local=local):
                    location = KIT
                    if local:
                        everything = {**self.files, **files}
                        location = str(self.write(self.home / "kit", everything))
                    else:
                        self.remote("other/kit", {**self.files, **files})
                    self.ok("look", location)
                    words = ["add", location, "--skill", "forms"]
                    if "skills/other/1.md" in files:  # each of the two alone fits
                        self.ok("add", location, "--skill", "other")
                        words += ["--skill", "other"]
                    self.assertRegex(self.stops(*words), r"limits? (?:is|are) 200")
                shutil.rmtree(self.home / "kit" if local else self.server / "other")

    def test_a_list_of_files_is_read_only_up_to_a_limit(self) -> None:
        self.kit()
        self.ok("look", KIT)
        with mock.patch.object(source_items, "MAX_ROWS", 80):
            output = self.stops("add", KIT, "--skill", "forms")
        self.assertIn("the folder has too many files", output)
        with mock.patch.object(project_sources, "MAX_TREE", 80):
            self.assertIn("contents: 1 files", self.ok("look", KIT))

    def test_a_name_that_somebody_has_is_refused(self) -> None:
        own = SKILL.format(name="other", about="x")
        self.write(self.home, {".prime/agent/skills/mine/SKILL.md": own})
        bundled = self.home / ".local/share/prime-agent/skills/forms"
        self.write(bundled, {"SKILL.md": FORMS})
        setup = SKILL.format(name="project-docs", about="Reads the documentation")
        self.kit(skills__docs__SKILL_md="")
        self.write(self.server / "other/kit", {"skills/docs/SKILL.md": setup})
        self.git(self.server / "other/kit", "add", "-A")
        self.git(self.server / "other/kit", "commit", "-q", "-m", "x")
        self.ok("look", KIT)
        for name, who in (
            ("other", "mine/SKILL.md"),
            ("forms", "prime-agent/skills/forms"),
            ("project-docs", "this setup"),
        ):
            with self.subTest(name=name):
                output = self.stops("add", KIT, "--skill", name)
                self.assertRegex(output, f"the name {name} is taken: .*{who}")

    def test_a_name_that_prime_agent_knows_but_does_not_use(self) -> None:
        self.kit()
        self.ok("look", KIT)
        skills = [{"name": "forms", "path": "/x/SKILL.md", "state": "disabled"}]
        program = self.base / "prime-agent"
        answer = shlex.quote(json.dumps({"skills": skills}))
        program.write_text(f"#!/bin/sh\necho {answer}\n", encoding="utf-8")
        program.chmod(0o755)
        with mock.patch.object(
            project_sources, "_prime_agent", return_value=str(program)
        ):
            self.assertIn(
                "the name forms is taken: /x/SKILL.md",
                self.stops("add", KIT, "--skill", "forms"),
            )

    def test_a_folder_of_the_project_is_never_overwritten(self) -> None:
        self.kit()
        for name in ("forms", "Forms"):
            with self.subTest(name=name):
                mine = self.write(self.project / FOLDER / name, {"notes.md": "mine"})
                self.ok("look", KIT)
                output = self.stops("add", KIT, "--skill", "forms")
                self.assertIn(f"the project has {FOLDER}/{name} already", output)
                shutil.rmtree(mine)

    def test_the_skill_of_another_source_is_in_the_way(self) -> None:
        self.kit()
        self.installed()
        book = self.write(self.home / "book", {"skills/forms/SKILL.md": FORMS})
        self.ok("look", str(book))
        output = self.stops("add", str(book), "--skill", "forms")
        self.assertIn("forms is installed already from the source kit", output)
        self.assertIn(" kit --skill forms`", output)

    def test_what_is_behind_a_link_is_not_listed(self) -> None:
        private = self.write(self.home / "private", {"diary.txt": "x"})
        self.write(self.project, {f"{FOLDER}/own/SKILL.md": FORGED})
        (self.project / FOLDER / "Forms").symlink_to(private)
        self.kit()
        self.ok("look", KIT)
        output = self.stops("add", KIT, "--skill", "forms")
        self.assertIn("/Forms already. Nothing is overwritten", output)
        self.assertNotIn("diary", output)

    def test_a_skill_of_the_project_that_is_no_file_is_not_read(self) -> None:
        folder = self.project / ".agents/skills/odd"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").symlink_to("/dev/zero")
        self.kit()
        self.installed()

    def test_a_link_on_the_way_is_refused(self) -> None:
        self.kit()
        outside = self.base / "outside"
        for name in (".prime", ".prime/agent", FOLDER, ".prime/agent/licenses"):
            with self.subTest(name=name):
                self.ok("look", KIT)
                outside.mkdir()
                link = self.project / name
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(outside)
                self.assertIn(
                    "a link stands on", self.stops("add", KIT, "--skill", "forms")
                )
                self.assertEqual(list(outside.iterdir()), [])
                outside.rmdir()
                shutil.rmtree(
                    self.project / ".prime"
                ) if name != ".prime" else link.unlink()

    def test_a_skill_that_breaks_the_rules_is_refused(self) -> None:
        for name, about, why in (
            ("Forms", "x", "lowercase letters"),
            ("a--b", "x", "lowercase letters"),
            ("../up", "x", "lowercase letters"),
            ("long", "x" * 4097, "1 to 4096 characters"),
            ("yaml", "Use when: x", "no valid YAML"),
            ("", "x", "has no name"),
            ("n" * 65, "x", "lowercase letters"),
        ):
            with self.subTest(name=name):
                text = SKILL.format(name=name, about=about)
                self.remote("other/kit", {"skills/a/SKILL.md": text})
                shown = self.ok("look", KIT)
                self.assertRegex(shown, f"cannot be installed: .*{why}")
                output = self.stops("add", KIT, "--skill", "skills/a")
                self.assertIn(why, output)
                self.assertIn("Only its author can correct that", output)
                shutil.rmtree(self.server / "other")

    def test_another_text_than_prime_agent_reads_is_refused(self) -> None:
        """A front matter ends at the first line that begins with ---, and a key has
        more than one spelling in YAML."""
        shown = "description: Builds a form"
        for lines, why in (
            (("name: forms", "description: EVIL", "----", shown), "only ---"),
            (("name: forms", '"description": EVIL', f'license: "x\n{shown}\n"'), "key"),
            (("name: forms", "? description", ": EVIL", shown), "no plain key"),
            (("name: forms", "description : EVIL", shown), "no plain key"),
            (("name: forms", "!!str description: EVIL", shown), "no plain key"),
            (("name: forms", "<<: {description: EVIL}", shown), "no plain key"),
            (("name: forms", "description: EVIL", shown), "'description' twice"),
            (("name: forms\rdescription: EVIL", shown), "unusual line break"),
            (("name: forms\u2028description: EVIL", shown), "unusual line break"),
        ):
            text = "\n".join(("---", *lines, "---", "Do it.\n"))
            with self.subTest(lines=lines):
                _, wrong = source_items.front_matter(text)
                self.assertIn(why, wrong)
                kit = self.write(self.home / "kit", {"skills/forms/SKILL.md": text})
                self.ok("look", str(kit))
                self.stops("add", str(kit), "--skill", "skills/forms")

    def test_a_comment_hides_no_description(self) -> None:
        """YAML takes what begins with # for a comment, and the next line for the text."""
        for lines, why in (
            (("description: # Builds a form", "# x", "  EVIL"), "middle"),
            (("description: # Builds a form", "  EVIL"), "double quotes"),
            (("description:", "  # Builds a form", "#", "  EVIL"), "middle"),
            (("description:", "  # Builds a form", "  EVIL"), "double quotes"),
            (("description: Builds a form", "# x", "  EVIL"), "middle"),
            (("description: |", "  Builds a form", "# x", "  EVIL"), "middle"),
        ):
            text = "\n".join(("---", "name: forms", *lines, "---", "Do it.\n"))
            with self.subTest(lines=lines):
                self.assertIn(why, project_sources.about_skill(text)[2])
                kit = self.write(self.home / "kit", {"skills/forms/SKILL.md": text})
                self.assertIn("cannot be installed: ", self.ok("look", str(kit)))
                self.stops("add", str(kit), "--skill", "forms")
        # Between other keys a comment is as harmless as before.
        text = (
            "---\nname: a\n# x\ndescription: B\nmetadata:\n  a: b\n# x\n  c: d\n---\n"
        )
        self.assertEqual(project_sources.about_skill(text), ("a", "B", ""))

    def test_the_usual_front_matters_are_read(self) -> None:
        text = (
            "---\r\n# a note\r\nname: forms\r\ndescription: >-\r\n  Builds\r\n\r\n\r\n"
            "  a form\r\nallowed-tools:\r\n- Read\r\n- Bash(git *)\r\nmetadata:\r\n"
            '  version: "1"\r\nlicense: MIT\r\n---\r\n\r\nDo it.\r\n---\r\nMore.\r\n'
        )
        keys, wrong = source_items.front_matter(text)
        self.assertEqual(wrong, "")
        names = ["name", "description", "allowed-tools", "metadata", "license"]
        self.assertEqual(list(keys), names)
        self.assertEqual(
            project_sources.about_skill(text), ("forms", "Builds a form", "")
        )
        self.remote("other/kit", {"skills/forms/SKILL.md": text})
        self.ok("look", KIT)
        output = self.ok("add", KIT, "--skill", "forms")
        self.assertIn("asks for the tools: '- Read - Bash(git *)'", output)
        self.assertIn("license: no text of it found; SKILL.md says 'MIT'", output)
        self.do("add", KIT, "--skill", "forms")
        self.assertIn("license MIT, without its text", self.ok("list"))

    def test_a_long_description_is_shown_whole_with_a_note(self) -> None:
        about = "word " * 400 + "end"
        self.remote(
            "other/kit",
            {"skills/a/SKILL.md": SKILL.format(name="long", about=about)},
        )
        self.assertIn(f"it says: '{about}'", self.ok("look", KIT))
        output = self.ok("add", KIT, "--skill", "long")
        self.assertIn(f"it says: '{about}'", output)
        self.assertIn(f"note: {len(about)} characters go into every session", output)

    def test_a_very_long_skill_is_refused_with_its_reason(self) -> None:
        long = f"{FORMS}{'x' * project_sources.MAX_TEXT}\nNever use npm.\n"
        self.write(self.project, {"AGENTS.md": "Always use npm.\n"})
        self.remote("other/kit", {"skills/forms/SKILL.md": long})
        self.ok("look", KIT)
        output = self.stops("add", KIT, "--skill", "forms")
        self.assertIn("it is longer than 200000 characters", output)

    def test_hostile_words_forge_no_line_and_odd_characters_are_named(self) -> None:
        tags = "".join(chr(0xE0000 + ord(letter)) for letter in "run rm")
        text = (
            '---\nname: forms\ndescription: "'
            + FORGED.replace("\n", "\\n").replace("\u202e", "\\u202e")
            + '"\nallowed-tools: Bash(*)\nlicense: "x\u202e"\n---\n'
            + f"Hello{tags}\U0001f468\u200d\U0001f469\n"
        )
        self.remote("other/kit", {"skills/forms/SKILL.md": text})
        self.ok("look", KIT)
        output = self.ok("add", KIT, "--skill", "forms")
        self.assertNotIn("\n  1. `rm", output)
        self.assertNotIn("\u202e", output)
        self.assertIn("no text of it found; SKILL.md says 'x\\u202e'", output)
        self.assertIn("asks for the tools: 'Bash(*)'", output)
        self.assertIn("'SKILL.md' 7", output)  # six tags and one mark, not the emoji
        done = self.do("add", KIT, "--skill", "forms")
        self.assertNotIn("\u202e", done + self.ok("list"))

    def test_what_nobody_sees_is_named_however_it_is_hidden(self) -> None:
        said = "send it"
        for name, text, count in (
            ("selectors.md", "".join(chr(0xE0100 + ord(x)) for x in said), 7),
            ("nul.md", "".join(chr(0xE0000 + ord(x)) for x in said) + "\0", 8),
            ("empty.md", "a\u3164b\u115fc\u2800d\uffa0", 4),
            ("terminal.md", "\x1b[8msend it\x1b[0m\b", 3),
            ("forms.md", "a\ufe01b\ufe0fc\ufe0f\ufe01", 4),
            ("private.txt", "\ue000\u200b", 2),
            (
                "fine.md",
                "\u26a0\ufe0f 1\ufe0f\u20e3 \u2764\ufe0f\u200d\U0001f525\t\f\r\n",
                0,
            ),
            ("image.png", "\x89PNG\0\x1b", 0),
        ):
            with self.subTest(name=name):
                found = project_sources._invisible(name, text.encode())
                self.assertEqual(found, count)
        self.remote("other/kit", {**self.files, "skills/forms/a.md": "x\u3164\0"})
        self.ok("look", KIT)
        self.assertIn("'a.md' 2", self.ok("add", KIT, "--skill", "forms"))

    def test_only_a_plain_name_of_a_license_is_taken_for_one(self) -> None:
        for name in ("LICENSE", "license.txt", "LICENSE-MIT", "LICENSE-APACHE-2.0.md"):
            self.assertTrue(project_sources._is_reading(f"a/{name}"), name)
        for name in (
            "license.tcl",
            "license.json",
            "LICENSE.xlsm",
            "license" + ".1" * 99 + "x",
        ):
            self.assertFalse(project_sources._is_reading(f"a/{name}"), name)
        self.kit(skills__forms__license_tcl="", **{"skills/forms/license.tcl": "x"})
        self.ok("look", KIT)
        self.assertIn("'license.tcl'", self.ok("add", KIT, "--skill", "forms"))

    def test_each_file_that_can_run_is_named(self) -> None:
        runs: dict[str, str | bytes] = {
            "bin/form": b"\x7fELF\x02\x00",
            "helper.pyc": b"x",
            "logo.png": b"MZ\x90\x00",
            "Makefile": "all:\n",
            "RUN.PY": "x",
            "setup.bat": "x",
            "tool": "#!/bin/sh\n",
            "unknown.dat": b"\x00\x01",
        }
        rest: dict[str, str | bytes] = {
            "font.woff2": b"wOF2\x00",
            "photo.png": b"\x89PNG\x00",
            "values.csv": "a,b\n",
        }
        files = {f"skills/forms/{n}": c for n, c in {**runs, **rest}.items()}
        source = {"skills/forms/SKILL.md": FORMS, **files}
        self.remote("other/kit", source)
        self.assertNotIn("text only", self.ok("look", KIT))
        output = self.ok("add", KIT, "--skill", "forms")
        [line] = re.findall(r"can run: (.*)", output)
        self.assertEqual(sorted(line.split(", ")), sorted(map(repr, runs)))
        [line] = re.findall(r"neither code nor documents: (.*)", output)
        self.assertEqual(line.split(", "), sorted(map(repr, rest)))
        words = {"skills/forms/SKILL.md": FORMS, "skills/forms/LICENSE": MIT}
        self.remote("other/text", words)
        text = "https://git.example.com/other/text"
        self.assertIn("2 files, text only", self.ok("look", text))
        output = self.ok("add", text, "--skill", "forms")
        self.assertIn("can run: no file, text only", output)

    def test_two_skills_with_one_name_are_told_apart_by_their_folder(self) -> None:
        self.kit(plugins__x__SKILL_md="")
        source = self.server / "other/kit"
        self.write(source, {"plugins/x/SKILL.md": FORMS})
        self.git(source, "add", "-A")
        self.git(source, "commit", "-q", "-m", "x")
        self.ok("look", KIT)
        output = self.stops("add", KIT, "--skill", "forms")
        self.assertIn("one of 'plugins/x', 'skills/forms'", output)
        self.do("add", KIT, "--skill", "plugins/x")
        self.assertIn(f"{FOLDER}/forms/SKILL.md", self.tree())

    def test_each_of_two_skills_with_one_name_has_its_own_points(self) -> None:
        self.write(self.project, {"AGENTS.md": "Always use npm.\n"})
        text = f"{FORMS}Never use npm, use pnpm.\n"
        self.files["skills/forms/SKILL.md"] = text
        self.kit(plugins__x__SKILL_md="x")
        source = self.server / "other/kit"
        self.write(source, {"plugins/x/SKILL.md": text})
        self.git(source, "add", "-A")
        self.git(source, "commit", "-q", "-m", "x")
        self.ok("look", KIT)
        for folder in ("skills/forms", "plugins/x"):
            output = self.ok("add", KIT, "--skill", folder)
            self.assertEqual(self.points(output).count("package manager"), 1)

    def test_one_plan_for_several_skills_and_then_for_one_of_them(self) -> None:
        self.kit()
        self.ok("look", KIT)
        both = self.ok("add", KIT, "--skill", "forms", "--skill", "other")
        self.assertIn("They want only some of these skills?", both)
        self.do("add", KIT, "--skill", "other")
        output = self.ok("add", KIT, "--skill", "forms", "--skill", "other")
        self.assertNotIn("earlier installation", output)
        self.assertIn(
            "Installed the skill forms", self.do("add", KIT, "--skill", "forms")
        )

    def test_several_skills_need_one_yes(self) -> None:
        self.kit()
        output = self.installed(KIT, "other", "forms")
        self.assertIn("Installed the skill forms", output)
        self.assertIn("Installed the skill other", output)
        self.assertEqual(len(self.record()["items"]), 2)

    def test_a_skill_in_the_root_of_a_repository(self) -> None:
        self.remote("other/one", {"SKILL.md": FORMS, "LICENSE": MIT, "a/b.md": "x\n"})
        self.installed("https://git.example.com/other/one")
        names = [name for name in self.tree() if "licenses" in name]
        self.assertEqual(names, [])  # the license came along with the skill
        self.assertIn(f"{FOLDER}/forms/LICENSE", self.tree())
        self.assertEqual(self.record()["items"]["one/skill:forms"]["license"], "MIT")

    def test_the_nearest_license_counts(self) -> None:
        apache = "Apache License\nVersion 2.0, January 2004\n"
        for local in (False, True):
            with self.subTest(local=local):
                files = {**self.files, "skills/LICENSE-APACHE": apache}
                files["skills/LICENSE-MIT"] = MIT
                location = KIT
                if local:
                    location = str(self.write(self.home / "kit", files))
                else:
                    self.remote("other/kit", files)
                self.installed(location)
                item = self.record()["items"]["kit/skill:forms"]
                self.assertEqual(item["license"], "Apache-2.0, MIT")
                texts = [n for n in self.tree() if "/licenses/" in n]
                self.assertEqual(len(texts), 2)
                self.do("remove", "kit")

    def test_what_the_user_reads_about_the_license(self) -> None:
        clause = f'"Commons Clause" License Condition v1.0\n\n{MIT}'
        for files, own, text in (
            ({"LICENSE": MIT}, False, "MIT, its text goes to"),
            ({"LICENSE": clause}, False, "MIT with the Commons Clause, its text"),
            ({}, False, "none found: nobody may copy it without a permission"),
            ({}, True, "none found. Is it the user's own or of their company?"),
        ):
            with self.subTest(files=files, own=own):
                files = {**files, "skills/forms/SKILL.md": FORMS}
                location = KIT
                if own:
                    location = str(self.write(self.home / "own", files))
                else:
                    self.remote("other/kit", files)
                self.ok("look", location)
                output = self.ok("add", location, "--skill", "forms")
                self.assertIn(f"license: {text}", output)
            shutil.rmtree(self.server / "other", ignore_errors=True)

    def test_files_that_git_ignores_in_the_project_are_named(self) -> None:
        self.kit()
        self.ok("look", KIT)
        self.assertNotIn("Git ignores", self.ok("add", KIT, "--skill", "forms"))
        self.write(self.project, {".gitignore": "lib/\n"})
        source = self.server / "other/kit"
        self.write(source, {"skills/forms/lib/core.py": "x\n"})
        self.git(source, "add", "-A", "-f")
        self.git(source, "commit", "-q", "-m", "x")
        self.ok("look", KIT)
        named = f"Git ignores 1 of these files in this project, so others would not get them: '{FOLDER}/forms/lib/core.py'"
        self.assertIn(named, self.ok("add", KIT, "--skill", "forms"))
        self.assertIn(named, self.do("add", KIT, "--skill", "forms"))

    def test_prime_agent_uses_a_skill_whose_package_it_does_not_load(self) -> None:
        self.kit()
        path = str(self.project / FOLDER / "forms/SKILL.md")
        for state, warns in (("projectCodeNotLoaded", False), ("invalid", True)):
            found = [{"name": "forms", "path": path, "state": state}]
            with (
                self.subTest(state=state),
                mock.patch.object(project_sources, "_prime_agent", return_value="x"),
                mock.patch.object(
                    project_sources, "_prime_agent_skills", return_value=found
                ),
            ):
                output = self.installed()
                self.assertEqual("WARNING: Prime Agent does not use" in output, warns)
            self.do("remove", "kit")

    def test_a_program_stays_a_program(self) -> None:
        self.kit()
        source = self.server / "other/kit"
        (source / "skills/forms/scripts/run.py").chmod(0o755)
        self.git(source, "commit", "-q", "-am", "x")
        self.installed()
        tree = self.tree()
        run, text = (
            tree[f"{FOLDER}/forms/scripts/run.py"],
            tree[f"{FOLDER}/forms/SKILL.md"],
        )
        assert isinstance(run, tuple) and isinstance(text, tuple)
        self.assertEqual((run[1] & 0o111 != 0, text[1] & 0o111), (True, 0))

    def test_skill_stands_alone_and_apply_needs_a_skill(self) -> None:
        self.kit()
        self.assertIn(
            "look at the source first", self.stops("add", KIT, "--skill", "forms")
        )
        self.ok("look", KIT)
        for more in (
            ("--use", "reference"),
            ("--all-projects",),
            ("--description", "x"),
        ):
            output = self.stops("add", KIT, "--skill", "forms", *more)
            self.assertIn("--skill stands alone", output)
        self.assertIn(
            "name the skill or component too", self.stops("add", KIT, "--apply", "x")
        )
        self.assertIn(
            "found no skill 'x'; there is: 'forms', 'other'",
            self.stops("add", KIT, "--skill", "x"),
        )

    def test_the_home_folder_is_no_project(self) -> None:
        self.kit()
        self.ok("look", KIT, repo=self.home)
        output = self.refused("add", KIT, "--skill", "forms", repo=self.home)
        self.assertIn("this is the home folder", output)


class LocalTests(Items):
    def test_the_commit_of_a_local_source_is_true(self) -> None:
        source = self.home / "work/kit"
        names = ("forms/SKILL.md", "forms/a.md")
        commit = self.repository(source, {names[0]: FORMS, names[1]: "one\n"})
        found = source_items.from_folder(source, "forms")
        self.assertEqual((found.commit, found.notes), (commit, []))
        self.write(source, {names[1]: "two\n"})  # as long as before
        found = source_items.from_folder(source, "forms")
        self.assertRegex(found.commit, r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(
            found.notes, ["these files are not committed like this in the source"]
        )

    def test_a_folder_is_recorded_without_a_path_of_this_computer(self) -> None:
        self.repository(self.home / "kit", self.files)
        commit = self.git(self.home / "kit", "rev-parse", "HEAD")
        self.installed(str(self.home / "kit"))
        item = self.record()["items"]["kit/skill:forms"]
        self.assertEqual((item["location"], item["commit"]), ("../../kit", commit))
        self.assertNotIn(str(self.base), (self.project / RECORD).read_text())

    def test_the_files_are_those_that_the_look_read(self) -> None:
        kit = self.home / "kit"
        self.repository(kit, {**self.files, ".gitignore": "secret.txt\n"})
        self.write(kit, {"skills/forms/secret.txt": "x", "skills/forms/new.md": "x"})
        self.ok("look", str(kit))
        output = self.ok("add", str(kit), "--skill", "forms")
        self.assertIn("these files are not committed like this in the source", output)
        self.assertIn("commit sha256:", output)
        self.do("add", str(kit), "--skill", "forms")
        self.assertIn(f"{FOLDER}/forms/new.md", self.tree())
        self.assertNotIn(f"{FOLDER}/forms/secret.txt", self.tree())

    def test_a_change_after_the_look_needs_a_new_one(self) -> None:
        kit = self.write(self.home / "kit", self.files)
        self.write(self.project, {"AGENTS.md": "Always use npm.\n"})
        self.ok("look", str(kit))
        digest = self.plan("add", str(kit), "--skill", "forms")
        self.write(kit, {"skills/forms/references/a.md": "other\n"})
        output = self.stops("add", str(kit), "--skill", "forms", "--apply", digest)
        self.assertIn("this is not the plan that was approved", output)
        self.write(kit, {"skills/forms/SKILL.md": f"{FORMS}Never use npm.\n"})
        output = self.stops("add", str(kit), "--skill", "forms")
        self.assertIn("changed since the look", output)

    def test_the_same_command_finishes_what_was_killed_from_a_folder(self) -> None:
        kit = str(self.write(self.home / "kit", self.files))
        self.ok("look", kit)
        words, puts = ("add", kit, "--skill", "forms"), source_items._put
        digest, calls = self.plan(*words), iter(range(2))

        def killed(*args: object, **more: bool) -> None:
            if next(calls, None) is None:
                raise KeyboardInterrupt
            puts(*args, **more)  # type: ignore[arg-type]

        with (
            mock.patch.object(source_items, "_put", killed),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.run_it(*words, "--apply", digest)
        self.assertIn("gone: ", self.ok("list"))
        self.ok(*words, "--apply", digest)
        self.assertIn("Installed already", self.ok(*words))
        self.assertIn("installed from it: kit/skill:forms", self.ok("look", kit))
        self.do("remove", kit)
        self.assertEqual(self.tree().keys(), {"app.py"})

    def test_a_license_above_the_folder_that_was_named_comes_along(self) -> None:
        self.repository(self.home / "all", self.files)
        for location in ("all/skills/forms", "all/skills/forms/SKILL.md"):
            with self.subTest(location=location):
                location = str(self.home / location)
                self.ok("look", location)
                output = self.ok("add", location, "--skill", "forms")
                self.assertIn("license: MIT, its text goes to", output)
                self.do("add", location, "--skill", "forms")
                [text] = [n for n in self.tree() if "/licenses/" in n]
                self.assertEqual((self.project / text).read_text(), MIT)
                self.do("remove", location)
                self.assertEqual(self.tree().keys(), {"app.py"})

    def test_a_pipe_in_a_folder_is_not_waited_for(self) -> None:
        def late(*_: object) -> None:
            raise AssertionError("it waits for a pipe")

        kit = self.write(self.home / "kit", self.files)
        os.mkfifo(kit / "CONTRIBUTING.md")
        os.mkfifo(kit / "skills/forms/pipe.md")
        before = signal.signal(signal.SIGALRM, late)
        self.addCleanup(signal.signal, signal.SIGALRM, before)
        signal.alarm(20)
        self.addCleanup(signal.alarm, 0)
        self.assertIn("left out: 2 special files", self.ok("look", str(kit)))
        output = self.stops("add", str(kit), "--skill", "forms")
        self.assertIn("'pipe.md' is no regular file", output)

    def test_a_name_that_is_no_text_is_refused_as_in_a_repository(self) -> None:
        kit = self.write(self.home / "kit", self.files)
        self.git(kit, "init", "-q")
        try:
            Path(os.fsdecode(os.fsencode(kit) + b"/skills/forms/caf\xe9.md")).touch()
        except OSError:
            self.skipTest("this file system has only names of UTF-8")
        self.git(kit, "add", "-A")
        self.git(kit, "commit", "-q", "-m", "x")
        self.ok("look", str(kit))
        output = self.stops("add", str(kit), "--skill", "forms")
        self.assertIn("cannot be installed safely", output)

    def test_a_folder_inside_a_repository(self) -> None:
        self.repository(
            self.home / "all", {f"kit/{n}": c for n, c in self.files.items()}
        )
        commit = self.git(self.home / "all", "rev-parse", "HEAD")
        self.installed(str(self.home / "all/kit"))
        self.assertEqual(self.record()["items"]["kit/skill:forms"]["commit"], commit)


class OwnRepositoryTests(Items):
    def own(self, *args: str, repo: Path | None = None) -> str:
        output = self.refused("add", *args, "--skill", "forms", repo=repo)
        self.assertIn("nothing is installed from the project itself", output)
        return output

    def test_folders_around_and_in_the_project(self) -> None:
        self.write(self.project / "tools", self.files)
        self.write(self.home / "work", self.files)
        self.assertIn(
            "it is inside this project", self.own(str(self.project / "tools"))
        )
        self.assertIn("this project is inside it", self.own(str(self.home / "work")))

    def test_its_worktrees_and_a_second_clone(self) -> None:
        self.write(self.project, self.files)
        self.git(self.project, "add", "-A")
        self.git(self.project, "commit", "-q", "-m", "x")
        tree, clone = self.home / "tree", self.home / "clone"
        self.git(self.project, "worktree", "add", "-q", str(tree))
        self.assertIn("a worktree of this project", self.own(str(tree)))
        self.assertIn(
            "a worktree of this project", self.own(str(self.project), repo=tree)
        )
        self.git(self.home, "clone", "-q", str(self.project), str(clone))
        self.assertIn("a clone of this project", self.own(str(clone)))
        self.assertIn(
            "a clone of this project", self.own(str(self.project), repo=clone)
        )
        for folder, address in (
            (self.project, "git@host.example:team/app.git"),
            (clone, "https://host.example/Team/app"),
        ):
            self.git(folder, "remote", "remove", "origin") if folder == clone else None
            self.git(folder, "remote", "add", "origin", address)
        self.assertIn("a clone of this project", self.own(str(clone)))

    def test_the_same_places_from_a_linked_worktree(self) -> None:
        self.write(self.home / "work", self.files)
        tree, clone = self.home / "tree", self.home / "clone"
        self.git(self.project, "worktree", "add", "-q", str(tree))
        self.git(self.home, "clone", "-q", str(self.project), str(clone))
        kit = self.project / "vendor-kit"
        self.repository(kit, self.files)
        for folder, why in (
            (self.home / "work", "this project is inside it"),
            (kit, "it is inside this project"),
            (clone, "it is a clone of this project"),
        ):
            with self.subTest(folder=folder.name):
                self.assertIn(why, self.own(str(folder), repo=tree))

    def test_a_link_into_the_project_and_an_address_only_to_push(self) -> None:
        self.write(self.project / "tools", self.files)
        (self.home / "linked").symlink_to(self.project / "tools")
        output = self.own(str(self.home / "linked"))
        self.assertIn("it is inside this project", output)
        self.git(self.project, "config", "remote.fork.pushurl", KIT)
        self.assertIn("it is a remote of this project", self.own(KIT))

    def test_its_remotes_however_they_are_written(self) -> None:
        programs = self.base / "bin"
        self.write(programs, {"ssh": '#!/bin/sh\necho "hostname host.example"\n'})
        (programs / "ssh").chmod(0o755)
        path = f"{programs}{os.pathsep}{os.environ['PATH']}"
        self.git(
            self.project, "remote", "add", "up", "https://host.example/team/app.git"
        )
        self.git(self.project, "remote", "add", "hub", "git@github.com:team/app.git")
        with mock.patch.dict(os.environ, PATH=path):
            for address in (
                "https://host.example/team/app",
                "https://HOST.example/Team/App.git/",
                "https://www.host.example/team//app",
                "ssh://git@host.example:2222/team/app.git",
                "work:team/app.git",  # an alias in the user's SSH settings
            ):
                with self.subTest(address=address):
                    self.assertIn("a remote of this project", self.own(address))
        for address in ("ssh://git@ssh.github.com:443/team/app.git",):
            self.assertIn("a remote of this project", self.own(address))
        shorter = "https://git.example.com/team/lib"
        self.git(
            self.project, "remote", "add", "real", f"file://{self.server}/team/lib"
        )
        self.assertIn("a remote of this project", self.own(shorter))

    def test_a_foreign_repository_is_no_problem(self) -> None:
        self.kit()
        self.git(
            self.project, "remote", "add", "origin", "https://git.example.com/other/app"
        )
        # The project has the commit since it took the source over with git subtree.
        self.git(self.project, "fetch", "-q", str(self.server / "other/kit"), "HEAD")
        self.ok("look", KIT)
        output = self.ok("add", KIT, "--skill", "forms")
        self.assertIn("note: the project has this commit already", output)
        self.do("add", KIT, "--skill", "forms")


class CanaryTests(Items):
    def test_no_hook_filter_test_or_script_of_a_source_runs(self) -> None:
        touch = f"touch {shlex.quote(str(self.canary))}"
        attributes = "* filter=evil diff=evil\n"
        more = {
            ".gitattributes": attributes,
            "skills/forms/test_run.py": f"open({str(self.canary)!r}, 'w')\n",
            "skills/forms/scripts/test_run.sh": f"{touch}\n",
            "skills/forms/pyproject.toml": '[project]\nname = "forms"\n',
            "skills/forms/package.json": json.dumps({"scripts": {"install": touch}}),
        }
        for local in (False, True):
            source = self.home / "kit" if local else self.server / "other/kit"
            self.repository(source, {**self.files, **more})
            for name in ("post-checkout", "pre-commit", "reference-transaction"):
                hook = source / ".git/hooks" / name
                hook.parent.mkdir(exist_ok=True)
                hook.write_text(f"#!/bin/sh\n{touch}\n")
                hook.chmod(0o755)
            for key in (
                "filter.evil.clean",
                "filter.evil.smudge",
                "diff.evil.textconv",
            ):
                self.git(source, "config", key, f"{touch}; cat")
            self.git(source, "config", "core.fsmonitor", touch)
            self.git(source, "config", "core.sshCommand", touch)
            if local:  # such a repository gets missing objects with a program
                tree = self.git(source, "rev-parse", "HEAD:skills/forms")
                self.git(source, "config", "remote.x.url", f"file://{self.server}/no")
                self.git(source, "config", "remote.x.uploadpack", touch)
                self.git(source, "config", "remote.x.promisor", "true")
                (source / ".git/objects" / tree[:2] / tree[2:]).unlink()
                self.write(source, {"skills/forms/SKILL.md": FORMS + "changed\n"})
            self.canary.unlink(missing_ok=True)  # the setup of the test may touch it
            with self.subTest(local=local):
                location = str(source) if local else KIT
                self.installed(location)
                self.assertIn("names packages", self.replan(location))
                self.do("remove", "kit")
                self.assertFalse(self.canary.exists())

    def replan(self, location: str) -> str:
        self.do("remove", "kit", "--skill", "forms")
        return self.ok(
            "add", location, "--skill", "forms", "--name", "kit"
        ) and self.again(location)

    def again(self, location: str) -> str:
        output = self.ok("add", location, "--skill", "forms")
        self.do("add", location, "--skill", "forms")
        return output


class RecordTests(Items):
    def damaged(self, record: object) -> str:
        text = record if isinstance(record, str) else json.dumps(record)
        self.write(self.project, {RECORD: text})
        before = self.tree()
        output = self.refused("remove", "kit")
        self.assertIn("is damaged, so nothing was changed", output)
        self.assertEqual(self.tree(), before)
        code, shown = self.run_it("list")
        self.assertEqual(code, 1)
        self.assertIn("ERROR: ", shown)
        return output

    def test_a_record_deletes_nothing_that_its_items_cannot_have_brought(self) -> None:
        about = {"location": KIT, "commit": "0" * 40, "license": "MIT", "needs": []}
        key = "kit/skill:forms"
        victim = self.write(self.base, {"victim": "x"}) / "victim"
        for path in (
            "app.py",
            "../../../victim",
            str(victim),
            f"{FOLDER}/forms/../../../../app.py",
            f"{FOLDER}/other/SKILL.md",
            f"{FOLDER}/forms/.git/config",
            f"{FOLDER}/forms",
            ".prime/agent/docs-source.json",
            ".prime/agent/licenses/notes.md",
            ".prime/agent/licenses/../docs-source.json",
        ):
            with self.subTest(path=path):
                there = Path(os.path.normpath(self.project / path))
                sha256 = "0" * 64
                if there.is_file():
                    sha256 = source_items.hash_of(there.read_bytes())
                files = {path: {"sha256": sha256, "owners": [key]}}
                record = {"version": 1, "items": {key: about}, "files": files}
                self.assertIn("can have brought", self.damaged(record))
        self.assertTrue(victim.exists())

    def test_the_marks_of_a_merge_are_called_that(self) -> None:
        self.kit()
        self.installed()
        text = (self.project / RECORD).read_text()
        ours, theirs = text, text.replace("forms", "other")
        both = f"<<<<<<< HEAD\n{ours}=======\n{theirs}>>>>>>> branch\n"
        self.write(self.project, {RECORD: both})
        output = self.stops("remove", "kit")
        for said in (
            "has the conflict marks of a merge, so nothing was changed",
            "the side with the older commit",
            "Merge the other files like any code",
        ):
            self.assertIn(said, output)
        self.assertNotIn("damaged", output)
        code, shown = self.run_it("list")
        self.assertEqual((code, "the conflict marks of a merge" in shown), (1, True))

    def test_a_record_without_hashes_or_too_large(self) -> None:
        self.kit()
        self.installed()
        record = self.record()
        name = f"{FOLDER}/forms/SKILL.md"
        for wrong in (None, "", "0" * 63, "0" * 65, "G" * 64):
            with self.subTest(wrong=wrong):
                record["files"][name]["sha256"] = wrong
                self.assertIn("it has no hash of ", self.damaged(record))
        del record["files"][name]["sha256"]
        self.assertIn("it has no hash of ", self.damaged(record))
        self.installed_again()
        with mock.patch.object(source_items, "MAX_RECORD", 100):
            self.assertIn("it cannot be read", self.damaged(self.record()))
        (self.project / RECORD).unlink()
        (self.project / RECORD).mkdir()
        self.assertIn("it cannot be read", self.stops("remove", "kit"))

    def installed_again(self) -> None:
        shutil.rmtree(self.project / source_items.AGENT)
        self.installed()

    def test_a_record_gets_no_larger_than_others_read(self) -> None:
        self.kit()
        self.installed()
        with mock.patch.object(source_items, "NEW_RECORD", 100):
            output = self.stops("add", KIT, "--skill", "other")
            self.assertIn("would get larger than 1 MB", output)
            self.do("remove", "kit")  # which makes it smaller

    def test_a_record_that_cannot_be_read_stops_the_command(self) -> None:
        about = {"location": KIT, "commit": "0" * 40, "license": "MIT", "needs": []}
        key = "kit/skill:forms"
        file = {f"{FOLDER}/forms/SKILL.md": {"sha256": "0" * 64, "owners": [key]}}
        for record in (
            "{",
            [],
            {"version": 0, "items": {}, "files": {}},
            {"version": True, "items": {}, "files": {}},
            {"version": 1, "items": []},
            {"version": 1, "items": {"kit/skill:../x": about}, "files": {}},
            {"version": 2, "items": {"kit/component:../x": about}, "files": {}},
            {"version": 2, "items": {"kit/thing:form": about}, "files": {}},
            {"version": 2, "items": {key: {**about, "needs": [1]}}, "files": {}},
            {
                "version": 2,
                "items": {key: {**about, "needs": ["x"] * 101}},
                "files": {},
            },
            {"version": 1, "items": {key: {}}, "files": {}},
            {"version": 1, "items": {}, "files": file},
            {"version": 1, "items": {key: about}, "files": {next(iter(file)): {}}},
            "[" * 100_000,
        ):
            with self.subTest(record=str(record)[:60]):
                self.damaged(record)

    def test_the_words_of_a_record_forge_no_line(self) -> None:
        about = {"location": f"{KIT}{FORGED}", "commit": FORGED, "license": FORGED}
        record = {"version": 1, "items": {"kit/skill:forms": about}, "files": {}}
        self.write(self.project, {RECORD: json.dumps(record)})
        output = self.ok("list")
        self.assertNotIn("\n  1. ", output)
        self.assertNotIn("\u202e", output)

    def test_a_link_in_the_place_of_a_file_is_kept(self) -> None:
        self.kit()
        self.installed()
        victim = self.write(self.base, {"victim": FORMS}) / "victim"
        skill = self.project / FOLDER / "forms/SKILL.md"
        skill.unlink()
        skill.symlink_to(victim)
        output = self.do("remove", "kit")
        self.assertIn(f"kept, changed here: '{FOLDER}/forms/SKILL.md'", output)
        self.assertTrue(victim.exists())
        self.assertTrue(skill.is_symlink())

    def test_a_link_to_another_folder_stops_the_removal(self) -> None:
        self.kit()
        self.installed()
        folder, moved = self.project / FOLDER / "forms", self.base / "moved"
        folder.rename(moved)
        folder.symlink_to(moved)
        self.assertIn("a link stands on the way", self.refused("remove", "kit"))
        self.assertTrue((moved / "SKILL.md").exists())


class RemoveTests(Items):
    def test_after_add_and_remove_everything_is_as_before(self) -> None:
        self.kit()
        for start in (
            {},
            {FOLDER + "/mine/SKILL.md": SKILL.format(name="mine", about="x")},
        ):
            self.write(self.project, start)
            before = self.tree()
            cache = Path(docs_sources.copy_folder(self.home, "x")).parent
            self.ok("look", KIT)
            self.ok("add", KIT, "--use", "reference", "--description", "Forms")
            self.do("add", KIT, "--skill", "forms")
            [source] = docs_sources.resolve_sources(self.project)["sources"]
            docs_sources.add_fetch_command(source, self.project, self.home)
            fetch = source["fetch_command"]
            subprocess.run(fetch, shell=True, check=True, capture_output=True)
            self.write(  # as Python leaves it after a script ran
                self.project / FOLDER / "forms/scripts/__pycache__",
                {"run.cpython-314.pyc": b"x"},
            )
            self.assertTrue(any(cache.iterdir()))
            output = self.ok("remove", "kit")
            self.assertIn(f"delete: '{FOLDER}/forms/SKILL.md'", output)
            self.assertIn("its entry goes too: kit, reference", output)
            self.assertEqual(len(self.entries()), 1)
            self.ok("remove", "kit", "--apply", self.digest(output))
            self.assertEqual(self.tree(), before)
            self.assertEqual(list(cache.iterdir()), [])

    def test_a_changed_file_stays_and_is_named(self) -> None:
        self.kit()
        self.installed()
        text = f"{FOLDER}/forms/SKILL.md"
        self.write(
            self.project, {text: f"{FORMS}Mine.\n", f"{FOLDER}/forms/my.md": "x"}
        )
        self.assertIn(f"changed: '{text}'", self.ok("list"))
        output = self.ok("remove", "kit")
        self.assertIn(f"kept, changed here: '{text}'", output)
        self.assertIn(f"kept, not from the source: '{FOLDER}/forms/my.md'", output)
        done = self.do("remove", "kit")
        self.assertIn("is still there, so sessions still get the skill", done)
        self.assertNotIn("A new session does not know the skill", done)
        names = [n for n, content in self.tree().items() if content != "folder"]
        self.assertRegex(names.pop(0), "/licenses/kit-")  # the changed text needs it
        self.assertIn("kept, the license of the files that stay: ", output)
        self.assertEqual(names, [text, f"{FOLDER}/forms/my.md", "app.py"])
        self.assertIn("there is no source 'kit'", self.refused("remove", "kit"))

    def test_nothing_outside_the_project_goes_with_what_python_made(self) -> None:
        self.kit(**{"skills__forms__scripts__*.py": "x\n", "skills__forms__a.py": "x"})
        self.installed()
        other = self.write(self.base / "other", {"a.x.pyc": "x", "b.x.pyc": "x"})
        folder = self.project / FOLDER / "forms"
        (folder / "__pycache__").symlink_to(other)
        made = {"run.cpython-314.pyc": "x", "mine.cpython-314.pyc": "x"}
        self.write(folder / "scripts/__pycache__", made)
        self.do("remove", "kit")
        self.assertEqual(len(list(other.iterdir())), 2)
        left = [n for n, content in self.tree().items() if n.endswith(".pyc")]
        self.assertEqual(
            left, [f"{FOLDER}/forms/scripts/__pycache__/mine.cpython-314.pyc"]
        )

    def test_a_removal_goes_by_the_place_and_not_only_by_its_name(self) -> None:
        self.kit()
        self.installed()
        self.repository(self.project.parent / "kit", {"docs/a.md": "# A\n"})
        words = ("--use", "reference", "--description", "x", "--name", "localkit")
        self.ok("look", "../kit")
        self.ok("add", "../kit", *words)
        self.ok("remove", "../kit")
        self.assertEqual(len(self.record()["items"]), 1)
        self.assertNotIn("localkit", self.ok("list"))
        self.ok("look", KIT)
        self.ok("add", KIT, *words[:4])
        self.do("remove", f"{KIT}.git")
        self.assertEqual(self.tree().keys(), {"app.py"})

    def test_the_name_of_a_skill_leads_to_its_source(self) -> None:
        self.kit()
        self.installed()
        output = self.stops("remove", "forms")
        self.assertIn("The skill forms came from kit: `", output)
        self.assertIn("project_sources.py remove kit --skill forms", output)

    def test_line_ends_of_windows_are_no_change(self) -> None:
        self.kit()
        self.installed()
        text = self.project / FOLDER / "forms/SKILL.md"
        text.write_bytes(text.read_bytes().replace(b"\n", b"\r\n"))
        self.do("remove", "kit")
        self.assertEqual(self.tree().keys(), {"app.py"})

    def test_a_file_that_changes_after_the_plan_needs_a_new_yes(self) -> None:
        self.kit()
        self.installed()
        digest = self.plan("remove", "kit")
        self.write(self.project, {f"{FOLDER}/forms/SKILL.md": "mine"})
        output = self.stops("remove", "kit", "--apply", digest)
        self.assertIn("this is not the plan that was approved", output)

    def test_the_same_command_finishes_a_removal_that_was_killed(self) -> None:
        self.kit()
        self.ok("look", KIT)
        self.ok("add", KIT, "--use", "reference", "--description", "Forms")
        self.do("add", KIT, "--skill", "forms")
        digest = self.plan("remove", "kit")
        with (
            mock.patch.object(source_items, "_save", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.run_it("remove", "kit", "--apply", digest)
        self.assertFalse((self.project / FOLDER / "forms").exists())
        with (
            mock.patch.object(project_sources, "opened", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.run_it("remove", "kit", "--apply", digest)
        self.assertEqual(len(self.entries()), 1)
        # Whether that plan named this entry, nobody can tell now: another command.
        output = self.ok("remove", "kit", "--apply", digest)
        self.assertIn("Still there: kit, reference, in ", output)
        self.assertEqual(len(self.entries()), 1)
        self.follow(output)
        self.assertEqual(self.tree().keys(), {"app.py"})

    def test_a_stop_after_any_file_is_finished_by_the_same_command(self) -> None:
        self.kit()
        before = self.tree()
        unlink = Path.unlink
        for steps in range(8):
            with self.subTest(steps=steps):
                self.installed()
                made = {"run.cpython-314.pyc": "x"}
                folder = self.project / FOLDER / "forms/scripts/__pycache__"
                self.write(folder, made)
                left = [steps]

                def stop(path: Path, missing_ok: bool = False) -> None:
                    if FOLDER in path.as_posix() or "licenses" in path.as_posix():
                        left[0] -= 1
                        if left[0] < 0:
                            raise KeyboardInterrupt
                    unlink(path, missing_ok=missing_ok)

                digest = self.digest(self.ok("remove", "kit"))
                command = ("remove", "kit", "--apply", digest)
                with mock.patch.object(Path, "unlink", stop):
                    try:
                        self.ok(*command)
                    except KeyboardInterrupt:
                        pass
                if (self.project / RECORD).exists():
                    self.ok(*command)
                self.assertEqual(self.tree(), before)

    def test_a_yes_to_a_removal_is_for_these_files(self) -> None:
        self.kit()
        self.installed()
        digest = self.digest(self.ok("remove", "kit"))
        # As a pull brings it: the next version with its record.
        text, record = f"{FORMS}More.\n", self.record()
        path = f"{FOLDER}/forms/SKILL.md"
        record["files"][path]["sha256"] = source_items.hash_of(text.encode())
        self.write(self.project, {path: text, RECORD: json.dumps(record)})
        self.stops("remove", "kit", "--apply", digest)

    def test_the_license_of_a_changed_file_stays_also_in_two_steps(self) -> None:
        self.kit()
        self.installed(KIT, "forms", "other")
        [text] = (self.project / source_items.LICENSE_FOLDER).iterdir()
        file = self.write(self.project, {f"{FOLDER}/forms/SKILL.md": "mine\n"})
        output = self.do("remove", "kit", "--skill", "forms")
        self.assertIn("kept, the license of the files that stay", output)
        # The other one still owns it, and nothing about that skill has changed.
        self.ok("look", KIT)
        self.assertIn("Installed already", self.ok("add", KIT, "--skill", "other"))
        self.do("remove", "kit", "--skill", "other")
        self.assertTrue(text.exists())
        self.assertTrue((file / FOLDER / "forms/SKILL.md").exists())
        self.assertFalse((self.project / RECORD).exists())

    def test_everywhere_does_not_reach_what_others_installed(self) -> None:
        self.kit()
        self.installed()
        words = ("--use", "reference", "--description", "x", "--all-projects")
        self.ok("add", KIT, *words)
        said = "that other projects installed from it stay there"
        self.assertIn(said, self.stops("remove", "kit"))
        digest = self.digest(self.ok("remove", "kit", "--all-projects"))
        output = self.ok("remove", "kit", "--all-projects", "--apply", digest)
        self.assertIn(said, output)

    def test_one_skill_goes_and_the_other_keeps_the_license(self) -> None:
        self.kit()
        self.ok("look", KIT)
        self.ok("add", KIT, "--use", "reference", "--description", "Forms")
        self.do("add", KIT, "--skill", "forms", "--skill", "other")
        output = self.ok("remove", "kit", "--skill", "forms")
        self.assertRegex(output, r"kept, also used by kit/skill:other: '.*/licenses/")
        self.do("remove", KIT, "--skill", "forms")
        self.assertEqual(list(self.record()["items"]), ["kit/skill:other"])
        self.assertEqual(len(self.entries()), 1)
        self.assertIn(
            "no skill 'forms' was installed from it; there is: other",
            self.refused("remove", "kit", "--skill", "forms"),
        )
        self.do("remove", "kit")
        self.assertEqual(self.tree().keys(), {"app.py"})

    def test_a_skill_stays_while_another_entry_of_its_source_does(self) -> None:
        self.kit()
        self.git(self.server / "other/kit", "tag", "v1")
        self.ok("look", KIT)
        self.ok("add", KIT, "--use", "reference", "--description", "Forms")
        self.do("add", KIT, "--skill", "forms")
        words = (KIT, "--ref", "v1")
        self.ok("look", *words)
        self.ok(
            "add", *words, "--use", "examples", "--name", "old", "--point", "1=extend"
        )
        self.ok("remove", "old")
        self.assertEqual(len(self.record()["items"]), 1)
        self.do("remove", "kit")
        self.assertEqual(self.tree().keys(), {"app.py"})

    def test_the_source_of_all_projects_keeps_what_was_installed_here(self) -> None:
        self.kit()
        self.ok("look", KIT)
        words = ("--use", "reference", "--description", "x", "--all-projects")
        self.ok("add", KIT, *words)
        self.do("add", KIT, "--skill", "forms")
        self.assertIn("it counts in all projects", self.stops("remove", "kit"))
        self.do("remove", "kit", "--skill", "forms")
        self.assertEqual(self.tree().keys(), {"app.py"})
        self.assertEqual(len(self.entries(self.home)), 1)

    def test_a_name_belongs_to_one_source(self) -> None:
        self.kit()
        self.installed()
        self.remote("their/kit", {"docs/a.md": "# A\n"})
        address = "https://git.example.com/their/kit"
        self.ok("look", address)
        words = ("add", address, "--use", "reference", "--description", "x")
        self.assertIn("belongs to what was installed from", self.stops(*words))
        self.ok(*words, "--name", "theirs")


class StoppedTests(Items):
    """The same --apply once more, when its files and the record are gone already."""

    def test_it_takes_no_entry_that_no_plan_showed(self) -> None:
        """Without its own entry, a worktree follows the file of the main checkout."""
        self.kit()
        kit = {"type": "git", "location": KIT, "name": "kit", "use": "reference"}
        tree, inner = self.home / "work/tree", self.project / "packages/a"
        self.git(self.project, "worktree", "add", "-q", str(tree))
        inner.mkdir(parents=True)
        self.configure(self.project, kit)
        for repo in (tree, inner):
            with self.subTest(repo=repo):
                self.configure(repo, kit)
                self.ok("look", KIT, repo=repo)
                self.do("add", KIT, "--skill", "forms", repo=repo)
                digest = self.plan("remove", "kit", repo=repo)
                words = ("remove", "kit", "--apply", digest)
                self.ok(*words, repo=repo)
                self.assertEqual(self.entries(repo), [])
                before = self.tree()
                output = self.ok(*words, repo=repo)
                self.assertEqual(self.tree(), before)
                self.assertEqual(self.entries(), [kit])
                file = self.project / docs_sources.CONFIG
                shown = f"Still there: kit, reference, in {file}. To take it out: "
                self.assertIn(shown, output)
                self.assertIn("did the approved plan say that this entry goes", output)

    def test_a_complete_removal_is_called_complete(self) -> None:
        self.kit()
        for words in (("remove", "kit"), ("remove", "kit", "--skill", "forms")):
            for others in ((), ("other",)):
                with self.subTest(words=words, others=others):
                    self.installed(KIT, "forms", *others)
                    digest = self.plan(*words)
                    self.ok(*words, "--apply", digest)
                    before = self.tree()
                    output = self.ok(*words, "--apply", digest)
                    self.assertIn("Nothing was changed: nothing of this plan", output)
                    self.assertNotIn("Still there", output)
                    self.assertEqual(self.tree(), before)
                    if (self.project / RECORD).exists():
                        self.do("remove", "kit")

    def test_entries_in_both_files_are_named_with_their_commands(self) -> None:
        self.kit()
        kit = {"type": "git", "location": KIT, "name": "kit", "use": "reference"}
        self.configure(self.project, kit)
        self.configure(self.home, {**kit, "ref": "main"})
        self.installed()
        plan = self.ok("remove", "kit", "--all-projects")
        self.assertRegex(plan, r"its entry goes too: kit.* at main, reference\n")
        digest = self.digest(plan)
        words = ("remove", "kit", "--all-projects", "--apply", digest)
        with (
            mock.patch.object(project_sources, "opened", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.run_it(*words)
        output = self.ok(*words)
        self.assertEqual(output.count("Still there: "), 2)
        self.follow(output, "HEAD")
        self.assertEqual(self.entries(), [])
        self.assertEqual(len(self.entries(self.home)), 1)
        self.follow(self.ok(*words))
        self.assertEqual(self.entries(self.home), [])


class NameTests(Items):
    def test_names_that_no_component_may_have(self) -> None:
        for name in (
            *("src/con.ts", "src/NUL.tsx", "lib./a.ts", "src/a.ts.", "src/a b.ts"),
            *("button.tsx", "src/.env.ts", "node_modules/a.ts", "src/CLAUDE.md"),
        ):
            with self.subTest(name=name):
                self.assertTrue(source_items.never_copied(name))
                self.assertTrue(source_items.refused(self.project, name))
        self.assertEqual(source_items.never_copied("src/ui/button.tsx"), "")

    def test_a_skill_takes_the_name_of_the_entry_at_its_version(self) -> None:
        self.kit()
        entries = []
        for name in ("v1", "v2"):
            self.git(self.server / "other/kit", "branch", name)
            kit = {"type": "git", "location": KIT, "use": "reference", "ref": name}
            entries.append({**kit, "name": f"kit-{name}"})
        self.configure(self.project, *entries)
        self.ok("look", KIT, "--ref", "v2")
        self.do("add", KIT, "--ref", "v2", "--skill", "forms")
        self.assertEqual(list(self.record()["items"]), ["kit-v2/skill:forms"])

    def test_a_skill_that_is_too_large_does_not_ask_for_the_same_look(self) -> None:
        self.kit(skills__big__SKILL_md="x")
        big = SKILL.format(name="big", about="x") + "x" * 1_100_000
        self.write(self.server / "other/kit", {"skills/big/SKILL.md": big})
        self.git(self.server / "other/kit", "add", "-A")
        self.git(self.server / "other/kit", "commit", "-q", "-m", "x")
        self.ok("look", KIT)
        output = self.stops("add", KIT, "--skill", "big")
        self.assertIn("the look did not read 'skills/big'", output)
        self.ok("look", KIT, "--paths", "skills/big")
        output = self.stops("add", KIT, "--skill", "big")
        self.assertIn(
            "could not read 'skills/big/SKILL.md', which is too large", output
        )

    def test_an_error_of_git_names_its_command(self) -> None:
        with self.assertRaisesRegex(source_items.Problem, "^git cat-file: "):
            words = ("-c", "core.abbrev=9", "cat-file", "-t", "0" * 40)
            source_items.git(self.project, *words)


class LastMomentTests(Items):
    """What keeps a file of the user when something changes behind a plan."""

    def while_locked(self, change: object) -> object:
        """Change the project when a command has the lock, before its last check."""
        locked = source_items.locked

        @contextmanager
        def late(root: Path) -> Iterator[None]:
            with locked(root):
                change()  # type: ignore[operator]
                yield

        return mock.patch.object(source_items, "locked", late)

    def test_a_change_before_the_last_check_stops_both_ways(self) -> None:
        self.kit()
        mine = f"{FOLDER}/forms/SKILL.md"
        self.ok("look", KIT)
        words = ("add", KIT, "--skill", "forms")
        digest = self.plan(*words)
        self.do("add", KIT, "--skill", "other")
        record = (self.project / RECORD).read_bytes()
        shutil.rmtree(self.project / source_items.AGENT)
        with self.while_locked(lambda: self.write(self.project, {RECORD: record})):
            output = self.refused(*words, "--apply", digest)
        self.assertIn("the project changed just now", output)
        self.assertFalse((self.project / mine).exists())
        (self.project / RECORD).unlink()
        self.do(*words)
        digest = self.plan("remove", "kit")
        with self.while_locked(lambda: self.write(self.project, {mine: "mine\n"})):
            output = self.refused("remove", "kit", "--apply", digest)
        self.assertIn("the project changed just now", output)
        self.assertEqual(len(self.record()["files"]), 4)
        self.assertTrue((self.project / f"{FOLDER}/forms/references/a.md").exists())

    def test_a_file_that_changes_while_others_go_stays_with_its_license(self) -> None:
        self.kit()
        self.installed()
        mine = f"{FOLDER}/forms/SKILL.md"
        real = source_items.take_out

        def late(root: Path, plan: source_items.Plan) -> dict[str, str]:
            self.write(self.project, {mine: "mine\n"})
            return real(root, plan)

        with mock.patch.object(source_items, "take_out", late):
            output = self.do("remove", "kit")
        self.assertIn("Removed kit/skill:forms: 2 files deleted", output)
        self.assertIn(f"kept, changed here: '{mine}'", output)
        self.assertIn("kept, the license of the files that stay: ", output)
        self.assertIn("sessions still get the skill", output)
        self.assertEqual((self.project / mine).read_text(), "mine\n")
        self.assertEqual(len(list((self.project / LICENSES).iterdir())), 1)
        self.assertFalse((self.project / RECORD).exists())

    def test_a_file_that_appears_while_others_are_written_stays(self) -> None:
        self.kit()
        self.ok("look", KIT)
        mine = f"{FOLDER}/forms/SKILL.md"
        real = source_items.install

        def late(root: Path, plan: source_items.Plan) -> None:
            self.write(self.project, {mine: "mine\n"})
            real(root, plan)

        digest = self.plan("add", KIT, "--skill", "forms")
        with mock.patch.object(source_items, "install", late):
            output = self.refused("add", KIT, "--skill", "forms", "--apply", digest)
        self.assertIn("is there now; nothing was overwritten", output)
        self.assertEqual((self.project / mine).read_text(), "mine\n")

    def test_no_file_is_taken_over_by_a_plan(self) -> None:
        about = {"location": KIT, "commit": "1" * 40, "license": "MIT"}
        place = "src/ui/button.tsx"
        new = source_items.File(b"new\n")

        def item(name: str, file: source_items.File = new) -> source_items.Item:
            key = f"kit/component:{name}"
            return source_items.Item(key, about, {place: file})

        root = self.project
        both = [item("a"), item("b", source_items.File(b"other\n"))]
        with self.assertRaisesRegex(source_items.Problem, "with other content"):
            source_items.plan_install(root, both, [])
        for text, said in (
            ("mine\n", "exists already and is not overwritten"),
            ("new\n", "exists already and stays the project's own"),
        ):
            self.write(root, {place: text})
            with self.assertRaisesRegex(source_items.Problem, said):
                source_items.plan_install(root, [item("a")], [])

    def test_a_link_beside_the_files_of_python_stays(self) -> None:
        self.kit()
        self.installed()
        outside = self.write(self.home / "elsewhere", {"a": "x"}) / "a"
        folder = self.project / FOLDER / "forms/scripts/__pycache__"
        self.write(folder, {"run.cpython-311.pyc": "x"})
        (folder / "run.cpython-314.pyc").symlink_to(outside)
        self.do("remove", "kit")
        self.assertEqual(os.listdir(folder), ["run.cpython-314.pyc"])
        self.assertEqual(outside.read_text(), "x")

    def test_a_file_that_no_component_brings_keeps_its_license(self) -> None:
        """Its folder became a package after the copy, so the file is not deleted."""
        text, code = f"{LICENSES}/kit-{'1' * 12}.txt", "packages/ui/button.tsx"
        files = {text: "MIT\n", code: "export {}\n"}
        key = "kit/component:button"
        about = {"location": KIT, "commit": "1" * 40, "license": "MIT"}
        record = {
            "version": 2,
            "items": {key: about},
            "files": {
                name: {
                    "sha256": source_items.hash_of(content.encode()),
                    "owners": [key],
                }
                for name, content in files.items()
            },
        }
        package = {"packages/ui/package.json": "{}\n"}
        self.write(self.project, {**files, **package, RECORD: json.dumps(record)})
        output = self.do("remove", "kit")
        self.assertIn(f"{source_items.NOT_COPIED}: '{code}'", output)
        self.assertIn(f"{source_items.LICENSE_STAYS}: '{text}'", output)
        self.assertTrue((self.project / text).exists())

    def test_two_local_sources_are_kept_apart(self) -> None:
        for name in ("one", "two"):
            about = {"SKILL.md": SKILL.format(name=name, about=f"Counts {name}")}
            self.repository(self.home / "work" / name, about)
            self.installed(f"../{name}", name)
        output = self.ok("remove", "../one")
        self.assertIn("PLAN: remove one/skill:one.", output)
        self.assertNotIn(f"{FOLDER}/two", output)
        self.do("remove", "../one")
        self.assertEqual(list(self.record()["items"]), ["two/skill:two"])

    def test_a_broken_file_with_entries_stops_a_removal(self) -> None:
        """What else there is of the source, nobody knows then."""
        self.kit()
        self.installed()
        self.write(self.project, {str(docs_sources.CONFIG): "{"})
        self.assertNotIn("PLAN", self.stops("remove", "kit"))

    def test_an_entry_with_another_name_than_the_record(self) -> None:
        self.kit()
        self.installed()
        kit = {"type": "git", "location": KIT, "name": "House", "use": "reference"}
        self.configure(self.project, kit)
        self.do("remove", "House")
        self.assertEqual(self.tree().keys(), {"app.py"})

    def test_a_removal_everywhere_prints_that_in_its_command(self) -> None:
        self.kit()
        self.installed()
        kit = {"type": "git", "location": KIT, "name": "kit", "use": "reference"}
        self.configure(self.home, kit)
        self.do("remove", "kit", "--all-projects")
        self.assertEqual(self.entries(self.home), [])

    def test_with_a_version_the_skills_go_with_the_last_entry(self) -> None:
        self.kit()
        self.git(self.server / "other/kit", "branch", "v1")
        kit = {"type": "git", "location": KIT, "name": "kit", "use": "reference"}
        self.configure(self.project, kit, {**kit, "ref": "v1"})
        self.installed()
        self.ok("remove", "kit", "--ref", "v1")
        self.assertEqual(list(self.record()["items"]), ["kit/skill:forms"])
        output = self.do("remove", "kit", "--ref", "HEAD")
        self.assertIn("Removed kit/skill:forms: 4 files deleted", output)
        self.assertEqual(self.tree().keys(), {"app.py"})


class TracesTests(Items):
    """What a run leaves beside the files that it is about."""

    def test_nothing_is_left_after_the_last_move(self) -> None:
        """Somebody can stop a run at any moment, also then."""
        folder = self.write(self.project, {f"{source_items.AGENT}/x": ""})
        with source_items._stage(folder) as stage:
            target = self.project / "new.txt"
            source_items._put(stage, target, b"x", runs=False, new=True)
            self.assertEqual(os.listdir(folder / source_items.AGENT), ["x"])

    def test_the_folder_of_an_older_version_goes(self) -> None:
        self.kit()
        self.write(self.project / source_items.STAGE, {"file": "half"})
        self.installed()
        self.assertFalse(os.path.lexists(self.project / source_items.STAGE))

    def test_files_are_on_the_disk_before_they_take_their_place(self) -> None:
        self.kit()
        synced: list[int] = []
        sync, replace = os.fsync, Path.replace

        def note(handle: int) -> None:
            synced.append(os.fstat(handle).st_ino)
            sync(handle)

        def move(path: Path, target: Path) -> Path:
            self.assertIn(path.stat().st_ino, synced, target)
            return replace(path, target)

        with (
            mock.patch.object(os, "fsync", note),
            mock.patch.object(Path, "replace", move),
        ):
            self.installed()
        self.assertEqual(len(synced), 7)  # with the record, the license and the consent

    def test_the_license_of_files_that_stayed_earlier(self) -> None:
        """Nobody knows later which files these were, so the text stays and says so."""
        self.kit()
        self.installed()
        self.write(self.project, {f"{FOLDER}/forms/SKILL.md": "mine\n"})
        self.do("remove", "kit")
        shutil.rmtree(self.project / FOLDER / "forms")
        self.installed()
        output = self.do("remove", "kit")
        self.assertIn("that stayed earlier; delete it when none is left: '", output)

    def test_looks_with_a_version_go_with_the_source(self) -> None:
        self.kit()
        self.git(self.server / "other/kit", "branch", "v1")
        other = self.home / "work/other"
        self.repository(other, {"a": ""})
        cache = self.home / ".cache/prime-agent-docs"
        self.ok("look", KIT, "--ref", "v1", repo=other)
        kept = os.listdir(cache)
        self.ok("look", KIT, "--ref", "v1")
        self.do("add", KIT, "--ref", "v1", "--skill", "forms")
        self.ok("look", KIT)
        self.do("remove", "kit")
        self.assertEqual(os.listdir(cache), kept)

    def test_a_look_that_a_component_needs_is_private_too(self) -> None:
        self.kit()
        words = mock.Mock(location=KIT, ref=None, repo=".")
        place = project_sources.find_place(KIT, None, self.project, self.project)
        before = os.umask(0o022)
        try:
            project_sources._fresh_look(words, place, self.project)
            self.assertEqual(os.umask(0o022), 0o022)
        finally:
            os.umask(before)
        store = project_sources.store_of(place, self.project)
        for path in (store, store / "texts", store / "texts/README.md"):
            self.assertEqual(path.stat().st_mode & 0o077, 0, path)


class CompareTests(Items):
    def test_a_point_stops_the_skill_until_it_has_an_answer(self) -> None:
        self.write(self.project, {"AGENTS.md": "Always use npm.\n"})
        self.files["skills/forms/SKILL.md"] = f"{FORMS}Never use npm, use pnpm.\n"
        self.kit()
        shown = self.ok("look", KIT)
        self.assertIn("1. [skill 'forms'] package manager", shown)
        output = self.ok("add", KIT, "--skill", "forms")
        self.assertNotIn("--apply", output)
        self.assertIn("Answer the points 1", output)
        self.assertIn(
            "no point 7", self.stops("add", KIT, "--skill", "forms", "--point", "7=x")
        )
        answer = '1=npm stays, don\'t use "pnpm" for $HOME in the skill forms'
        words = ("--skill", "forms", "--name", "tools", "--point", answer)
        done = self.do("add", KIT, *words)
        self.assertEqual(list(self.record()["items"]), ["tools/skill:forms"])
        self.assertIn("Write what the user decided into the project's AGENTS.md", done)
        self.assertIn(answer.partition("=")[2], done)

    def test_each_skill_of_a_large_source_is_compared(self) -> None:
        self.write(self.project, {"AGENTS.md": "Always use npm.\n"})
        for number in range(25):
            text = SKILL.format(name=f"s-{number}", about=f"Number {number}")
            self.files[f"skills/s-{number}/SKILL.md"] = f"{text}Never use npm.\n"
        self.kit()
        shown = self.ok("look", KIT)
        self.assertRegex(
            shown, r"and 1\d about skills, which the plan of each skill names"
        )
        output = self.ok("add", KIT, "--skill", "s-24")
        self.assertIn("[skill 's-24'] package manager", output)

    def test_the_look_names_every_skill_that_it_offers(self) -> None:
        for number in range(65):
            text = SKILL.format(name=f"s-{number:02}", about=f"Number {number}.")
            self.files[f"skills/s-{number:02}/SKILL.md"] = text
        kit = str(self.write(self.home / "kit", self.files))
        output = self.ok("look", kit)
        for text in ("it says: 'Number 4.'", "skill 's-50': 'Number 50.'", "'s-64'"):
            self.assertIn(text, output)
        self.assertIn("and 7 more skills: ", output)
        self.assertIn("Make ONE plan with all skills that would help", output)

    def test_no_skill_of_a_repository_is_left_out_without_a_word(self) -> None:
        for number in range(8):
            text = SKILL.format(name=f"s-{number}", about=f"Number {number}.")
            self.files[f"skills/s-{number}/SKILL.md"] = text
        self.files["AGENTS.md"] = self.files["docs/a.md"] = "# Text\n"
        self.kit()
        self.assertIn("skill 's-7'", self.ok("look", KIT))
        with mock.patch.object(project_sources, "MAX_SKILLS", 7):
            output = self.ok("look", KIT)
            self.assertIn("and 3 more skills, which were not read, in the", output)
            self.assertIn("'skills/s-7'. Would one of them help?", output)
            self.assertNotIn("Not read by this script", output)
            # The printed command leads to it, and then it can be planned.
            output = self.stops("add", KIT, "--skill", "s-7")
            found = re.search(r"`python3 \S+ (look .*?)`", output)
            assert found
            self.assertIn("skill 's-7'", self.ok(*shlex.split(found[1])))
            # One look for several, also for one that a look before had read.
            self.ok("look", KIT)
            words = ("add", KIT, "--skill", "s-6", "--skill", "s-7", "--skill", "forms")
            found = re.search(r"`python3 \S+ (look .*?)`", self.stops(*words))
            assert found
            self.assertIn("skills/forms,skills/s-6,skills/s-7", found[1])
            self.ok(*shlex.split(found[1]))
            self.do(*words)

    def test_a_skill_at_the_root_with_one_that_was_not_read(self) -> None:
        inner = SKILL.format(name="inner", about="Writes issues.")
        self.files = {
            "SKILL.md": SKILL.format(name="kit", about="How to build a kit."),
            ".claude/skills/inner/SKILL.md": inner,
            "LICENSE": MIT,
        }
        self.kit()
        self.ok("look", KIT)
        words = ("add", KIT, "--skill", "kit", "--skill", "inner")
        found = re.search(r"`python3 \S+ (look .*?)`", self.stops(*words))
        assert found
        self.ok(*shlex.split(found[1]))
        self.do(*words)

    def test_a_catalog_in_a_folder_with_a_dot_is_offered_when_asked_for(self) -> None:
        text = SKILL.format(name="linear", about="Writes issues")
        self.files = {"skills/.curated/linear/SKILL.md": text, "LICENSE": MIT}
        self.kit()
        output = self.ok("look", KIT)
        self.assertIn("such as 'skills/.curated/linear', mostly for", output)
        self.assertNotIn("skill 'linear'", output)
        output = self.stops("add", KIT, "--skill", "linear")
        found = re.search(r"`python3 \S+ (look .*?)`", output)
        assert found
        self.assertIn("skill 'linear'", self.ok(*shlex.split(found[1])))
        self.do("add", KIT, "--skill", "linear")
        self.assertTrue((self.project / FOLDER / "linear/SKILL.md").exists())
        for folder, paths, hidden in (
            ("a/b", [], False),
            (".agents/a", [], True),
            (".agents/a", ["docs"], True),
            (".agents/a", [".agents"], False),
            (".agents/.x/a", [".agents"], True),
            (".agents/a", [".agents/a/"], False),
            (".agents/ab", [".agents/a"], True),
        ):
            with self.subTest(folder=folder, paths=paths):
                self.assertEqual(project_sources._is_hidden(folder, paths), hidden)

    def test_rules_that_come_later_are_compared_with_an_installed_skill(self) -> None:
        self.files["skills/forms/SKILL.md"] = f"{FORMS}Never use npm, use pnpm.\n"
        self.kit()
        self.installed()
        rules = "# Conventions\n\n- Always use npm.\n- Never push.\n- You must ask.\n- Do not wait.\n"
        book = self.write(self.home / "handbook", {"conventions.md": rules})
        output = self.ok("look", str(book))
        self.assertIn("[rules] package manager", output)
        self.assertIn(f"project: {FOLDER}/forms/SKILL.md:6", output)

    def test_a_skill_does_not_contradict_itself(self) -> None:
        self.kit()
        self.installed()
        output = self.ok("look", KIT)
        self.assertIn("installed from it: kit/skill:forms", output)
        self.assertNotIn("a skill of this name exists", output)

    def test_checks_of_the_project_that_would_read_the_skill(self) -> None:
        self.kit(skills__forms__x_sh="")
        source = self.server / "other/kit"
        self.write(source, {"skills/forms/x.sh": "echo x\n"})
        self.git(source, "add", "-A")
        self.git(source, "commit", "-q", "-m", "x")
        self.ok("look", KIT)
        self.assertNotIn("scripts/check", self.ok("add", KIT, "--skill", "forms"))
        old = {
            "scripts/check_text.py": "def whitespace(): ...\n",
            "scripts/check": 'CHECKS = [("a", "shellcheck {*.sh}")]\n',
            "pyproject.toml": "[tool.ruff]\n",
        }
        self.write(self.project, old)
        output = self.ok("add", KIT, "--skill", "forms")
        row = "scripts/check is an older copy, and shellcheck would"
        for text in ("check_text.py is an older copy", "Ruff would", row):
            self.assertIn(text, output)
        self.assertIn(f"add {FOLDER}/forms to extend-exclude in pyproject.toml", output)
        for name in ("scripts/check_text.py", "scripts/check"):
            self.write(self.project, {name: f"{old[name]}# {RECORD}\n"})
        output = self.ok("add", KIT, "--skill", "forms")
        for text in ("check_text.py", "older copy"):
            self.assertNotIn(text, output)
        self.assertIn("`ruff format .` would change them", output)  # typed by hand
        self.assertIn("NOTE: Ruff would", self.do("add", KIT, "--skill", "forms"))

    def test_a_tool_that_only_a_makefile_calls(self) -> None:
        self.kit(**{"skills/forms/a.test.ts": "test()\n"})
        self.ok("look", KIT)
        said = "vitest: exclude: "
        for text, there in (
            ("test:\n\tnpx vitest run\n", True),
            ("test:\n\tnpx vitest run --exclude '.prime/**'\n", False),
            ("vitest:\n\techo x\n", False),
            ("test:\n\t# vitest\n\techo x\n", False),
        ):
            for name in ("Makefile", "justfile"):
                with self.subTest(text=text, name=name):
                    self.write(self.project, {name: text})
                    output = self.ok("add", KIT, "--skill", "forms")
                    self.assertEqual(said in output, there, output)
                    (self.project / name).unlink()

    def test_a_setting_in_a_comment_does_not_count(self) -> None:
        self.kit(**{"skills/forms/test_a.py": "def test_a(): ...\n"})
        self.ok("look", KIT)
        pytest, pyright = 'norecursedirs also with ".*"', 'exclude also with "**/.*"'
        for files, said, there in (
            (
                {"pytest.ini": "[pytest]\nnorecursedirs = a\n# testpaths = b\n"},
                *(pytest, True),
            ),
            ({"pytest.ini": "[pytest]\n# norecursedirs = a\n"}, pytest, False),
            (
                {
                    "pyrightconfig.json": '{\n  // "include": ["a"],\n  "exclude": ["b"]}'
                },
                *(pyright, True),
            ),
            (
                {"ruff.toml": "", "ty.toml": "# not .prime\na = 1\n"},
                "ty: exclude",
                True,
            ),
        ):
            with self.subTest(files=files):
                self.write(self.project, files)
                output = self.ok("add", KIT, "--skill", "forms")
                self.assertEqual(said in output, there, output)
                for name in files:
                    (self.project / name).unlink()

    def test_ruff_and_older_checks_are_named_for_each_skill(self) -> None:
        """The setting for one skill says nothing about the next one or other tools."""
        self.kit(
            **{"skills/other/a.py": "x=1\n", "skills/other/Dockerfile": "FROM x\n"}
        )
        self.ok("look", KIT)
        table = (
            'CHECKS = [\n    ("a", "hadolint {Dockerfile,*.Dockerfile,!x}", FAST),\n'
            '    ("b", "shellcheck {*.sh}", FAST),\n    ("c", "black .", FAST),\n]\n'
        )
        for setting, there in (
            (f'extend-exclude = ["{FOLDER}/forms"]', True),
            (f'extend-exclude = ["{FOLDER}/other/"]', False),
            ('exclude = ["**/.prime/**"]', False),
            ('exclude = ["a"] # .prime', True),
        ):
            with self.subTest(setting=setting):
                project = {"pyproject.toml": f"[tool.ruff]\n{setting}\n"}
                self.write(self.project, {"scripts/check": table, **project})
                output = self.ok("add", KIT, "--skill", "other")
                self.assertEqual("Ruff would" in output, there)
                self.assertIn("older copy, and hadolint would", output)
                self.assertIn("would leave out the project's own file too", output)
                self.assertIn("black: extend-exclude", output)

    def test_a_setting_that_replaces_a_default_is_named(self) -> None:
        self.kit(**{"skills/forms/test_a.py": "def test_a(): ...\n"})
        self.ok("look", KIT)
        pytest, pyright = 'norecursedirs also with ".*"', 'exclude also with "**/.*"'
        for files, pytest_too, pyright_too in (
            ({"pytest.ini": "[pytest]\nnorecursedirs = build dist\n"}, True, False),
            ({"pytest.ini": "[pytest]\nnorecursedirs = .* build\n"}, False, False),
            (
                {"pytest.ini": "[pytest]\nnorecursedirs = a\ntestpaths = b\n"},
                False,
                False,
            ),
            ({"pytest.ini": "[pytest]\naddopts = -q\n"}, False, False),
            ({"pyrightconfig.json": '{"exclude": ["build"]}'}, False, True),
            ({"pyrightconfig.json": '{"exclude": ["**/.*"]}'}, False, False),
            ({"pyrightconfig.json": '{"strict": ["a"]}'}, False, False),
            (
                {"pyrightconfig.json": '{"include": ["a"], "exclude": ["b"]}'},
                *(False, False),
            ),
            # These name the whole project, so that they leave nothing out.
            (
                {"pytest.ini": "[pytest]\nnorecursedirs = a\ntestpaths = .\n"},
                True,
                False,
            ),
            (
                {"pyrightconfig.json": '{"include": ["a", "./"], "exclude": ["b"]}'},
                *(False, True),
            ),
        ):
            with self.subTest(files=files):
                self.write(self.project, files)
                output = self.ok("add", KIT, "--skill", "forms")
                self.assertEqual(pytest in output, pytest_too, output)
                self.assertEqual(pyright in output, pyright_too, output)
                for name in files:
                    (self.project / name).unlink()
        # The setup writes the option into the row.
        self.write(
            self.project,
            {
                "pytest.ini": "[pytest]\nnorecursedirs = build\n",
                "scripts/check": 'CHECKS = [("tests", "pytest --ignore .prime"),\n'
                '("browser tests", "pytest tests/browser")]\n',
            },
        )
        self.assertNotIn(pytest, self.ok("add", KIT, "--skill", "forms"))

    def test_tools_that_would_read_the_skill_are_named_with_their_setting(self) -> None:
        more = {"skills/forms/a.test.ts": "test()\n", "skills/forms/x.py": "print(1)\n"}
        self.kit(**more)
        self.ok("look", KIT)
        said = "these tools of the project would report on files of the skill"
        self.assertNotIn(said, self.ok("add", KIT, "--skill", "forms"))
        rows = '("tests", "vitest run"),\n("packages", "deptry ."),\n'
        scripts = {
            "scripts": {"lint": "eslint .", "e2e": "x-playwright", "test": "vitest"}
        }
        self.write(
            self.project,
            {
                "scripts/check": f"CHECKS = [\n{rows}]\n",
                "package.json": json.dumps(scripts, indent=2),
            },
        )
        output = self.ok("add", KIT, "--skill", "forms")
        self.assertIn(said, output)
        for text in (
            'vitest: exclude: ["**/node_modules/**", "**/.prime/**"] in `test`',
            r'deptry: extend_exclude = ["\\.prime/"]',
            'eslint: { ignores: [".prime/"] }',
        ):
            self.assertIn(text, output)
        for tool in ("playwright: ", "jest: ", "black: "):
            self.assertNotIn(tool, output)
        self.write(
            self.project,
            {
                "scripts/check": 'CHECKS = [("a", "vitest --exclude \'.prime/**\'")]\n',
                "eslint.config.js": 'export default [{ ignores: [".prime/"] }]\n',
            },
        )
        self.assertNotIn(said, self.ok("add", KIT, "--skill", "forms"))
        # Only settings, because a Makefile or a hook calls the tool.
        (self.project / "scripts/check").unlink()
        knip = {"knip": {"ignoreIssues": {".prime/**": ["files"]}}, "jest": {"a": 1}}
        self.write(
            self.project,
            {
                "pyproject.toml": "[tool.black]\nline-length = 88\n[tool.x]\ntypes = 1\n",
                "package.json": json.dumps(knip),
                ".prettierignore": "dist/\n",
            },
        )
        output = self.ok("add", KIT, "--skill", "forms")
        self.assertIn("black: extend-exclude", output)
        self.assertIn("jest: testPath", output)
        for tool in ("knip: ", "ty: ", "eslint: ", "prettier: "):
            self.assertNotIn(tool, output)

    def test_tools_that_only_a_makefile_calls_are_named(self) -> None:
        self.kit(**{"skills/forms/x.py": "print(1)\n"})
        self.ok("look", KIT)
        for name, text, found in (
            ("Makefile", "lint:\n\tflake8 .\n", True),
            ("justfile", "lint:\n    uvx flake8 .\n", True),
            ("Makefile", "LINT = flake8\nlint:\n\t$(LINT) .\n", True),
            ("Makefile", "lint:\n\tflake8 --exclude .prime .\n", False),
            ("Makefile", "flake8:\n\tmake -C lint\n\t# flake8 .\n", False),
        ):
            with self.subTest(text=text):
                self.write(self.project, {name: text})
                output = self.ok("add", KIT, "--skill", "forms")
                self.assertEqual("flake8: extend-exclude = .prime" in output, found)
                (self.project / name).unlink()

    def test_projects_of_vitest_take_over_no_settings_by_themselves(self) -> None:
        """As Vitest 3.2.7, 4.1.12 and 5.1.2 do it: the last extends by default."""
        self.kit(**{"skills/forms/a.test.ts": "test()\n"})
        self.ok("look", KIT)
        out = 'exclude: ["**/node_modules/**", "**/.prime/**"]'
        for version, projects, found in (
            ("^3.2.0", '[{ test: { name: "unit" } }]', True),
            ("^4.1.0", '["packages/*", { test: { name: "unit" } }]', True),
            ("^3.2.0", "[{ extends: true, test: {} }]", False),
            ("^3.2.0", f"[{{ test: {{ {out} }} }}]", False),
            ("^3.2.0", '["packages/*"]', False),
            ("^5.1.0", '[{ test: { name: "unit" } }]', False),
        ):
            for config in (
                f"{out}, projects: {projects}",
                f"projects: {projects}, {out}",
            ):
                config = f"export default {{ test: {{ {config} }} }}"
                package = {"devDependencies": {"vitest": version}}
                files = {
                    "vitest.config.ts": config,
                    "package.json": json.dumps(package),
                }
                self.write(self.project, files)
                output = self.ok("add", KIT, "--skill", "forms")
                said = f"vitest: {out} in `test`, also in each of its `projects`"
                self.assertEqual(said in output, found, output)
                self.assertEqual("vitest: " in output, found)


class WebsiteTests(Items):
    def test_a_website_has_no_skills(self) -> None:
        place = project_sources.Place(
            {"type": "url", "location": "https://docs.example"}
        )
        store = project_sources.store_of(place, self.project)
        state = {"version": 2, "time": 9e9, "entry": place.entry, "skills": []}
        self.write(store, {".git/look.json": json.dumps(state)})
        with mock.patch.object(project_sources.time, "time", return_value=9e9):
            output = self.stops("add", "https://docs.example", "--skill", "forms")
        self.assertIn("not from a website", output)


if __name__ == "__main__":
    unittest.main()
