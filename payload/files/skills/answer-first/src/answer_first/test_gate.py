"""Tests for gate.py: python3 -B -m unittest test_gate"""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
gate = importlib.import_module("answer_first.gate")

# Runs cells as the kernel of Prime Agent does: one code object for the statements and
# one for a last expression, both with the cell's name, and the code in linecache.
KERNEL = """
import ast, json, linecache, sys

def run(number, code):
    name = f"<cell-{number}>"
    linecache.cache[name] = (len(code), None, code.splitlines(True), name)
    tree = ast.parse(code)
    last = tree.body.pop() if isinstance(tree.body[-1], ast.Expr) else None
    parts = [compile(tree, name, "exec")]
    if last:
        parts.append(compile(ast.Expression(last.value), name, "eval"))
    try:
        for part in parts:
            eval(part, globals())
    except BaseException as error:
        print("STOPPED", type(error).__name__)

sys.path.insert(0, sys.argv[1])
if sys.argv[3]:  # a new kernel of an old session gets its modules with its state
    import answer_first
for number, code in enumerate(json.loads(sys.argv[2]), 1):
    run(number, code)
"""


class GateTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.record = Path(folder.name) / "sessions/one.jsonl"
        self.record.parent.mkdir()
        self.last: str | None = None
        self.rows = 0
        self.cells = 1  # Prime Agent's own, which imports the gate
        self.gate = gate.Gate(gate.Session(self.record))
        self.add({"type": "session", "version": 3})

    def add(self, record: dict, parent: str | None = None) -> str:
        self.rows += 1
        name = f"row{self.rows}"
        row = {"id": name, "parentId": parent or self.last, **record}
        with self.record.open("a", encoding="utf-8") as file:
            file.write(json.dumps(row) + "\n")
        self.last = name
        return name

    def message(self, role: str, *content: dict, parent: str | None = None) -> str:
        message = {"role": role, "content": list(content)}
        return self.add({"type": "message", "message": message}, parent)

    def user(self, text: str, parent: str | None = None) -> str:
        return self.message("user", {"type": "text", "text": text}, parent=parent)

    def reply(self, text: str = "", *codes: str) -> None:
        """A reply of the agent: what it thinks, its text and its cells."""
        shown = [{"type": "text", "text": text}] if text else []
        calls = [
            {"type": "toolCall", "name": "python_repl", "arguments": {"code": code}}
            for code in codes
        ]
        self.message("assistant", {"type": "thinking", "thinking": "…"}, *shown, *calls)

    def run_cell(self, code: str = "work()") -> str | None:
        self.cells += 1
        return self.gate.check(self.cells, code)

    def step(self, text: str = "", code: str = "work()") -> str | None:
        """A reply with one cell, which runs."""
        self.reply(text, code)
        try:
            return self.run_cell(code)
        finally:
            self.message("toolResult", {"type": "text", "text": "ok"})

    def start_work(self) -> None:
        self.user("Build the map.")
        self.assertIsNone(self.step())
        self.assertIsNone(self.step())

    def test_the_first_request_needs_no_answer_before_the_work(self) -> None:
        self.start_work()

    def test_a_message_during_work_stops_the_next_cell_until_a_text(self) -> None:
        self.start_work()
        self.user("its cool to see the clouds. what do you think?")
        with self.assertRaises(gate.AnswerFirst) as caught:
            self.step()
        said = str(caught.exception)
        self.assertIn("did NOT run", said)
        self.assertIn('"its cool to see the clouds. what do you think?"', said)
        self.assertIn("change nothing on that point until they decide", said)
        self.assertIsNone(self.step("I would leave them: they belong there."))
        self.assertIsNone(self.step())

    def test_a_text_before_the_message_is_no_answer(self) -> None:
        self.user("Build the map.")
        self.assertIsNone(self.step("I build the map."))
        self.user("Why is the sea grey?")
        with self.assertRaises(gate.AnswerFirst):
            self.step()

    def test_an_answer_in_the_same_reply_gets_one_reminder(self) -> None:
        self.start_work()
        self.user("what do you think?")
        reminder = self.step("Looking into it.")
        self.assertIn("what do you think?", reminder or "")
        self.assertIn("change nothing on that point until they decide", reminder or "")
        self.assertIsNone(self.step())
        self.user("And the harbour?")
        self.assertIn("harbour", self.step("It is next.") or "")

    def test_a_new_kernel_does_not_repeat_the_reminder(self) -> None:
        self.start_work()
        self.user("what do you think?")
        self.assertIsNotNone(self.step("I would leave it."))
        self.gate = gate.Gate(gate.Session(self.record))
        self.assertIsNone(self.step())

    def test_several_cells_with_an_answer_get_one_reminder(self) -> None:
        self.start_work()
        self.user("what do you think?")
        self.reply("I would leave it.", "one()", "two()")
        self.assertIsNotNone(self.run_cell("one()"))
        self.assertIsNone(self.run_cell("two()"))

    def test_a_model_that_never_answers_is_not_stopped_for_good(self) -> None:
        self.start_work()
        self.user("Why is the sea grey?")
        for _ in range(gate.BLOCKS):
            with self.assertRaises(gate.AnswerFirst):
                self.step()
        self.assertIsNone(self.step())
        self.user("Hello?")  # the next message counts again
        with self.assertRaises(gate.AnswerFirst):
            self.step()

    def test_all_cells_of_one_reply_are_stopped_together(self) -> None:
        self.start_work()
        self.user("Stop the import, it is wrong.")
        codes = [f"part({number})" for number in range(gate.BLOCKS + 2)]
        self.reply("", *codes)
        for code in codes:
            with self.assertRaises(gate.AnswerFirst):
                self.run_cell(code)

    def test_messages_that_came_together_are_all_named(self) -> None:
        self.start_work()
        self.user("The harbour is missing.")
        self.user("And what about the night?")
        with self.assertRaises(gate.AnswerFirst) as caught:
            self.step()
        said = str(caught.exception)
        self.assertLess(said.index("harbour"), said.index("the night"))

    def test_keys_and_long_messages_are_not_repeated(self) -> None:
        self.start_work()
        key = "sk-" + "a1B2" * 10
        self.user(f"use\n{key} for the map " + "and then some more " * 20)
        with self.assertRaises(gate.AnswerFirst) as caught:
            self.step()
        said = str(caught.exception)
        self.assertNotIn(key[:12], said)
        self.assertIn('"use … for the map', said)
        self.assertLess(len(said), 1000)
        for secret in (
            "hunter2-" + "Xy9",
            "postgres://" + "me:pw" + "@db/x",
            "me@example.org",
        ):
            self.user(f"log in with {secret} now")
            with self.assertRaises(gate.AnswerFirst) as caught:
                self.step()
            self.assertNotIn(secret, str(caught.exception))
            self.assertIn("log in with … now", str(caught.exception))

    def test_only_an_opinion_waits_for_a_decision(self) -> None:
        """A question for a reason must not hold up what the user ordered."""
        question, opinion, order, stop = gate.RULE.split("\n")
        self.assertIn("why", question)
        self.assertIn("go on with your work", question)
        self.assertNotIn("decide", question + order + stop)
        self.assertIn("what you think", opinion)
        self.assertIn("change nothing on that point until they decide", opinion)

    def test_a_stop_names_the_goal_that_would_wake_the_agent(self) -> None:
        self.start_work()
        self.user("stop for now, i will continue tomorrow")
        said = self.step("I stop here.") or ""
        self.assertIn("whole task to rest", said)
        self.assertIn("`await goal.complete()`", said)

    def test_a_picture_without_text_wants_an_answer_too(self) -> None:
        self.start_work()
        self.message("user", {"type": "image", "data": "", "mimeType": "image/png"})
        with self.assertRaises(gate.AnswerFirst) as caught:
            self.step()
        self.assertIn("something without text", str(caught.exception))

    def test_notices_of_prime_agent_are_no_message_of_the_user(self) -> None:
        self.start_work()
        self.add({"type": "custom_message", "content": "Continue with the goal."})
        self.assertIsNone(self.step())
        # An unattended run gets the result of its final check like this.
        self.user("[autonomous-continuation: gate-failed]\n\nThe check failed.")
        self.assertIsNone(self.step())
        self.user("[heartbeat: tests]\n\ncheck test progress")
        self.assertIsNone(self.step())
        # So does an agent with a goal, or after a usage limit.
        for name in (
            "goal_backoff_wake",
            "goal_background_skip_wake",
            "provider_quota_resumed",
        ):
            self.user(f"<{name}>\nContinue the goal work.\n</{name}>")
            self.assertIsNone(self.step())
        self.user("Prime Agent restarted after an update. Continue the task.")
        self.assertIsNone(self.step())
        self.user("<b>Why</b> is the sea grey?")
        with self.assertRaises(gate.AnswerFirst):
            self.step()

    def test_cells_of_prime_agent_itself_run(self) -> None:
        self.start_work()
        self.user("Why is the sea grey?")
        self.reply("", "work()")
        self.assertIsNone(self.run_cell("_its_own_code()"))
        with self.assertRaises(gate.AnswerFirst):
            self.run_cell("work()\n")

    def test_the_second_part_of_a_cell_that_runs_is_not_stopped(self) -> None:
        self.start_work()
        self.user("Why is the sea grey?")
        self.assertIsNone(self.run_cell("_its_own_code()"))
        self.reply("", "work()")
        self.assertIsNone(self.gate.check(self.cells, "work()"))

    def test_after_going_back_only_the_current_branch_counts(self) -> None:
        self.user("Build the map.")
        self.assertIsNone(self.step())
        fork = self.last
        self.user("Why is the sea grey?")
        with self.assertRaises(gate.AnswerFirst):
            self.step()
        self.last = fork
        self.assertIsNone(self.step())

    def test_a_line_that_is_still_written_is_read_later(self) -> None:
        self.start_work()
        self.user("Why is the sea grey?")
        whole = self.record.read_bytes()
        self.record.write_bytes(whole[:-9])
        self.gate.session.read()
        self.record.write_bytes(whole)
        with self.assertRaises(gate.AnswerFirst):
            self.step()

    def test_a_damaged_line_is_skipped(self) -> None:
        self.start_work()
        with self.record.open("a") as file:
            file.write('{"id": 3\n[1]\n\n{"id": null}\n')
        self.user("Why is the sea grey?")
        with self.assertRaises(gate.AnswerFirst):
            self.step()

    def test_a_record_that_was_written_anew_is_read_from_its_start(self) -> None:
        self.start_work()
        self.user("Why is the sea grey?")
        copy = self.record.with_suffix(".new")
        copy.write_bytes(self.record.read_bytes())
        copy.replace(self.record)
        with self.assertRaises(gate.AnswerFirst):
            self.step()

    BUILD = (
        "r = await bash('docker compose build web && docker compose up -d web')\n"
        "print({})"
    )

    def test_steps_that_came_back_get_a_reminder(self) -> None:
        self.user("Build the map.")
        said = [self.step(code=self.BUILD.format(number)) for number in range(5)]
        self.assertEqual(
            [bool(text) for text in said], [False, False, True, False, False]
        )
        self.assertIn("`docker compose build`, `docker compose up`", said[2])

    def test_a_continued_session_goes_on_counting(self) -> None:
        self.user("Build the map.")
        for number in range(2):
            self.step(code=self.BUILD.format(number))
        self.gate = gate.Gate(gate.Session(self.record))
        self.assertIn("3 times", self.step(code=self.BUILD.format(3)) or "")

    def test_a_stopped_step_does_not_count(self) -> None:
        self.user("Build the map.")
        for number in range(2):
            self.step(code=self.BUILD.format(number))
        self.user("Why is the sea grey?")
        with self.assertRaises(gate.AnswerFirst):
            self.step(code=self.BUILD.format(3))
        said = self.step("It is the colour of the chart.", self.BUILD.format(3)) or ""
        self.assertIn("3 times", said)

    def test_both_reminders_fit_into_one_step(self) -> None:
        self.user("Build the map.")
        for number in range(2):
            self.step(code=self.BUILD.format(number))
        self.user("Why is the sea grey?")
        said = self.step("It is the colour of the chart.", self.BUILD.format(3)) or ""
        self.assertIn("Why is the sea grey?", said)
        self.assertIn("3 times", said)

    def kernel(self, *codes: str, restored: bool = False, **variables: str) -> str:
        """Run cells in a Python of their own, where the hook may stay."""
        env = {
            "PATH": os.environ["PATH"],
            "PYTHONDONTWRITEBYTECODE": "1",
            "PRIME_AGENT_SESSION_DIR": str(self.record.parent),
            "RLM_SESSION_ID": self.record.stem,
            **variables,
        }
        cells = json.dumps(["import answer_first", *codes])
        done = subprocess.run(
            [
                *(sys.executable, "-B", "-c", KERNEL, str(HERE.parent), cells),
                "restored" if restored else "",
            ],
            env={key: value for key, value in env.items() if value},
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        return done.stdout

    def test_in_the_kernel_the_cell_does_not_run(self) -> None:
        code = "print('one')\nprint('two')"
        self.start_work()
        self.user("Why is the sea grey?")
        self.reply("", code)
        self.assertEqual(self.kernel(code), "STOPPED AnswerFirst\n")
        # Prime Agent names the folder of its settings where it does not name this one.
        agent = self.record.parent.parent
        self.assertEqual(
            self.kernel(
                code,
                PRIME_AGENT_SESSION_DIR="",
                PRIME_AGENT_CODING_AGENT_DIR=str(agent),
            ),
            "STOPPED AnswerFirst\n",
        )

    def test_a_kernel_that_restores_its_state_has_the_gate_too(self) -> None:
        self.start_work()
        self.user("Why is the sea grey?")
        self.reply("", "print('one')")
        self.assertEqual(
            self.kernel("print('one')", restored=True), "STOPPED AnswerFirst\n"
        )

    def test_a_closed_output_stops_no_cell(self) -> None:
        code = "sys.stderr = sys.__stdout__\nprint('ran', file=sys.stderr)"
        self.start_work()
        self.user("Why is the sea grey?")
        self.reply("It is the colour of the chart.", code)
        close = "import io\nsys.stdout = io.StringIO()\nsys.stdout.close()"
        self.assertEqual(self.kernel(close, code), "ran\n")

    def test_in_the_kernel_an_answered_message_lets_the_cell_run(self) -> None:
        code = "print('one')\nprint('two')"
        self.start_work()
        self.user("Why is the sea grey?")
        self.reply("It is the colour of the chart.", code)
        reminder, *_, one, two = self.kernel(code).splitlines()
        self.assertIn("Why is the sea grey?", reminder)
        self.assertEqual((one, two), ("one", "two"))

    def test_a_subagent_is_not_stopped(self) -> None:
        self.record.unlink()
        self.add({"type": "session", "version": 3, "rlmDepth": 1})
        self.start_work()
        self.user("The other part is done.")
        self.assertIsNone(self.step())

    def test_a_fault_never_stops_a_cell(self) -> None:
        code = "print('ran')"
        self.start_work()
        self.user("Why is the sea grey?")
        self.reply("", code)
        self.assertEqual(self.kernel(code, RLM_SESSION_ID=""), "ran\n")
        self.assertEqual(self.kernel(code, RLM_SESSION_ID="gone"), "ran\n")
        self.record.write_text(
            '{"id": "a", "type": "message", "message": {"role": 3}}\n'
        )
        self.assertEqual(self.kernel(code), "ran\n")


if __name__ == "__main__":
    unittest.main()
