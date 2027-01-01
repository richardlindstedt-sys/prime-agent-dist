#!/usr/bin/env python3
"""The table that decides what an update does with each file, for every state."""

from __future__ import annotations

import re
import time
import unittest
from itertools import product

import file_fates as f
import source_items

SOURCES = (f.SAME, f.CHANGED, f.ADDED, f.DROPPED, f.NEVER)
PLACES = (f.GONE, f.ODD, f.OLD, f.NEW, f.OTHER, f.SIBLING)
ANSWERS = ("", f.MINE, f.SOURCE, f.MERGED)
BOTH = (False, True)


def states():  # type: ignore[no-untyped-def]
    yield from product(BOTH, SOURCES, PLACES, BOTH, BOTH, BOTH, ANSWERS)


class FateTest(unittest.TestCase):
    def test_the_rows_of_the_table(self) -> None:
        """(recorded, source, here, skill, main, needed, answer): (row, act, entry)."""
        table = {
            (True, f.CHANGED, f.GONE): (2, f.LEAVE, f.RENEW),
            (True, f.SAME, f.GONE): (2, f.LEAVE, f.RENEW),
            (True, f.DROPPED, f.GONE): (2, f.LEAVE, f.FORGET),
            (True, f.SAME, f.GONE, False, False, False, f.SOURCE): (
                2,
                f.WRITE,
                f.RENEW,
            ),
            (True, f.CHANGED, f.ODD): (3, f.STOP, f.KEEP),
            (True, f.DROPPED, f.ODD): (3, f.STOP, f.KEEP),
            (True, f.CHANGED, f.ODD, False, False, False, f.SOURCE): (
                3,
                f.STOP,
                f.KEEP,
            ),
            (True, f.CHANGED, f.ODD, False, False, False, f.MINE): (
                3,
                f.LEAVE,
                f.RENEW,
            ),
            (True, f.SAME, f.ODD): (4, f.LEAVE, f.KEEP),
            (True, f.SAME, f.OLD): (4, f.LEAVE, f.KEEP),
            (True, f.SAME, f.OTHER): (4, f.LEAVE, f.KEEP),
            (True, f.SAME, f.OTHER, False, False, False, f.SOURCE): (
                4,
                f.WRITE,
                f.KEEP,
            ),
            (False, f.SAME, f.OTHER): (4, f.LEAVE, f.FORGET),
            (False, f.SAME, f.NEW): (4, f.LEAVE, f.FORGET),
            (False, f.SAME, f.GONE): (5, f.WRITE, f.RENEW),
            (False, f.ADDED, f.GONE): (5, f.WRITE, f.RENEW),
            (False, f.ADDED, f.NEW): (6, f.LEAVE, f.RENEW),
            (False, f.ADDED, f.OTHER): (6, f.LEAVE, f.FORGET),
            (False, f.ADDED, f.ODD): (6, f.LEAVE, f.FORGET),
            (False, f.ADDED, f.OTHER, False, True): (6, f.STOP, f.FORGET),
            (False, f.ADDED, f.SIBLING): (6, f.STOP, f.FORGET),
            (True, f.CHANGED, f.NEW): (7, f.LEAVE, f.RENEW),
            (True, f.CHANGED, f.OLD): (8, f.WRITE, f.RENEW),
            (True, f.CHANGED, f.OLD, False, False, False, f.MINE): (
                8,
                f.LEAVE,
                f.RENEW,
            ),
            (True, f.DROPPED, f.OLD, True): (9, f.DELETE, f.FORGET),
            (True, f.DROPPED, f.OLD, True, False, False, f.MINE): (
                9,
                f.LEAVE,
                f.FORGET,
            ),
            (True, f.DROPPED, f.OLD): (10, f.LEAVE, f.FORGET),
            (True, f.DROPPED, f.OLD, False, False, True): (10, f.ASK, f.KEEP),
            (True, f.DROPPED, f.OLD, False, False, True, f.MINE): (
                10,
                f.LEAVE,
                f.FORGET,
            ),
            (True, f.DROPPED, f.OLD, False, False, True, f.SOURCE): (
                10,
                f.DELETE,
                f.FORGET,
            ),
            (True, f.DROPPED, f.OTHER): (11, f.LEAVE, f.FORGET),
            (True, f.DROPPED, f.OTHER, True): (11, f.LEAVE, f.FORGET),
            (True, f.NEVER, f.OTHER, True): (11, f.LEAVE, f.FORGET),
            (True, f.CHANGED, f.OTHER): (12, f.ASK, f.KEEP),
            (True, f.CHANGED, f.OTHER, False, False, False, f.MINE): (
                12,
                f.LEAVE,
                f.RENEW,
            ),
            (True, f.CHANGED, f.OTHER, False, False, False, f.SOURCE): (
                12,
                f.WRITE,
                f.RENEW,
            ),
            (True, f.CHANGED, f.OTHER, False, False, False, f.MERGED): (
                12,
                f.MERGE,
                f.RENEW,
            ),
        }
        for state, wanted in table.items():
            with self.subTest(state=state):
                self.assertEqual(f.fate(*state), wanted)

    def test_nothing_of_the_user_goes_without_an_answer(self) -> None:
        for state in states():
            recorded, source, here, _, _, _, answer = state
            row, act, entry = f.fate(*state)
            with self.subTest(state=state):
                if here in (f.OTHER, f.SIBLING) and answer not in (f.SOURCE, f.MERGED):
                    self.assertNotIn(act, (f.WRITE, f.DELETE, f.MERGE))
                if here == f.ODD or answer == f.MINE:
                    self.assertNotIn(act, (f.WRITE, f.DELETE, f.MERGE))
                if not recorded and here != f.GONE:
                    self.assertIn(act, (f.LEAVE, f.STOP))
                if act == f.DELETE:
                    self.assertIn(source, (f.DROPPED, f.NEVER))
                    self.assertEqual(entry, f.FORGET)
                if act in (f.WRITE, f.MERGE):
                    self.assertIn(source, (f.SAME, f.CHANGED, f.ADDED))
                if act in (f.ASK, f.STOP):
                    self.assertIn(entry, (f.KEEP, f.FORGET))
                    self.assertFalse(recorded and entry == f.FORGET)
                if entry == f.RENEW:
                    self.assertIn(source, (f.SAME, f.CHANGED, f.ADDED))

    def test_every_question_has_answers(self) -> None:
        for state in states():
            *rest, answer = state
            if f.fate(*state).act == f.ASK:
                self.assertIn(answer, ("", f.MERGED))
                for better in (f.MINE, f.SOURCE):
                    self.assertNotIn(f.fate(*rest, better).act, (f.ASK, f.STOP))


class TextTest(unittest.TestCase):
    OLD = (
        'import { Button } from "@/registry/ui/button"\n'
        'import { cn } from "@/lib/utils"\n\nexport const A = 1\n'
    ).encode()

    def test_other_addresses_in_imports_are_no_change(self) -> None:
        here = self.OLD.replace(b"@/registry/ui/button", b"@/components/ui/button")
        words = f.spelling("a.tsx", self.OLD, here)
        self.assertEqual(
            words,
            {
                "@/registry/ui/button": "@/components/ui/button",
                "@/lib/utils": "@/lib/utils",
            },
        )
        new = self.OLD.replace(b"A = 1", b"A = 2")
        self.assertEqual(
            f.spelled("a.tsx", new, words or {}), here.replace(b"A = 1", b"A = 2")
        )
        self.assertEqual(f.spelling("a.tsx", self.OLD, self.OLD), {})

    def test_any_other_change_is_one(self) -> None:
        for here in (
            self.OLD.replace(b"A = 1", b"A = 3"),
            self.OLD.replace(b"{ Button }", b"{ Button as B }"),
            self.OLD.replace(b'import { cn } from "@/lib/utils"\n', b""),
            self.OLD + b'import "x"\n',
            self.OLD.replace(b'"@/registry/ui/button"', b"'@/components/ui/button'"),
        ):
            self.assertIsNone(f.spelling("a.tsx", self.OLD, here), here)

    def test_python_and_styles(self) -> None:
        old = b"from kit.forms import Field\nimport os\nfrom kit import forms\n"
        here = b"from app.forms import Field\nimport os\nfrom kit import forms\n"
        self.assertEqual(
            (f.spelling("a.py", old, here) or {}).get("kit.forms"), "app.forms"
        )
        old = b'@import "./base.css";\n'
        self.assertEqual(
            f.spelling("a.css", old, b'@import "./other.css";\n'),
            {"./base.css": "./other.css"},
        )

    def test_line_ends(self) -> None:
        self.assertEqual(
            f.spelling("a.tsx", self.OLD, self.OLD.replace(b"\n", b"\r\n")), {}
        )
        self.assertEqual(f.with_ends_of(b"a\nb\n", b"x\r\ny\r\n"), b"a\r\nb\r\n")
        self.assertEqual(f.with_ends_of(b"a\nb\n", b"x\r\ny\n"), b"a\nb\n")
        self.assertEqual(f.with_ends_of(b"a\r\nb\r\n", b"x\ny\n"), b"a\nb\n")
        self.assertEqual(f.with_ends_of(b"\x00\n", b"x\r\n"), b"\x00\n")

    def test_a_merge_has_both_changes(self) -> None:
        old = b"one\ntwo\nthree\nfour\nfive\nsix\n"
        here, new = old.replace(b"one", b"ONE"), old.replace(b"six", b"SIX")
        both = f.merged(old, here.replace(b"\n", b"\r\n"), new)
        self.assertEqual(both, (b"ONE\ntwo\nthree\nfour\nfive\nSIX\n", 0))
        f.check_result(both[0] if both else b"", (old, here, new), "a")

    def test_a_merge_that_nobody_finished_is_refused(self) -> None:
        # The text has the usual marks itself, so longer ones are needed.
        old = b"Title\n=======\n<<<<<<< this\nx\n"
        here, new = old.replace(b"x", b"here"), old.replace(b"x", b"new")
        both = f.merged(old, here, new)
        self.assertIsNotNone(both)
        data, conflicts = both or (b"", 0)
        self.assertEqual(conflicts, 1)
        with self.assertRaisesRegex(source_items.Problem, "still has a mark"):
            f.check_result(data, (old, here, new), "a")
        f.check_result(here, (old, here, new), "a")
        for bad in (b"", b" \n", b"\x00"):
            with self.assertRaises(source_items.Problem):
                f.check_result(bad, (old, here, new), "a")

    def test_a_row_of_marks_that_is_too_long_for_git(self) -> None:
        long = b"<" * 2000 + b"\n"
        for texts in ((b"a\n", b"b\n", long), (long, b"b\n" + long, b"c\n" + long)):
            self.assertIsNone(f.merged(*texts))

    def test_what_is_no_text_is_not_merged(self) -> None:
        self.assertIsNone(f.merged(b"\x00a", b"\x00b", b"\x00c"))


class AddressTest(unittest.TestCase):
    """The address of an import is changed, and no other word of its line."""

    def test_a_name_like_its_package(self) -> None:
        words = {"clsx": "@/lib/mine"}
        for text in (
            'import clsx from "clsx";',
            "import { a, clsx } from 'clsx'; const x = clsx(a);",
            '/* clsx */ import {clsx} from"clsx";import b from "clsx"',
            'const clsx = require("clsx"); export * from "clsx"',
            'import clsx from "clsx/lite"; import { a } from "clsx"',
        ):
            goal = re.sub("(['\"])clsx(?=['\"])", r"\1@/lib/mine", text)
            with self.subTest(text):
                self.assertEqual(
                    f.spelled("a.tsx", text.encode(), words), goal.encode()
                )
                found = f.spelling("a.tsx", text.encode(), goal.encode())
                self.assertEqual((found or {}).get("clsx"), "@/lib/mine")
        python = b"import kit\nfrom kit import kit  # kit\nfrom kit import (kit, a)\n"
        self.assertEqual(
            f.spelled("a.py", python, {"kit": "app.kit"}),
            b"import app.kit\nfrom app.kit import kit  # kit\n"
            b"from app.kit import (kit, a)\n",
        )
        style = b".kit{background:url(kit)}"
        self.assertEqual(
            f.spelled("a.css", style, {"kit": "./b"}), b".kit{background:url(./b)}"
        )

    def test_two_addresses_change_places(self) -> None:
        text = b'import "a/x"; import "b/y"; import "a/x";'
        self.assertEqual(
            f.spelled("a.ts", text, {"a/x": "b/y", "b/y": "a/x"}),
            b'import "b/y"; import "a/x"; import "b/y";',
        )

    def test_a_text_that_cannot_be_changed_exactly(self) -> None:
        text = b'const a = "clsx"; import b from "clsx"'
        self.assertIsNone(f.spelled("a.tsx", text, {"clsx": "@/lib/mine"}))
        self.assertEqual(f.spelled("a.tsx", text, {"zod": "@/lib/mine"}), text)

    def test_a_line_with_thousands_of_imports(self) -> None:
        old = "".join(f'import "a/{number}";' for number in range(20_000)).encode()
        here = old.replace(b"a/", b"b/")
        start = time.monotonic()
        words = f.spelling("a.js", old, here) or {}
        self.assertEqual(len(words), 20_000)
        self.assertEqual(f.spelled("a.js", old, words), here)
        self.assertLess(time.monotonic() - start, 20)


if __name__ == "__main__":
    unittest.main()
