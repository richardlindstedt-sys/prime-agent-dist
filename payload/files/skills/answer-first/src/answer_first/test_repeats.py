"""Tests for repeats.py: python3 -B -m unittest test_repeats"""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock
import warnings

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("repeats", HERE / "repeats.py")
assert SPEC and SPEC.loader
repeats = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = repeats
SPEC.loader.exec_module(repeats)

BUILD = """
r = await bash('''cd /work/map
export TAG=v{0}
docker compose build web > /tmp/build{0}.log 2>&1 && docker compose up -d web
sleep {0}; curl -s http://127.0.0.1:8080/health?try={0} | head -5''')
print(r.output)
"""
SHOT = '''
script = """
import {{ chromium }} from "playwright";
const browser = await chromium.launch({{ args: ["--no-sandbox"] }});
const page = await browser.newPage({{ viewport: {{ width: {0}, height: 800 }} }});
await page.goto("http://127.0.0.1:8080/{1}");
await page.waitForSelector("#{1}");
await page.click("text={1}");
await page.screenshot({{ path: "/tmp/{1}.png" }});
await browser.close();
"""
Path("/tmp/shot.mjs").write_text(script)
r = await bash("node /tmp/shot.mjs")
'''
SUMS = """
import hashlib, json
path = Path("manifest{0}.json")
data = json.loads(path.read_text())
for row in data["files"]:
    file = Path("payload") / row["path"]
    row["sha256"] = hashlib.sha256(file.read_bytes()).hexdigest()
changed = json.dumps(data, indent={0})
path.write_text(changed)
print("done", {0})
"""


class RepeatsTests(unittest.TestCase):
    def came_back(self, *codes: str) -> list[tuple[int, str]]:
        steps = repeats.Steps()
        for code in codes:
            steps.add(code)
        return [(step.times, step.name) for step in steps.came_back()]

    def test_the_same_commands_with_other_values_came_back(self) -> None:
        codes = [BUILD.format(number) for number in range(3)]
        self.assertEqual(self.came_back(*codes[:2]), [])
        self.assertEqual(
            self.came_back(*codes),
            [(3, "`docker compose build`, `docker compose up`, `curl`")],
        )

    def test_a_program_written_for_the_moment_came_back(self) -> None:
        shots = [SHOT.format(*x) for x in ((390, "map"), (1280, "sea"), (768, "list"))]
        ((times, name),) = self.came_back(*shots)
        self.assertEqual(times, 3)
        self.assertRegex(name, r"^a program of about \d lines with `chromium.launch`")
        ((times, name),) = self.came_back(*(SUMS.format(n) for n in range(4)))
        self.assertEqual(times, 4)
        self.assertIn("`hashlib.sha256`", name)
        inside = 'r = await bash("""python3 - <<\'E\'\n%s\nE\n""")'
        ((times, _),) = self.came_back(*(inside % SUMS.format(n) for n in range(3)))
        self.assertEqual(times, 3)

    def test_looking_waiting_and_single_commands_are_no_steps(self) -> None:
        cells = (
            "await asyncio.sleep(30)\nr = await bash('tail -5 /tmp/a.log; ps -p 7')\nprint(r.output)",
            "msgs = await rlm.inbox.read()\nfor m in msgs:\n    print(m.sender, m.text)",
            "r = await bash('cd /work && git status --short | wc -l && git diff --stat')",
            "r = await bash('cd /work && sed -n 1,90p a.py && grep -n x b.py | sort')",
            "r = await bash('npm run build 2>&1 | tail -5')",
            "r = await bash('docker ps -a; docker compose logs web; gh run view 7')",
            "r = await bash('python3 ~/.prime/agent/skills/agentic-code-qa/contract.py run a c1 -- make && python3 ~/.prime/agent/skills/agentic-code-qa/next_step.py')",
            "r = await bash('python3 ~/.prime/agent/skills/my-script/scripts/my-script.py a b')",
        )
        for cell in cells:
            with self.subTest(cell=cell):
                self.assertEqual(self.came_back(*[cell] * 5), [])

    def test_different_work_is_not_one_step(self) -> None:
        cells = (
            "r = await bash('npm ci && npx tsc && npm test')",
            "r = await bash('cargo fmt && cargo clippy && cargo test')",
            "r = await bash('docker build . && docker push registry/x')",
        )
        self.assertEqual(self.came_back(*cells), [])

    def test_code_in_quotes_is_no_command(self) -> None:
        cell = """r = await bash('''curl -s http://x | python3 -c "
import json, sys
from urllib import parse
print(parse.quote(sys.argv[1]))" && make deploy''')"""
        ((_, name),) = self.came_back(*[cell] * 3)
        self.assertEqual(name, "`curl`, `make deploy`")

    def test_names_hold_no_secrets_of_the_user(self) -> None:
        secret = "hunter2" + "Xy9"
        cells = (
            f"r = await bash('TOKEN={secret} docker login -p {secret} && docker push {secret} && ssh {secret}@host')",
            SUMS.replace('"payload"', f'"{secret}"').format(1),
        )
        for cell in cells:
            ((_, name),) = self.came_back(*[cell] * 3)
            self.assertNotIn(secret.lower(), name.lower())

    def test_a_secret_in_a_file_or_an_argument_is_not_named(self) -> None:
        word = "hunter" + "XYZqwerty"
        lines = ["HOST=db", "PORT=1", "USER=shop", "MODE=live", "NAME=shop", "LANG=C"]
        env = "\n".join([*lines, f"URL=postgres://shop:{word}@db/shop", f"PASS={word}"])
        script = f"import app\nKEY = {word}\n" + "\n".join(
            f"step_{letter} = app.change(value_{letter})  # {word}"
            for letter in "abcdefg"
        )
        cells = (
            f"await bash('''cat > .env <<'E'\n{env}\nE\nnpm ci && make deploy''')",
            f"await bash(f'''cat > /tmp/x <<E\n{env}\n{{a}}\nE\nnpm ci && make deploy''')",
            f'Path("/tmp/x").write_text("""{env}""")\nawait bash("npm ci && make deploy")',
            f"await bash('''python3 - <<'E'\n{script}\nE''')",
            f"await bash('vault login {word} && redis-cli auth {word} && make deploy')",
            f"""await bash('docker login -u "bob" -p "a {word};{word} b" && make deploy')""",
            f"await bash('mkpasswd {word} && npx wrangler login {word} && make deploy')",
        )
        for cell in cells:
            with self.subTest(cell=cell):
                found = self.came_back(*[cell] * 3)
                self.assertTrue(found)
                self.assertNotIn(word.lower(), str(found).lower())

    def test_quotes_loops_and_modules_hide_no_command(self) -> None:
        for text, name in (
            (
                '''cd "/work/app" && npm ci && npm run build && echo "done"''',
                "`npm ci`, `npm run build`",
            ),
            (
                '''docker build -t "web" . && npm publish --tag "my tag"''',
                "`docker build`, `npm publish`",
            ),
            (
                "for s in a b; do docker compose build $s; docker compose push $s; done",
                "`docker compose build`, `docker compose push`",
            ),
            (
                "python3 -m pytest -q && python3 -m mypy src",
                "`python3 -m pytest`, `python3 -m mypy`",
            ),
        ):
            with self.subTest(text=text):
                cell = f"r = await bash({text!r})"
                self.assertEqual(self.came_back(*[cell] * 3), [(3, name)])

    def test_strange_texts_take_no_time(self) -> None:
        texts = (
            "{" + '\\"a\\": 1, ' * 8000,
            "xxd -r -p <<< " + "ab" * 20000,
            "cat > a <<E\n" + "\n" * 40000,
        )
        began = time.monotonic()
        for text in texts:
            repeats.work(f"await bash({text!r})")
        self.assertLess(time.monotonic() - began, 3)

    def test_broken_code_and_warnings_are_harmless(self) -> None:
        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("always")
            self.assertEqual(self.came_back(*["!echo one"] * 3), [])
            self.assertEqual(self.came_back(*["x = '\\.'"] * 3), [])
        self.assertEqual(seen, [])

    def test_an_edit_is_no_program(self) -> None:
        patch = "\n".join(f"+line {n} = value({n})" for n in range(9))
        cell = f'apply("""*** Begin Patch\n*** Update File: /tmp/a.py\n{patch}\n""")'
        self.assertEqual(self.came_back(*[cell] * 3), [])

    def test_the_agent_is_told_at_the_third_time_and_then_rarely(self) -> None:
        steps = repeats.Steps()
        told = [
            number
            for number in range(1, 40)
            if steps.remind(BUILD.format(number)) is not None
        ]
        self.assertEqual(told, [3, 33])
        self.assertLessEqual(told[0] + repeats.PAUSE, told[1])

    def test_every_step_is_named_at_its_third_time(self) -> None:
        steps = repeats.Steps()
        check = "await bash('npm run lint && npm test')"
        both = BUILD.format(1) + SUMS.format(1)
        said = [steps.remind(cell) for cell in [check] * 3 + [both] * 3]
        self.assertEqual([bool(text) for text in said], [False, False, True] * 2)
        self.assertNotIn("npm test", said[5])
        self.assertIn("3 times `docker compose build`", said[5])
        self.assertIn("3 times a program of about", said[5])

    def test_the_reminder_names_the_step_and_the_choice(self) -> None:
        steps = repeats.Steps()
        *_, said = (steps.remind(BUILD.format(number)) for number in range(3))
        self.assertIn("3 times", said)
        self.assertIn("`docker compose build`", said)
        self.assertIn("Where a script goes", said)
        self.assertIn("why not", said)

    def test_a_record_of_a_session_is_counted(self) -> None:
        with tempfile.TemporaryDirectory() as name:
            record = Path(name) / "one.jsonl"
            rows: list[dict] = [{"type": "session", "id": "a"}]
            for number in range(3):
                call = {
                    "type": "toolCall",
                    "id": f"call{number}",
                    "arguments": {"code": BUILD.format(number)},
                }
                message = {"role": "assistant", "content": [call]}
                row = {"type": "message", "id": str(number), "message": message}
                rows.append({**row, "timestamp": f"2027-01-0{number + 1}T10:00:00.5Z"})
            lines = [json.dumps(row) for row in rows]
            record.write_text("\n".join([*lines, "{broken", ""]))
            env = {"PRIME_AGENT_SESSION_DIR": name, "RLM_SESSION_ID": "one"}
            with mock.patch.dict(os.environ, env):
                self.assertEqual([s.times for s in repeats.in_session()], [3])
                # A step that the answer gate stopped did not run.
                text = "AnswerFirst: this cell did NOT run. The user wrote"
                result = {
                    "role": "toolResult",
                    "toolCallId": "call1",
                    "isError": True,
                    "content": [{"type": "text", "text": text}],
                }
                with record.open("a") as file:
                    file.write(
                        json.dumps({"type": "message", "message": result}) + "\n"
                    )
                self.assertEqual(repeats.in_session(), [])
                second = datetime(2027, 1, 2, tzinfo=timezone.utc).timestamp()
                self.assertEqual(repeats.in_session(second), [])
            with mock.patch.dict(os.environ, {**env, "RLM_SESSION_ID": "gone"}):
                self.assertEqual(repeats.in_session(), [])
            with mock.patch.dict(os.environ, {**env, "RLM_SESSION_ID": ""}):
                self.assertEqual(repeats.in_session(), [])


if __name__ == "__main__":
    unittest.main()
