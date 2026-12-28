"""Tests for library.py: python3 -B -m unittest test_library"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import library  # noqa: E402

SKILL = "---\nname: {}\ndescription: {}\n---\nRun `scripts/add.py A B`.\n"
CODE = "import sys\nprint(int(sys.argv[1]) + int(sys.argv[2]))\n"
TEST = """import subprocess, sys, unittest
from pathlib import Path

def add(*args):
    script = Path(__file__).with_name("add.py")
    return subprocess.run([sys.executable, script, *args], capture_output=True, text=True)

class T(unittest.TestCase):
    def test_sum(self):
        self.assertEqual(add("40", "2").stdout, "42\\n")

    def test_wrong_input(self):
        self.assertNotEqual(add("x", "2").returncode, 0)
"""


class LibraryTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.home, self.project = self.tmp / "home", self.tmp / "project"
        (self.project / ".git").mkdir(parents=True)
        (self.project / "src").mkdir()
        self.home.mkdir()
        patch = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.project / "src")

    def save(self, name="add-numbers", base=None, text=None, code=CODE, test=TEST):
        folder = (base or self.home) / ".prime/agent/skills" / name
        (folder / "scripts").mkdir(parents=True, exist_ok=True)
        text = text or "Adds two numbers. Use when numbers must be added."
        (folder / "SKILL.md").write_text(SKILL.format(name, text))
        (folder / "scripts/add.py").write_text(code)
        if test:
            (folder / "scripts/test_add.py").write_text(test)
        return folder

    def run_main(self, *args: str, code: int = 0) -> str:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            self.assertEqual(library.main(list(args)), code, out.getvalue())
        return out.getvalue()

    def test_the_skills_of_the_setup_are_known(self) -> None:
        ours = sorted(path.parent.name for path in HERE.parent.glob("*/SKILL.md"))
        self.assertLessEqual(set(library.SETUP_SKILLS), set(ours))
        self.save("project-docs")
        self.assertIn("is empty", self.run_main())
        self.assertIn(
            "comes with the setup", self.run_main("remove", "project-docs", code=1)
        )

    def test_list_and_show_name_what_a_script_does_and_its_state(self) -> None:
        folder = self.save()
        self.save("only-here", self.project)
        self.save(
            "add-numbers", self.project, text="The project's own. Use when adding."
        )
        # What nobody checked is a skill of its own, not a script of the library.
        listed = self.run_main("list").splitlines()
        self.assertIn("is empty", listed[0])
        self.assertRegex(listed[1], r"^Other skills .*: add-numbers, only-here$")
        for name in ("only-here", "add-numbers"):
            self.run_main("check", name)
        self.save("of-the-user")
        lines = self.run_main("list").splitlines()
        self.assertEqual(lines[0], "Script library, 2 in it:")
        self.assertIn("- add-numbers (for this project, checked 2", lines[1])
        self.assertIn("): The project's own. Use when adding.", lines[1])
        self.assertIn("- only-here (for this project, checked 2", lines[2])
        self.assertRegex(lines[3], r"^Other skills .*: of-the-user$")
        os.chdir(self.home)
        self.run_main("check", "add-numbers")
        self.assertIn("- add-numbers (for all projects,", self.run_main())
        shown = self.run_main("show", "add-numbers")
        self.assertIn(str(folder), shown)
        self.assertIn("SKILL.md, scripts/add.py, scripts/test_add.py", shown)
        self.assertIn("Run `scripts/add.py A B`.", shown)
        self.assertIn("did you mean add-numbers?", self.run_main("show", "add", code=1))

    def test_a_check_counts_for_exactly_these_files(self) -> None:
        folder = self.save()
        self.assertIn("(2 tests passed)", self.run_main("check", "add-numbers"))
        self.assertRegex(
            self.run_main(), r"for all projects, checked \d{4}-\d\d-\d\d\)"
        )
        self.assertEqual(sorted(p.name for p in folder.iterdir())[0], ".checked")
        (folder / "scripts/add.py").write_text(CODE + "# later\n")
        self.assertIn("changed or failed since its last check", self.run_main())

    def test_a_script_with_hyphens_as_the_guide_names_it(self) -> None:
        folder = self.save()
        for old, new in (("add", "add-numbers"), ("test_add", "test_add-numbers")):
            (folder / f"scripts/{old}.py").rename(folder / f"scripts/{new}.py")
        test = folder / "scripts/test_add-numbers.py"
        test.write_text(TEST.replace("add.py", "add-numbers.py"))
        (folder / "scripts/test_more.sh").write_text("true\n")
        self.assertIn("(3 tests passed)", self.run_main("check", "add-numbers"))
        (folder / "scripts/test_more.sh").write_text("false\n")
        self.assertIn(
            "failed in test_more.sh", self.run_main("check", "add-numbers", code=1)
        )

    def test_templates_of_a_starter_are_not_run_as_tests(self) -> None:
        folder = self.save("start-blood")
        (folder / "assets/tests").mkdir(parents=True)
        (folder / "assets/tests/test_app.py").write_text("import blood_app\n")
        (folder / "assets/Dockerfile").write_text(
            "WORKDIR /home/node/app\nRUN --mount=type=cache,target=/root/.cache/uv x\n"
        )
        self.assertIn("(2 tests passed)", self.run_main("check", "start-blood"))
        # They belong to the check all the same.
        (folder / "assets/ci.yml").write_text("run: /home/runner-jane/build\n")
        self.assertIn("changed or failed since", self.run_main())
        failed = self.run_main("check", "start-blood", code=1)
        self.assertIn("assets/ci.yml:1 names a home folder", failed)

    def test_what_is_not_general_or_not_tested_fails(self) -> None:
        good = "Adds. Use when adding."
        cases = (
            (
                {"test": ""},
                "it has code but no test; write scripts/test_add_numbers.py",
            ),
            ({"test": "def test_a():\n    pass\n"}, "no test ran"),
            ({"code": CODE.replace("+", "-")}, "a test failed"),
            (
                {"test": TEST + "Path(__file__).with_name('x').write_text('')\n"},
                "change",
            ),
            (
                {"code": CODE + "open('/home/jane/app/data.csv')\n"},
                "add.py:3 names a home",
            ),
            (
                {"code": CODE + f"TOKEN = '{'abc123' * 3}'\n"},
                "add.py:3 looks like a sec",
            ),
            ({"text": "Adds two numbers."}, "Use when"),
            ({"text": "Adds: two. Use when adding."}, "in double quotes"),
            ({"text": '"Adds "two". Use when adding."'}, "inside double quotes"),
            ({"text": '"Adds \\d+. Use when adding."'}, "inside double quotes"),
            ({"text": "'Adds the user's. Use when adding.'"}, "in double quotes"),
            ({"text": "Adds. Use when adding:"}, "in double quotes"),
            ({"text": "> Adds. Use when adding."}, "in double quotes"),
            ({"text": "Adds.\n\tUse when adding."}, "after a tab"),
            ({"test": "import data\n" + TEST}, "a test failed"),
        )
        (self.project / "src/data.py").write_text("")
        for changed, expected in cases:
            with self.subTest(expected=expected):
                folder = self.save()
                self.run_main("check", "add-numbers")
                (folder / "scripts/test_add.py").unlink()
                self.save(**{"text": good, **changed})
                self.assertIn(expected, self.run_main("check", "add-numbers", code=1))
                # It stays in the library, but it no longer counts as checked.
                self.assertRegex(
                    self.run_main(), r"- add-numbers \(.*, changed or failed"
                )
                library.shutil.rmtree(folder)

    def test_a_script_of_one_project_may_name_folders_but_no_secrets(self) -> None:
        paths = CODE + f"PLACES = '/home/jane/app {self.home}/x 10.1.2.3'\n"
        self.save("only-here", self.project, code=paths)
        self.assertIn("is ready for this project", self.run_main("check", "only-here"))
        self.save(code=paths)
        failed = self.run_main("check", "add-numbers", code=1)
        self.assertIn("add.py:3 names a home folder", failed)
        secret = CODE + f"TOKEN = '{'abc123' * 3}'\n"
        for name, base in (("only-here", self.project), ("add-numbers", self.home)):
            with self.subTest(name=name):
                self.save(name, base, code=secret)
                failed = self.run_main("check", name, code=1)
                self.assertIn("add.py:3 looks like a secret", failed)

    def test_a_script_that_moves_to_all_projects_is_checked_again(self) -> None:
        paths = CODE + "PLACE = '/home/jane/app'\n"
        own = self.save("only-here", self.project, code=paths)
        self.run_main("check", "only-here")
        shared = self.home / ".prime/agent/skills/only-here"
        shared.parent.mkdir(parents=True, exist_ok=True)
        own.rename(shared)
        self.assertIn("(for all projects, changed or failed", self.run_main())
        self.run_main("check", "only-here", code=1)
        # The other way it stays checked, and so does one with an older stamp.
        self.save()
        self.run_main("check", "add-numbers")
        folder = self.home / ".prime/agent/skills/add-numbers"
        stamp = json.loads((folder / library.STAMP).read_text())
        self.assertEqual(stamp.pop("for"), "all projects")
        library.shutil.copytree(folder, own.with_name("add-numbers"))
        self.assertIn("add-numbers (for this project, checked 2", self.run_main())
        library.shutil.rmtree(own.with_name("add-numbers"))
        (folder / library.STAMP).write_text(json.dumps(stamp))
        self.assertIn("add-numbers (for all projects, checked 2", self.run_main())

    def test_descriptions_in_other_forms(self) -> None:
        for text, expected in (
            ('"Adds: two. Use when adding."', "Adds: two. Use when adding."),
            (r'"Adds \"two\". Use when adding."', 'Adds "two". Use when adding.'),
            ("'The user''s sum. Use when adding.'", "The user's sum. Use when adding."),
            (">-\n  Adds two.\n  Use when adding.", "Adds two. Use when adding."),
            ("Adds two.\n  Use when adding.", "Adds two. Use when adding."),
        ):
            self.save(text=text)
            self.run_main("check", "add-numbers")
            self.assertIn(f"): {expected}\n", self.run_main())

    def test_a_removed_script_can_come_back(self) -> None:
        folder = self.save()
        self.run_main("check", "add-numbers")
        removed = self.run_main("remove", "add-numbers")
        self.assertIn('search("add-numbers", "memory"', removed)
        self.assertFalse(folder.exists())
        listed = self.run_main()
        self.assertIn("is empty", listed)
        self.assertIn("brings one back: add-numbers\n", listed)
        self.save(text="A new one. Use when adding.")
        self.assertIn("has another", self.run_main("restore", "add-numbers", code=1))
        # Removing the new one keeps the earlier one.
        removed = self.run_main("remove", "add-numbers")
        self.assertIn("`restore add-numbers-2` brings it back", removed)
        self.run_main("restore", "add-numbers")
        self.assertIn("checked 2", self.run_main())
        self.run_main("remove", "add-numbers")
        self.assertIn(
            "Restored add-numbers.", self.run_main("restore", "add-numbers-2")
        )
        self.assertIn("A new one.", self.run_main("show", "add-numbers"))
        self.run_main("remove", "add-numbers")
        library.shutil.rmtree(library._removed_folder())
        self.assertIn(
            "there are: none", self.run_main("restore", "add-numbers", code=1)
        )
        self.assertIn("no removed", self.run_main("restore", "../skills", code=1))
        self.save("My_Script")  # Prime Agent loads such a name too
        self.run_main("remove", "My_Script")
        self.assertIn("Restored My_Script", self.run_main("restore", "My_Script"))
        folder = self.home / ".prime/agent/skills/My_Script"
        self.assertFalse((folder / library.REMOVED).exists())

    def test_removing_a_link_leaves_its_target(self) -> None:
        target = self.save("add-numbers", self.tmp / "elsewhere")
        link = self.home / ".prime/agent/skills/add-numbers"
        link.parent.mkdir(parents=True)
        link.symlink_to(target)
        self.assertIn("Removed the link", self.run_main("remove", "add-numbers"))
        self.assertTrue((target / "SKILL.md").exists())
        self.assertFalse(link.is_symlink())

    def test_the_stamp_is_not_trusted_blindly(self) -> None:
        folder = self.save()
        for text in ("{", "[]", json.dumps({"files": "x", "on": "2026-01-01"})):
            (folder / ".checked").write_text(text)
            self.assertIn("changed or failed since", self.run_main())


if __name__ == "__main__":
    unittest.main()
