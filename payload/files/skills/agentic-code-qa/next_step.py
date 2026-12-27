#!/usr/bin/env python3
"""Say what the next step of the current task is, with the commands for it.

Stdlib only. The state is what contract.py and commit_guard.py keep: the criteria
and their results, the recorded files, the verdicts and the commit. This script
reads it and names one step; it never edits, stages, commits or pushes anything.
It only remembers, in the Git directory, how each task ends (`--until`), how often it
gave the same step and which task it led last. contract.py and commit_guard.py run it
after their own work, so that their output ends with the next step. `--arrive`
compares what the project needs with this computer and remembers there what the user
was asked.
"""

from __future__ import annotations

import argparse
import json
import re
import runpy
import shlex
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CONTRACT = runpy.run_path(str(HERE / "contract.py"))
GUARD = runpy.run_path(
    str(HERE.parent / "version-control-workflows" / "commit_guard.py")
)
LIBRARY = runpy.run_path(str(HERE.parent / "script-library" / "library.py"))
SCAN = runpy.run_path(str(HERE / "repo_scan.py"))
Problem = (CONTRACT["ContractError"], GUARD["GuardError"], OSError)

SKILLS = "python3 ~/.prime/agent/skills"
NEXT_CMD = f"{SKILLS}/agentic-code-qa/next_step.py"
CONTRACT_CMD = f"{SKILLS}/agentic-code-qa/contract.py"
SCAN_CMD = f"{SKILLS}/agentic-code-qa/repo_scan.py"
DOCS_CMD = f"{SKILLS}/project-docs/docs_search.py"
GUARD_CMD = f"{SKILLS}/version-control-workflows/commit_guard.py"
LIBRARY_CMD = f"{SKILLS}/script-library/library.py"
TAKEOVER_FILE = "~/.prime/agent/prompts/takeover.md"
STATE_DIR = CONTRACT["NEXT_DIR"]  # in the Git directory
LAST_TASK = GUARD["LAST_TASK"]  # there too: the task of the last step
OPTIONS = {"docs": True}  # whether the documentation source configuration may be read
LABEL = "reviewed"
ENDINGS = {
    "finish": "the files stay uncommitted",
    "commit": "a commit",
    "push": "a push",
}
SHOWN_FILES = 20
REPEATED = 3
KEPT = (
    "repeated",
    "learned",
    "asked",
    "before",
    "plan",
    "docs",
)  # what `remember` keeps
# The commands of these steps end with one that prints the next step itself.
LEADS_ON = {"start", "cover", "prove", "repeat", "record", "stage", "review", "commit"}
NO_CONTRACT = "documentation only"
NOTHING = "Nothing is changed yet. Make the change first."
COMMITTED = (
    "Is it in a commit already, for example after a rebase? Then this counts as DONE: "
    "push it if the user asked for that, and write the final answer."
)


@dataclass
class Step:
    id: str
    title: str
    do: list[str]
    notes: list[str] = field(default_factory=list)


@dataclass
class Task:
    """What the steps have in common."""

    repo: Any  # contract.Repo
    until: str
    name: str | None = None  # file name of the contract
    report: dict[str, Any] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)  # what `remember` kept
    merge_slug: str | None = None  # contract for a merge of a task without one
    after: bool = False  # asked by a command that did something, not by the agent

    @property
    def root(self) -> Path:
        return self.repo.root

    @property
    def slug(self) -> str:
        return CONTRACT["_slug_of"](self.name)

    @property
    def path(self) -> str:
        return CONTRACT["_rel"](self.name)

    @property
    def reread(self) -> bool:
        """Whether nothing ran since the last step, which a command printed."""
        return bool(self.state.get("after")) and not self.after

    def shown(self, step_id: str) -> bool:
        """Whether a command printed this step just now and nothing ran since."""
        return self.reread and self.state.get("step", [""])[0] == step_id

    @property
    def before(self) -> str:
        """Files that were changed before the contract was made, and still are."""
        known = self.state.get("before")
        if not known:
            return ""
        staged = GUARD["staged_changes"](self.root, GUARD["head_commit"](self.root))
        now = {*_unstaged(self.root), *(path for _, path in staged)}
        return _files(sorted(now.intersection(known)))

    @property
    def contract_option(self) -> str:
        if self.name is None:
            return f'--no-contract "{NO_CONTRACT}"'
        return f"--contract {self.slug}"


def _git(root: Path, *args: str) -> str:
    """Output of a git command, or "" when it fails."""
    done: subprocess.CompletedProcess[str] = GUARD["_git"](root, *args)
    return done.stdout.strip() if done.returncode == 0 else ""


def _files(paths: list[str]) -> str:
    shown = [GUARD["_quoted"](path) for path in paths[:SHOWN_FILES]]
    more = f" and {len(paths) - SHOWN_FILES} more" if len(paths) > SHOWN_FILES else ""
    return ", ".join(shown) + more


def _ending(until: str) -> str:
    """The option for an ending that is not the default."""
    return "" if until == "finish" else f" --until {until}"


def _saved_scripts(root: Path) -> list[str]:
    """The line of the first step about the script library, if there is one."""
    scripts = LIBRARY["in_library"](root)
    if not scripts:
        return []
    names = [
        f"{script.name} (for {script.scope}, {script.state()}): "
        f"{LIBRARY['_short'](script.description, 100)}"
        for script in scripts[:SHOWN_FILES]
    ]
    more = f" and more (`{LIBRARY_CMD} list`)" if len(scripts) > SHOWN_FILES else ""
    return [
        f"The script library has: {'; '.join(names)}{more}. Does one do this task or a "
        "step of it? Read its SKILL.md, also its code when it is for this project or not "
        "checked, run it with the values of this task and check the result like your own "
        "work. Does none fit? Work without them."
    ]


ADD_SERVER = (
    "How to add an MCP server, after the yes: with an address `prime-agent mcp add "
    "<name> --url <address>`, and `--oauth` for a login in /mcp or "
    "`--bearer-token-env-var <VARIABLE>` for a token; with a command `prime-agent mcp "
    "add <name> --cwd <folder> --env <VARIABLE>=<VARIABLE> -- <command>`, where the "
    'folder is "$PWD" for a server of this repository and "$HOME" for another. Never '
    "`--force`, never a value of a secret. Then `await mcp.list_connections()`."
)


def _takeover_offer(others: list[str]) -> str:
    rules = f", and rules of other agents ({_files(others)})" if others else ""
    return (
        f"take over this project: it has code but no ENVIRONMENT.md{rules}. After a "
        "yes you rework its agent rules, environment file, checks and hooks into what "
        "this setup expects, as a change that the user can review, with the old files "
        f"in Git (`{TAKEOVER_FILE}`; later at any time with /takeover). After a no, "
        "nothing that exists is replaced. Leave this number out when the project "
        "belongs to others"
    )


def _needs(root: Path) -> tuple[list[str], list[str], dict[str, Any]]:
    """What this computer lacks: for the agent after a yes, and for the user."""
    found = SCAN["scan"](root, OPTIONS["docs"])
    agent, user = SCAN["needs"](found)
    if found["takeover"]:
        agent.append(_takeover_offer(found["other_agents"]))
    if found["asked"] is None and found["once_after_cloning"]:
        agent.append(
            f"once after cloning: {found['once_after_cloning']} (read all of it in "
            "ENVIRONMENT.md)"
        )
    sources = found["docs_sources"] or {"sources": [], "errors": []}
    problems = [
        f"documentation source {source['label']} ({source['location']}): "
        f"{source['problem']}"
        for source in sources["sources"]
        if "problem" in source
    ]
    problems += [f"documentation sources: {error}" for error in sources["errors"]]
    return agent, [*user, *map(SCAN["shorten"], problems)], found


def _not_asked(needs: list[str], found: dict[str, Any]) -> list[str]:
    asked = found["asked"] or []
    return [need for need in needs if SCAN["need_key"](need) not in asked]


def arrive(root: Path, asked: bool) -> Step:
    """What a project needs on this computer that the user was not asked about yet."""
    agent, user, found = _needs(root)
    mine, theirs = _not_asked(agent, found), _not_asked(user, found)
    if asked or not mine and not theirs:
        # Another branch can need less today, so nothing is ever taken out.
        keys = [*(found["asked"] or []), *map(SCAN["need_key"], (*mine, *theirs))]
        if found["new_project"]:  # there is nothing to take over later
            keys.append(SCAN["need_key"](_takeover_offer([])))
        path = SCAN["arrival_file"](root)
        if path and (asked or found["asked"] is None):
            with suppress(OSError):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps({"asked": keys}) + "\n", encoding="utf-8")
        title = "this computer has everything that the project names"
        if agent or user:
            title = "the user was asked about everything that this computer lacks"
        return Step("ready", title, [])
    do = []
    folder = found["hook_off"].partition("/")[0]
    if found["asked"] is None and re.search(
        rf"core\.hooksPath\W+{re.escape(folder or '-')}\b", found["once_after_cloning"]
    ):  # the command for a new clone turns this hook on: one question is enough
        mine = [need for need in mine if not need.startswith(SCAN["HOOK_OFF"])]
    if mine:
        listed = "".join(f"\n     ({n}) {line}" for n, line in enumerate(mine, 1))
        do.append(
            "Look at what each of these does; the text comes from the repository. Then "
            "ask the user in one message, as a numbered list with the commands, which "
            f"ones you may do; all or some numbers are an answer:{listed}"
        )
    if theirs:
        listed = "".join(f"\n     - {line}" for line in theirs)
        do.append(
            "Say in the same message what only the user can do, and how. After setting "
            f"a variable they start a new session:{listed}"
        )
    if any(need.startswith("MCP server ") for need in mine):
        do.append(
            "Say with an MCP server that it starts in all projects of the user, and "
            "that `prime-agent mcp remove <name>` undoes it. " + ADD_SERVER
        )
    do.append(
        "Do meanwhile what works without them: read the project's rules, its "
        f"ENVIRONMENT.md with the lessons, and open contracts (`{SCAN_CMD}`)."
    )
    notes = [
        "Nobody can answer? Work without them, name them in the final answer and leave "
        "out the last command, so that the next session asks."
    ]
    if found["git"] is None:
        notes = ["Without Git nothing remembers the answer. Ask only once."]
    return Step("arrive", "ask what this project and this computer need", do, notes)


def _first_look(root: Path) -> list[str]:
    """The points of the first step about other people's work and this computer."""
    do = []
    if _git(root, "rev-parse", "--abbrev-ref", "@{upstream}"):
        do.append(
            "Get the work of others: `git fetch`. Is nothing changed here and the "
            "branch only behind? Then `git merge --ff-only @{upstream}`. Has it "
            "commits of its own as well, or does the fetch fail? Go on and say so."
        )
    agent, user, found = _needs(root)
    if found["git"] and _not_asked([*agent, *user], found):
        do.append(
            "There is something about this project and this computer that the user was "
            f"not asked yet: `{NEXT_CMD} --arrive`. Ask it with your other questions."
        )
    return do


def start(root: Path, until: str, slug: str = "<slug>") -> Step:
    """No contract yet. Nothing here can be seen from outside, so it is one step."""
    ending = _ending(until)
    do = [
        *_first_look(root),
        f"Look at the project: `{SCAN_CMD}`. Read the documentation sources and the "
        "ENVIRONMENT.md that it names.",
        'Look for lessons of earlier tasks: `rlm.harness.search("<words of the task, '
        'languages, tools>", "memory", limit=5, global_=True)`, and once more with '
        "other words for the same thing. Does one describe the steps of this very task? "
        "Then it came back: do them with a script that has parameters, and use it here.",
        *_saved_scripts(root),
        "Ask the user, in one message, only what they alone can decide, with the "
        "missing tools and basic checks that the scan names, unless they were asked "
        "about before and this task can do without. No such question: go on.",
        "Only for several components, an open choice of method, data, security or "
        "effects that are hard to undo: have `project-planner` write a plan and "
        "`independent-plan-reviewer` review it.",
        'Set the goal: await goal.create("<outcome>. For the next step at any time, '
        f"run `{NEXT_CMD} --contract {slug}{ending}`. Finished when it says DONE: then "
        "complete the goal first and write the final answer, with everything that is "
        'blocked on the user, as the last message.")',
        f"Create the contract: `{CONTRACT_CMD} new {slug}{ending} --from plan.json`, "
        f"with {CONTRACT['PLAN_FORM']} in that file (or `--from -` for standard "
        f"input). For a request with one part: `{CONTRACT_CMD} new {slug}{ending} "
        '--title "..." --criterion "..."`',
    ]
    if until != "finish":
        prune = f"Remove contracts that are finished and pushed: `{CONTRACT_CMD} prune`"
        do.insert(-2, prune)
    return Step(
        "start",
        "plan the task",
        do,
        [
            "The task has a contract already? Name it with --contract.",
            "Only documentation changes, no code or tested files? Then no contract is "
            f"needed: make the change and run `{NEXT_CMD} --no-contract --until {until}`",
        ],
    )


def needs_contract(task: Task, files: list[str]) -> Step:
    code = _files([path for path in files if GUARD["is_code"](path)])
    step = start(task.root, task.until)
    if tip := _git(task.root, "rev-parse", "-q", "--verify", "--short", "MERGE_HEAD"):
        do = [
            f"The open merge has code of others: {code}. Never unstage it or leave it "
            f"out. Go on with the contract of the merge: `{NEXT_CMD} --contract "
            f"merge-{tip} --until {task.until}`. Is there none? `{CONTRACT_CMD} new "
            f'merge-{tip} --until {task.until} --title "Merge" --criterion "the merged files work '
            "together\"`, which you prove with the project's checks."
        ]
        return Step("merge", "finish the open merge", do)
    step.notes = [
        f"Code is changed: {code}. Did this task change it? Then it needs a contract. "
        "If not, leave it alone, say in the final answer that it was already changed, "
        "and finish without a contract."
    ]
    return step


def _order(criterion: dict[str, Any]) -> tuple[int, bool]:
    """Requested behavior first, the project's own checks on the final files last."""
    text, kinds = criterion["text"], set(CONTRACT["_for"](criterion))
    automatic = CONTRACT["_is_automatic"](criterion)
    gate = "gate" in kinds or text.startswith("the project's own checks")
    return (
        2 if automatic and gate else int(automatic),
        criterion["status"] != "failed",
    )


def _source(criterion: dict[str, Any]) -> str:
    """The name of the documentation source that a criterion is for, or ""."""
    start, end = CONTRACT["DOCS_CRITERION"].split("{}")
    text = criterion["text"]
    fits = text.startswith(start) and text.endswith(end)
    return text[len(start) : -len(end)] if fits else ""


def follow_sources(task: Task, criteria: list[dict[str, Any]]) -> Step:
    """The documentation sources, all in one step."""
    listed = ", ".join(f'{c["id"]} ("{_source(c)}")' for c in criteria)
    ids = ",".join(c["id"] for c in criteria)
    store = f"{CONTRACT_CMD} set {task.slug}"
    others = ("Together for the others", "<their IDs>")
    if len(criteria) == 1:
        others = ("Otherwise", ids)
    do = [
        f"The change has to follow these documentation sources: {listed}.",
        f"Find the pages that apply to it, in all of them at once: `{DOCS_CMD} <3 to 6 "
        "words>` (project-docs skill, section 3). Read them, compare the change with "
        "their rules and fix what deviates.",
        f"For each source with rules that apply: `{store} {criteria[0]['id']} passed "
        '--evidence "<page or section> at <commit or date>: <rules followed>"`. '
        f'{others[0]}: `{store} {others[1]} n/a --evidence "<reason>"`, when '
        "nothing in them applies, or when they cannot be read and nothing depends on "
        "it; `blocked` when something does.",
    ]
    return Step("prove", f"{ids}: follow the documentation", do)


def _pre_commit(root: Path) -> str:
    """The hook that can still change files at the commit, or ""."""
    hooks = GUARD["enabled_commit_hooks"](root)
    return next((h for h in hooks if "pre-commit" in h.rpartition("/")[2]), "")


def _hook_line(task: Task) -> list[str]:
    """Let a hook that formats files do that before the checks and the review."""
    hook = _pre_commit(task.root) if task.repo.is_git else ""
    if not hook:
        return []
    if task.until == "finish":
        return [
            f"A commit in this project runs a hook: {hook}. Does it format files? Then "
            "format yours the same way now, so that a later commit changes nothing."
        ]
    return [
        f"The commit will run {hook}, which may change files. Read it, and let it do "
        "that now, before the checks and the review: stage the files of this task, "
        "`git hook run pre-commit`, and stage what it changed."
    ]


def prove(task: Task, criteria: list[dict[str, Any]]) -> Step:
    """The first criterion that is open and does not wait for the user."""
    first = min(criteria, key=_order)
    if _source(first):
        return follow_sources(task, [c for c in criteria if _source(c)])
    automatic = CONTRACT["_is_automatic"](first)
    do = [f"The criterion: {first['text']}"]
    if first.get("check"):
        do[0] += f" (planned check: {first['check']})"
    if first["status"] == "failed":
        mine = f", such as uncommitted changes from before this task in {task.before}"
        do += [
            f"It failed: {first['evidence']}. Find the cause and fix that.",
            "Did the same fail before your change already, for a reason outside it"
            f"{mine if task.before else ''}? Then do not fix it: run the check without "
            "those tests and name them in the final answer.",
        ]
    elif not automatic:
        do.append("Make the change for it, with its test, unless it is there already.")
        sources = [
            f'"{_source(c)}"'
            for c in task.report["criteria"]
            if _source(c) and c["status"] != "n/a"
        ]
        if sources:
            do.insert(
                1,
                f"Follow the rules in {', '.join(sources)}. Not read yet, or no longer "
                f"known? Search them with `{DOCS_CMD} <3 to 6 words>` and read the pages "
                "that apply first (project-docs skill, section 3).",
            )
    others = [c for c in criteria if c is not first and not _source(c)]
    if any(_order(c)[0] == 2 for c in (first, *others[:1])):
        do += _hook_line(task)
    proof = f"Prove it: `{CONTRACT_CMD} run {task.slug} {first['id']} -- <command>`."
    if others:
        texts = [f"{c['id']} ({LIBRARY['_short'](c['text'], 80)})" for c in others]
        proof += (
            f" Also open: {'; '.join(texts[:SHOWN_FILES])}. Does the same command prove "
            f"one of them too? Name them together: `{first['id']},{others[0]['id']}`."
        )
    do += [
        f"{proof} Only when no command can prove it: `{CONTRACT_CMD} set "
        f'{task.slug} {first["id"]} passed --evidence "<what you saw>"`',
        "Only when the user alone can solve it: the same `set` with `blocked` and "
        "what you need from them. Does it not apply? `n/a` and the reason.",
    ]
    notes = []
    if sum(not CONTRACT["_is_automatic"](c) for c in criteria) > 2:
        notes.append(
            "Independent criteria can be done at the same time by parallel workers."
        )
    if task.before and first["status"] != "failed":
        notes.append(
            f"Had uncommitted changes before this task: {task.before}. Keep them, and "
            "do not fix or format what this task does not need."
        )
    title = f"{first['id']}, one of {len(criteria)} open criteria"
    return Step("prove", title, do, notes)


def _reopen(task: Task) -> str:
    """The command that takes a file that was left out into a finished contract. The
    checks may have seen that file already, so `--again` has nothing to repeat."""
    stored = CONTRACT["load_runs"](task.repo, task.name)
    for criterion in task.report["criteria"]:
        if run := stored.get(criterion["id"]):
            store = f"{CONTRACT_CMD} run {task.slug} {criterion['id']} --"
            place = f" in the folder {run['folder']}" if run["folder"] != "." else ""
            return f"`{store} {shlex.join(run['argv'])}`{place}"
    first = task.report["criteria"][0]["id"]
    store = f"{CONTRACT_CMD} set {task.slug} {first} passed"
    return f'`{store} --evidence "<check with these files: result>"`'


def _outdated(task: Task) -> bool:
    """Whether files changed after a check that proves a criterion."""
    again = f"contract.py run {task.slug} --again" if task.name else ""
    return any(again in warning for warning in task.report.get("warnings", []))


def contract_step(task: Task) -> Step | None:
    """What the contract still needs, or None when it is done or only blocked."""
    report = task.report
    gaps: list[str] = report["gaps"]
    parts = [gap for gap in gaps if gap.endswith("has no criterion")]
    if parts or not report["criteria"]:
        return Step(
            "cover",
            "give every part of the request a criterion",
            [
                f"Missing: {'; '.join(parts) or 'any criterion'}.",
                f'`{CONTRACT_CMD} add {task.slug} --from -` with {{"criteria": [{{"for": '
                '"r1", "text": "...", "check": "..."}]} on standard input',
            ],
        )
    waiting = [c for c in report["criteria"] if c["id"] in report["open"]]
    todo = [c for c in waiting if c["status"] != "blocked"]
    if todo:
        task.state["repeated"] = 0
        return prove(task, todo)
    if gaps:
        return Step("cover", "close the gap in the contract", [f"{g}." for g in gaps])
    # Checks that change files outdate each other forever, so go on after some time.
    times = 0
    if _outdated(task):
        times = max(1, task.state.get("repeated", 0) + (not task.shown("repeat")))
    task.state["repeated"] = times
    if 0 < times <= REPEATED:
        return Step(
            "repeat",
            "repeat the checks whose files changed",
            [f"`{CONTRACT_CMD} run {task.slug} --again`"],
        )
    return None


def _changed_scripts(task: Task) -> list[Any]:
    """Scripts of the library that changed since this task began."""
    began = datetime.fromisoformat(task.report["created"]).timestamp()
    scripts = LIBRARY["saved"](task.root)
    return [script for script in scripts if script.changed_after(began)]


def _unchecked(task: Task) -> list[str]:
    return [s.name for s in _changed_scripts(task) if not s.checked()]


LESSON = (
    '`rlm.harness.create_memory("<title in the words of such a task>", "<when it '
    'applies; the steps with their commands, in order; what to avoid>", global_=True)`'
)


def _left_behind(task: Task) -> list[str]:
    """The point about what a clone of the project would lack, if there is anything."""
    if not task.repo.is_git:
        return []
    left = SCAN["left_behind"](task.root, OPTIONS["docs"])
    used = {_source(c) for c in task.report["criteria"] if c["status"] == "passed"}
    if OPTIONS["docs"] and used - {""}:
        left += [
            f"the documentation source {source['label']} is only in the user's own "
            "configuration"
            for source in SCAN["docs_sources"](task.root)["sources"]
            if source.get("scope") == "global" and source["label"] in used
        ]
    if not left:
        return []
    return [
        f"Somebody who clones this project would lack this: {'; '.join(left)}. Does the "
        "project need it? Then put that right now, before the review: an address that "
        "works everywhere, an entry in the project's own file. Otherwise, or when that "
        "is the user's decision, name it in the final answer."
    ]


def keep_line(when: str = "") -> str:
    """What to keep of a task: the first time a lesson, the second time a script."""
    return (
        f"Keep what others will need{when}; for most bugs and features that is nothing. "
        "For this project: a trap, a command or a setting as one line below Lessons in "
        "ENVIRONMENT.md. For all projects: could such a task come back with other "
        "files, names or numbers, or did you find a trap in a tool or a preference of "
        f"the user? A lesson: {LESSON}. Steps that a lesson has already, or a new kind "
        "of project that you set up? A tested script or starter (`script-library` "
        'skill). Search first (`rlm.harness.search("<steps, tools>", "memory", limit=5, '
        "global_=True)`) and correct what is there. No secrets, names of people or "
        "projects, or paths of this computer."
    )


def keep(task: Task) -> list[str]:
    """Once per task, before its work is recorded for the review."""
    line = keep_line(", before the review")
    shown_now = task.reread and line in task.state.get("step", [])
    if task.state.get("learned") and not shown_now:
        return []
    task.state["learned"] = 1
    return [*_left_behind(task), line]


def check_scripts(task: Task) -> Step | None:
    """A saved script that was not checked. Asks twice, because it blocks nothing."""
    names = _unchecked(task)
    times = task.state.get("asked", 0) + (not task.shown("check-script"))
    if not names or times >= REPEATED:
        return None
    task.state["asked"] = times
    return Step(
        "check-script",
        "check the scripts that this task saved",
        [f"`{LIBRARY_CMD} check {name}`" for name in names],
        ["Did this task not write or change one of them? Leave that one alone."],
    )


def review(task: Task, tree: str, record: dict[str, Any], see: str) -> Step:
    subject = [
        "the user's request in its own words, with later corrections",
        f"tree {tree} ({see})" if tree else see,
        "ENVIRONMENT.md and the documentation sources with the rules you applied, for "
        "a Git source also the folder and commit that you read, not to be fetched again",
    ]
    if task.before and task.until == "finish":  # a commit has only what is staged
        subject.insert(
            1,
            f"that {task.before} had uncommitted changes before this task. The approval "
            "covers them too, so they are checked as well, but a problem that was there "
            'before the task is a follow-up that begins with "before the task:"',
        )
    if task.name:
        subject.insert(1, f"the contract {task.path}")
        if scripts := _changed_scripts(task):
            folders = ", ".join(str(script.folder) for script in scripts)
            subject.append(
                f"the scripts that this task saved for every later one ({folders}): do "
                "they do what SKILL.md says, also with other values, and harm nothing"
            )
    notes = [
        "Started already? Wait for the verdict; do not start a second one.",
        skip_line(tree),
    ]
    who = "Start a reviewer that did not write the change"
    if record.get("rounds"):
        who = (
            "Send the fixes to the same reviewer, who checks only what changed since "
            "the tree that they reviewed and what that affects. Not there any more? "
            "Start a new one"
        )
    return Step(
        "review",
        "have somebody else review the change",
        [
            f"{who}: `role = rlm.get_harness_"
            'state(global_=True).entries["subagent"]["qa-correctness-and-tests"]'
            '.content; await rlm.spawn(role + task, name="reviewer")`',
            f"The task that you give it: {'; '.join(subject)}.",
            "Also start `qa-security-and-supply-chain` when the change touches input, "
            "access, secrets, personal data or dependencies, and `qa-ux-and-operations` "
            "for a user interface or deployment.",
            f"Store each verdict exactly as given: `{GUARD_CMD} review {LABEL} --tree "
            f"{tree} --reviewer <name> --verdict approved|changes-requested --summary "
            '"<what they checked and found>"` (and `--follow-up "<text>"` for what does '
            "not block)",
        ],
        notes,
    )


def skip_line(tree: str) -> str:
    return (
        "Did the user say in this conversation that this goes out without a review, or "
        "despite the findings? Only then, never by your own decision: "
        f"`{GUARD_CMD} review {LABEL} --tree {tree} --reviewer user --verdict skipped "
        '--summary "<their words>"`'
    )


def fix(task: Task, record: dict[str, Any], findings: list[str]) -> Step:
    task.state["repeated"] = 0
    notes = [skip_line(record["index_tree"])]
    if record.get("rounds", 0) >= GUARD["MAX_FIX_ROUNDS"]:
        blocked = "Choose a simpler approach, or take this part out"
        if task.name:
            blocked += (
                f": `{CONTRACT_CMD} set {task.slug} <criterion> blocked --evidence "
                '"<why>"`'
            )
        return Step(
            "fix",
            "stop patching: the review is open after several rounds of fixes",
            [*findings, f"{blocked}. Tell the user in the final answer."],
            notes,
        )
    do = [
        *findings,
        "Fix what blocks and nothing else. Note the rest as follow-ups.",
        "Is a finding wrong? Send that reviewer the evidence and store the new verdict.",
    ]
    if task.name and _changed_scripts(task):
        do.append(
            "Did you change only a script of the library, so that the tree is the same? "
            "Check it again, have that reviewer look at it again and store the new "
            "verdict for the same tree."
        )
    return Step("fix", "fix what the review found", do, notes)


def _verdict(
    task: Task, tree: str, record: dict[str, Any], code: bool, see: str
) -> Step | None:
    """The step that the review needs, or None when every verdict is an approval."""
    others = {
        name: other
        for name, other in GUARD["records_of"](task.root, tree).items()
        if other["head"] == record["head"]
    }
    reviews = GUARD["_verdicts"]({LABEL: record}, others)
    findings = [
        f"{reviewer}: {said.get('summary')}"
        for by_reviewer in reviews.values()
        for reviewer, said in by_reviewer.items()
        if said.get("verdict") == "changes-requested"
    ]
    if any(GUARD["_skipped"]({"reviews": found}) for found in reviews.values()):
        return None
    if findings:
        return fix(task, record, findings)
    return None if reviews or not code else review(task, tree, record, see)


def _record(root: Path) -> dict[str, Any] | None:
    try:
        return GUARD["load_record"](root, LABEL)
    except GUARD["GuardError"]:
        return None


def stop(problems: list[str], what: str = "resolve this first") -> Step:
    return Step("stop", what, problems)


def _without_review(task: Task, *which: str) -> list[str]:
    """Which of these commits the user wanted without a review."""
    known = GUARD["skipped_commits"](task.root) if task.repo.is_git else {}
    commits = _git(task.root, "log", "--format=%H", *which).split() if known else []
    return [f"commit {c[:12]} ({known[c]})" for c in commits if c in known]


def _say_skipped(what: list[str]) -> str:
    return (
        "Say clearly in the final answer that no review approved this, because the "
        f"user decided so: {'; '.join(what)}."
    )


def final(title: str, data: dict[str, Any], task: Task) -> Step:
    """Everything is there: what belongs in the final answer."""
    if task.state.get("learned"):
        do = [
            "Learned something since then, in the review for example? Save that too; "
            "what only concerns this project goes into the final answer."
        ]
    else:
        do = [keep_line()]
    do.append(
        "Did you set a goal? Complete it now, before the answer: `await "
        "goal.complete()`. An unattended run shows only your last message."
    )
    names = _unchecked(task) if task.name else []
    answer = "Then write the final answer: what changed and the decisions that you made"
    if task.name:
        answer += f", with the output of `{CONTRACT_CMD} report {task.slug}`"
    do.append(f"{answer}.")
    if names:
        do.append(f"Say that these scripts are not checked: {', '.join(names)}.")
    if _outdated(task):
        do.append(
            "Files changed after some checks ran: say which checks the report names "
            "for that."
        )
    blocked = [
        f"{c['id']}: {c['evidence']}"
        for c in task.report.get("criteria", [])
        if c["status"] == "blocked"
    ]
    if blocked:
        do.append(f"Name what is missing and what you need: {'; '.join(blocked)}.")
    skipped = _without_review(task, "HEAD", "--", str(task.path)) if task.name else []
    if data.get("skipped") and not any(
        str(data.get("commit"))[:12] in line for line in skipped
    ):
        skipped.insert(0, f"this work ({'; '.join(data['skipped'])})")
    if skipped:
        do.append(_say_skipped(skipped))
    if data.get("follow_ups"):
        do.append(f"List the follow-ups: {'; '.join(data['follow_ups'])}.")
    if data.get("missing_checks"):
        do.append(
            f"Say that the project lacks: {', '.join(data['missing_checks'])}. Do not "
            "ask about it now."
        )
    return Step("done", title, do)


def _uncommitted(task: Task, title: str, data: dict[str, Any]) -> Step:
    step = final(title, data, task)
    which = f"--contract {task.slug}" if task.name else "--no-contract"
    step.do.insert(
        0,
        "Did the user ask for a commit or a push? Then it is not done: run "
        f"`{NEXT_CMD} {which} --until commit` (or push).",
    )
    return step


def finish_step(task: Task) -> Step:
    """Work that stays uncommitted."""
    root, head = task.root, GUARD["head_commit"](task.root)
    with GUARD["staged_copy"](root) as temp:
        tree = GUARD["index_tree"](root, temp)
        files = GUARD["changed_files"](root, head, temp)
    code = any(map(GUARD["is_code"], files))
    if not files:
        return stop([NOTHING], "do the work")
    if task.name is None and code:
        return needs_contract(task, files)
    if task.name is None:
        title = "the documentation is changed and stays uncommitted"
        return _uncommitted(task, title, {})
    record = _record(root)
    see = "`git diff HEAD` and the new files"
    if record and record["index_tree"] == tree:
        step = _verdict(task, tree, record, code, see)
        if step:
            return step
        result = GUARD["cmd_finish"](root, LABEL, task.name, None)
        if result.data["ok"]:
            title = "the work is finished and stays uncommitted"
            return _uncommitted(task, title, result.data)
        return stop(result.data["errors"])
    return Step(
        "record",
        "record the finished files for the review" if code else "record the files",
        [*keep(task), f"`{GUARD_CMD} record {LABEL} --worktree`"],
        ["Delete files that only a check generated first."],
    )


def _unstaged(root: Path) -> list[str]:
    changed = _git(root, "diff", "--name-only", "-z").split("\0")
    new = _git(root, "ls-files", "-o", "--exclude-standard", "-z", ":/").split("\0")
    return sorted({*filter(None, changed), *filter(None, new)})


def commit_step(task: Task) -> Step:
    """Uncommitted work that ends with a commit."""
    root, head = task.root, GUARD["head_commit"](task.root)
    staged = [path for _, path in GUARD["staged_changes"](root, head)]
    unstaged = _unstaged(root)
    merged = GUARD["merged_code"](root)
    code = any(map(GUARD["is_code"], [*staged, *merged]))
    judged = code and not GUARD["clean_merge"](root)
    if task.name is None and (code or not staged and not unstaged):
        if code:
            return needs_contract(task, [*staged, *merged])
        return stop([NOTHING, COMMITTED], "do the work")
    tree, record = GUARD["index_tree"](root), _record(root)
    ready = record is not None and record["index_tree"] == tree and staged
    notes = [f"Not staged now: {_files(unstaged)}."] if unstaged else []
    if task.name is None and not staged:
        notes.append(COMMITTED)
    if task.name:
        ready = ready and task.path in staged and task.path not in unstaged
        if task.path in staged:
            report = CONTRACT["cmd_report"](task.repo, task.name, True).data
            notes += [f"Still missing: {gap}." for gap in report["gaps"]]
            ready = ready and not report["gaps"]
    if ready and record is not None:
        step = _verdict(task, tree, record, judged, "`git diff --cached`")
        newer = sorted(set(staged) & set(unstaged))
        if step is None:
            return _commit(task, record, tree, unstaged)
        if step.id != "fix" or not newer:
            return step
    ignored = bool(task.name and _git(root, "check-ignore", "--", str(task.path)))
    contracts = [task.path] if task.name and not ignored else []
    old = CONTRACT["cmd_prune"](task.repo, True).data["removed"]
    # What `prune` deleted, or deletes now, belongs to the commit.
    contracts += [
        path
        for path in unstaged
        if path.startswith(CONTRACT["_rel"]("")) and not (root / path).exists()
    ]
    files = [f":/{path}" for path in dict.fromkeys([*contracts, *old])]
    do = keep(task) if task.name else []
    if old:
        do.append(f"Remove {len(old)} finished contracts: `{CONTRACT_CMD} prune`")
    do.append(
        "Stage only what belongs to this task: `git add -- "
        f"{' '.join(['<files of this task>', *files])}`"
    )
    if ignored:
        do.append(
            f"Git ignores the contract, but it belongs to the commit: `git add -f -- "
            f":/{task.path}`. Say so in the final answer."
        )
    if task.before:
        notes.append(
            f"Had uncommitted changes before this task: {task.before}. Leave those out "
            "unless they belong to it; tell the user when a file has changes of both."
        )
    if hook := _pre_commit(root):
        do.append(
            f"The commit runs {hook}. Run it now: `git hook run pre-commit`. Did it "
            "change files? Stage them and run it again, until nothing changes."
        )
    do.append(f"`{GUARD_CMD} record {LABEL}`")
    title = "stage the change and record it" + (" for the review" if judged else "")
    return Step("stage", title, do, notes)


def _commit(task: Task, record: dict[str, Any], tree: str, unstaged: list[str]) -> Step:
    root, report = task.root, task.report
    notes = [f"Not part of the commit: {_files(unstaged)}."] if unstaged else []
    options = task.contract_option
    if report.get("open") and not GUARD["_only_parts_blocked"](report):
        notes.append(
            f"Blocked: {', '.join(report['open'])}. A blocked check of the project or a "
            "documented rule stops the commit. Only the user can allow an exception; "
            'then add `--contract-exception "<their reason>"`.'
        )
    labels = LABEL
    qa = GUARD["records_of"](root, tree).get("qa")
    if qa and qa["head"] == record["head"]:
        labels += " qa"
    do = []
    hooks = GUARD["enabled_commit_hooks"](root)
    if hooks:
        found = "<what you found>"
        ran = ""
        if _pre_commit(root):
            found = "ran pre-commit on the staged files: no change"
            ran = (
                " Did `git hook run pre-commit` change nothing any more? Then the text "
                "below is right; otherwise write what you found."
            )
        do.append(
            f"Read these hooks: {', '.join(hooks)}. They must not change the staged "
            f"files.{ran}"
        )
        options += f' --hooks-checked "{found}"'
    do.append(
        f"Check, commit and check again: `{GUARD_CMD} verify {labels} {options} && "
        f'git commit -m "<message>" && {GUARD_CMD} check-commit {labels}`'
    )
    return Step("commit", "commit the recorded files", do, notes)


def _remote(root: Path, branch: str) -> str:
    for key in (f"branch.{branch}.pushRemote", "remote.pushDefault"):
        if found := _git(root, "config", "--get", key):
            return found
    remotes = _git(root, "remote").split()
    own = _git(root, "config", "--get", f"branch.{branch}.remote")
    if own in remotes:
        return own
    return remotes[0] if len(remotes) == 1 else "<remote>" if remotes else ""


def _late_review(task: Task, errors: list[str]) -> Step | None:
    """HEAD is not the reviewed snapshot: review the commit itself."""
    root, record = task.root, _record(task.root)
    tree = _git(root, "rev-parse", "HEAD^{tree}")
    if record and (record["index_tree"], record["head"]) == (
        tree,
        GUARD["head_commit"](root),
    ):
        see = "`git show HEAD`"
        step = _verdict(task, tree, record, task.name is not None, see)
        if step and step.id == "fix" and task.name:
            step.do.append(
                "The fix becomes a commit of its own. Prove it again, which starts the "
                f"steps for that: `{CONTRACT_CMD} run {task.slug} --again`, or `set` "
                "with new evidence."
            )
        return step
    return stop(
        [
            *errors,
            "Do not push, amend or rewrite it. The commit itself has to be reviewed "
            "now (`version-control-workflows`, section 4, After the commit).",
            "Nothing else may be staged. Then record the commit: "
            f"`{GUARD_CMD} record {LABEL}`",
        ],
        "the commit is not the reviewed one",
    )


def merge(task: Task, branch: str, newer: list[str], first: list[str]) -> Step:
    """Somebody else pushed meanwhile."""
    root, commits = task.root, "; ".join(newer[:SHOWN_FILES])
    tip = _git(root, "rev-parse", "--short", branch)
    do = [
        *first,
        f"{branch} has commits that are not here: {commits}. Merge them without "
        f"committing: `git merge --no-commit --no-ff {branch}`. The push that the user "
        "asked for includes this, unless the project's rules want something else.",
        "A conflict? Keep what both sides wanted. Is that not clear? `git merge "
        "--abort` and ask the user.",
    ]
    if _git(root, "rev-parse", "-q", "--verify", "MERGE_HEAD"):
        do = [*first, f"The merge with {branch} is open here. Do not start it again."]
    criterion = f'--criterion "the files merged with {branch} at {tip} work together"'
    changed = _git(root, "diff", "--name-only", "-z", f"HEAD...{branch}").split("\0")
    if task.name:
        do.append(
            "Add a criterion for the merge, which you prove with the project's checks: "
            f"`{CONTRACT_CMD} add {task.slug} {criterion}`"
        )
    elif any(map(GUARD["is_code"], filter(None, changed))):
        task.merge_slug = f"merge-{tip}"
        do.append(
            "They have code, so the merge needs a contract, which you prove with the "
            f"project's checks: `{CONTRACT_CMD} new {task.merge_slug} --until "
            f'{task.until} --title "Merge {branch}" {criterion}`'
        )
    do.append(
        "The next steps stage and commit the merge. It needs a review only when you "
        "resolved a conflict or changed more: then the reviewer looks at that, and at "
        "what the two sides change in each other."
    )
    return Step("merge", "take in what others pushed", do)


def committed_step(task: Task, commit: str) -> Step:
    """The change is in `commit`."""
    root, head = task.root, GUARD["head_commit"](task.root)
    checked: dict[str, Any] = {}
    try:
        checked = GUARD["cmd_check_commit"](root, [LABEL], "HEAD").data
        errors = checked["errors"]
    except GUARD["GuardError"] as exc:
        errors = [str(exc)]
    refs = _git(root, "for-each-ref", "--contains", commit, "refs/remotes")
    pushed = task.until == "push" and refs
    first = []  # what comes before everything else
    if errors and commit != head:
        first.append(
            f"HEAD is a later commit that was not checked ({errors[0]}). Did you make "
            "it? Then have it reviewed before a push."
        )
    elif errors and pushed:
        first.append(
            "Say in the final answer that it was not checked before the commit."
        )
    elif errors:
        step = _late_review(task, errors)
        if step:
            return step
        if not checked.get("skipped"):
            first.append(
                "Say in the final answer that it was reviewed after the commit."
            )
    staged = [path for _, path in GUARD["staged_changes"](root, head)]
    # The plan and what was changed before the task were named when it was staged.
    known = {task.state.get("plan"), *task.state.get("before", [])}
    left = sorted({*staged, *_unstaged(root)} - known)
    merging = _git(root, "rev-parse", "-q", "--verify", "MERGE_HEAD")
    if left and not merging:  # an open merge has the files of others in the index
        again = "`git add` it and take the next step again"
        if task.name and any(map(GUARD["is_code"], left)):
            again = f"{_reopen(task)}, then follow the next step that it prints"
        elif task.name:
            again = (
                "`git add` it, which needs no contract, and run "
                f"`{NEXT_CMD} --no-contract --until {task.until}`"
            )
        first.append(
            f"Not committed: {_files(left)}. Did this task change any of it? Then the "
            f"task is not finished: {again}."
        )
    if task.until == "commit" or pushed:
        title = f"commit {commit[:12]} is {'pushed' if pushed else 'made'}"
        step = final(title, checked, task)
        step.do[:0] = first
        return step
    branch = _git(root, "symbolic-ref", "--short", "-q", "HEAD")
    remote = _remote(root, branch)
    if not remote:
        return stop(["The repository has no remote. Ask the user where to push."])
    if branch and (
        newer := _git(root, "log", "--format=%h %s", f"HEAD..{remote}/{branch}")
    ):
        return merge(task, f"{remote}/{branch}", newer.split("\n"), first)
    do = first
    if checked.get("missing_checks"):
        do.append(
            f"The project lacks: {', '.join(checked['missing_checks'])}. Unless the "
            "user was asked in this conversation, nobody can answer or the repository "
            "belongs to others, ask before the push: add them first and push them too, push without them this time, or "
            "never ask again in this repository (ENGINEERING.md, Basic checks)."
        )
    do.append(
        "The checks of this task ran on these files: do not repeat them, and a hook for "
        "the push runs by itself. Does the project require other checks before a push? "
        "Run those."
    )
    if checked.get("before_push"):
        scan = checked["before_push"].replace("<remote>", remote)
        do.append(
            f"Look for secrets: `{scan}`. Exit 1: do not push; tell the user the kind, "
            "the file and the commit, never the value. Exit 2: it could not run; go on "
            "and say so in the final answer."
        )
    new = "" if _git(root, "config", "--get", f"branch.{branch}.merge") else "-u "
    push = f"{new}{remote} {branch}" if branch else f"{remote} HEAD:<branch>"
    do.append(f"`git push {push}`")
    step = Step("push", "push the commit", do)
    step.notes.append(
        "The push succeeded and this step comes back? Then it is done. It was rejected "
        "because the remote has newer commits? `git fetch` and take the next step "
        "again; never force it."
    )
    there = f"--remotes={remote}" if remote in _git(root, "remote").split() else ""
    if skipped := _without_review(task, "HEAD", "--not", there or "--remotes"):
        step.notes.append(_say_skipped(skipped))
    outgoing = _git(root, "log", "--format=%h %s", f"{remote}/{branch}..HEAD")
    others = [
        c for c in outgoing.split("\n") if c and not commit.startswith(c.split()[0])
    ]
    if others:
        step.notes.append(
            f"These commits go with it: {'; '.join(others[:SHOWN_FILES])}. Name them in "
            "the final answer; ask first if they are clearly not meant for a push."
        )
    return step


def _state_file(task: Task) -> Path | None:
    if task.name is None or not task.repo.is_git:
        return None
    return GUARD["_git_path"](task.root, f"{STATE_DIR}/{task.name}")


def remember_last(task: Task, step: Step) -> None:
    """Which task commit_guard.py should ask about after its next command."""
    if not task.repo.is_git or step.id in ("choose", "start") or task.merge_slug:
        return
    last = {"contract": task.name, "until": task.until, "docs": OPTIONS["docs"]}
    with suppress(OSError):
        path = GUARD["_git_path"](task.root, LAST_TASK)
        if step.id == "done":  # what comes now belongs to another task
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(last) + "\n", encoding="utf-8")


def last_task(root: Path) -> dict[str, Any]:
    path = GUARD["_git_path"](root, LAST_TASK)
    try:
        last = json.loads(path.read_text(encoding="utf-8"))
        known = last["until"] in ENDINGS and isinstance(last["contract"], str | None)
    except (OSError, ValueError, TypeError, KeyError):
        known = False
    if not known:
        raise GUARD["GuardError"]("no task to go on with: name it with --contract")
    return last


def load_state(task: Task) -> dict[str, Any]:
    path = _state_file(task)
    with suppress(OSError, ValueError):
        state = json.loads(path.read_text(encoding="utf-8")) if path else {}
        if isinstance(state, dict) and state.get("until") in ENDINGS:
            return state
    return {}


def remember(task: Task, state: dict[str, Any], step: Step) -> None:
    """Keep the ending, and say so when the same step keeps coming back."""
    said = [step.id, step.title, *step.do]
    times = 1
    if state.get("step") == said:
        times = state.get("times", 0) + (not task.reread)
    if times >= REPEATED and step.id not in ("done", "review"):
        step.notes.append(
            f"This same step came {times} times. Do not just repeat it: find out why "
            "it does not count. If only the user can solve it, set its criterion to "
            "`blocked` or report it in the final answer."
        )
    path = _state_file(task)
    if path is None:
        return
    with suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        new = {"until": task.until, "step": said, "times": times, "after": task.after}
        new |= {key: state[key] for key in KEPT if key in state}
        if not OPTIONS["docs"]:
            new["docs"] = False
        path.write_text(json.dumps(new) + "\n", encoding="utf-8")


def _contract_changes(repo: Any) -> list[str]:
    """Contracts that are new or changed since HEAD; outside Git, all of them."""
    names = CONTRACT["worktree_names"](repo)
    if not repo.is_git:
        return names
    born = CONTRACT["_rev_exists"](repo, "HEAD")
    committed = CONTRACT["_tree_blobs"](repo, "HEAD") if born else {}
    return [
        name
        for name in names
        if CONTRACT["_worktree_blob"](repo, CONTRACT["_rel"](name))
        != committed.get(CONTRACT["_rel"](name))
    ]


def _just_committed(repo: Any, names: list[str]) -> list[str]:
    """Contracts in the last commit whose task has not come to its end."""
    if not repo.is_git:
        return []
    paths = _git(repo.root, "show", "--format=", "--name-only", "-z", "HEAD")
    files = {path.strip("\n") for path in paths.split("\0")}
    return [
        name
        for name in names
        if CONTRACT["_rel"](name) in files
        and _last_step(repo, name) not in ("", "done")
    ]


def _last_step(repo: Any, name: str) -> str:
    return load_state(Task(repo, "", name)).get("step", [""])[0]


def _newer_documents(root: Path, paths: list[str]) -> bool:
    """Whether documentation changed after the last commit, so that this commit was
    the one of an earlier task. Older changes of the user do not count."""
    committed = int(_git(root, "log", "-1", "--format=%ct") or 0)
    for path in paths:
        full = root / path
        with suppress(OSError):
            changed = (full if full.exists() else full.parent).stat().st_mtime
            if not GUARD["is_code"](path) and changed >= committed:
                return True
    return False


def work_step(task: Task, changed: list[str]) -> Step:
    root = task.root
    if task.repo.is_git:
        unmerged = GUARD["unmerged_paths"](root)
        if unmerged:
            return stop([f"Resolve the merge conflicts in {_files(unmerged)}."])
    if task.name:
        still_open = [
            c
            for c in task.report["criteria"]
            if c["id"] in task.report["open"] and c["status"] != "blocked"
        ]
        if task.repo.is_git and task.name not in changed and not still_open:
            commit = _git(root, "log", "-1", "--format=%H", "--", task.path)
            if task.until == "finish":
                step = final(f"this contract is in commit {commit[:12]}", {}, task)
                step.notes.append("Further work needs its own contract.")
                return step
            return committed_step(task, commit)
        step = contract_step(task) or (
            check_scripts(task) if task.repo.is_git else None
        )
        if step:
            return step
        if not task.repo.is_git:
            last = review(task, "", {}, "the changed files as they are")
            last.do[-1] = "Fix what blocks and have only the fixes looked at again."
            last.do += final("", {}, task).do
            last.notes = [
                "Without Git no script can check the review. Started already? Wait for "
                "it. Reviewed and nothing blocks? Then this counts as DONE: do only the "
                "points after the review. The same when the user said in this "
                "conversation to go on without one: then say so in the final answer."
            ]
            return last
    elif task.until != "finish":
        record, head = _record(root), GUARD["head_commit"](root)
        clean = not GUARD["staged_changes"](root, head)
        tree = _git(root, "rev-parse", "HEAD^{tree}")
        if clean and record and "parent" in record and record["index_tree"] == tree:
            if not _newer_documents(root, _unstaged(root)):
                return committed_step(task, head)
    return finish_step(task) if task.until == "finish" else commit_step(task)


def next_step(
    where: Path,
    ref: str | None,
    until: str | None,
    no_contract: bool,
    after: bool = False,
) -> tuple[Task, Step]:
    repo = CONTRACT["find_repo"](where)
    task = Task(repo, until or "finish", after=after)
    if no_contract:
        if not repo.is_git:
            return task, final("without Git there is nothing to check here", {}, task)
        step = work_step(task, [])
        remember_last(task, step)
        return task, step
    changed = _contract_changes(repo)
    names = CONTRACT["worktree_names"](repo)
    if ref is None:
        ended = [n for n in changed if _last_step(repo, n) == "done"]
        found = [n for n in changed if n not in ended] or _just_committed(repo, names)
        if len(found) > 1:
            return task, choose(found, "New or changed")
        if not found:
            step = start(repo.root, task.until)
            if ended:
                step.notes[0] = (
                    f"Finished before and not committed: {_slugs(ended)}. Is your task "
                    f"one of them? Then: `{NEXT_CMD} --contract <slug>"
                    f"{_ending(task.until)}`"
                )
            return task, step
        task.name = found[0]
    elif any(Path(ref).stem in (CONTRACT["_slug_of"](n), Path(n).stem) for n in names):
        task.name = CONTRACT["resolve_name"](names, ref)
    else:
        slug = ref if CONTRACT["SLUG_RE"].fullmatch(ref) else "<slug>"
        return task, start(repo.root, task.until, slug)
    task.state = load_state(task)
    kept = task.state.get("until", "finish")
    if ref is None and until not in (None, kept):  # perhaps meant for another task
        return Task(repo, until or kept), choose([task.name], "Unfinished")
    task.until = until or kept
    if task.state.get("docs") is False:  # the user forbade it when the task began
        OPTIONS["docs"] = False
    task.report = CONTRACT["cmd_report"](repo, task.name, False).data
    step = work_step(task, changed)
    if ref is None:
        if step.id == "done":  # perhaps of an earlier task
            return Task(repo, until or "finish"), choose([task.name], "Finished")
        step.notes.append(
            f"This is contract {task.slug}: {task.report['title']}. Another task? Use "
            "--contract with its slug or, for a new task, with a new one."
        )
    remember(task, task.state, step)
    remember_last(task, step)
    return task, step


def _slugs(names: list[str]) -> str:
    return ", ".join(CONTRACT["_slug_of"](name) for name in names)


def choose(names: list[str], what: str) -> Step:
    return Step(
        "choose",
        "name the contract of this task",
        [
            f"{what} contracts: {_slugs(names)}. Does one of them belong to your task? "
            "Use its slug below.",
            "A new task? Use a new slug.",
        ],
    )


def _again(task: Task, step: Step) -> str | None:
    """The command that gives the step after this one."""
    if step.id in ("arrive", "ready"):
        return f"{NEXT_CMD} --arrive asked" if step.id == "arrive" else None
    if step.id == "done" or not task.repo.is_git and step.id == "review":
        return None
    if task.name:
        return f"{NEXT_CMD} --contract {task.slug}"
    if task.merge_slug:
        return f"{NEXT_CMD} --contract {task.merge_slug} --until {task.until}"
    if step.id == "choose":  # the default would replace the one it remembers
        return f"{NEXT_CMD} --contract <slug>{_ending(task.until)}"
    if step.id == "start":
        return f"{NEXT_CMD} --contract <slug> --until {task.until}"
    return f"{NEXT_CMD} --no-contract --until {task.until}"


def _with_options(text: str) -> str:
    """The same commands, without a look at the documentation sources if so asked."""
    if OPTIONS["docs"]:
        return text
    return re.sub(
        rf"{re.escape(SKILLS)}/agentic-code-qa/(?:next_step|repo_scan)\.py"
        r"|contract\.py new\b",
        lambda command: f"{command[0]} --no-docs-sources",
        text,
    )


def render(task: Task, step: Step) -> str:
    kind = {"done": "DONE", "ready": "READY"}.get(step.id, "NEXT STEP")
    lines = [f"{kind}: {step.title}"]
    lines += [f"  {number}. {text}" for number, text in enumerate(step.do, 1)]
    lines += [f"Note: {note}" for note in step.notes]
    if step.id not in ("done", "arrive", "ready") and task.repo.is_git:
        ending = f"The task ends with: {ENDINGS[task.until]}."
        if task.until == "finish":
            ending += (
                " Add --until commit or --until push only if the user asked for it."
            )
        lines.append(ending)
    again = _again(task, step)
    if again and step.id == "arrive":
        lines.append(f"After the answer, whatever it was, run: {again}")
    elif again and step.id in LEADS_ON:
        lines.append(f"The last command prints the next step. If not, run: {again}")
    elif again:
        lines.append(f"Then run: {again}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Say what the next step of the current task is."
    )
    parser.add_argument("--repo", help="Directory of the project (default: current)")
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--contract", metavar="SLUG", help="The contract of the task")
    which.add_argument(
        "--no-contract", action="store_true", help="Only documentation is changed"
    )
    which.add_argument(
        "--arrive",
        nargs="?",
        const="look",
        choices=["look", "asked"],
        help="Say what this computer lacks for the project and the user was not asked "
        "about; `asked` remembers in this clone that the user was asked",
    )
    which.add_argument(  # for commit_guard.py: the task of the last step
        "--continue", dest="last", action="store_true", help=argparse.SUPPRESS
    )
    parser.add_argument(  # for contract.py: it has just changed something
        "--after", action="store_true", help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--no-docs-sources",
        action="store_true",
        help="Do not read the documentation source configuration",
    )
    parser.add_argument(
        "--until",
        choices=list(ENDINGS),
        help="How the task ends; commit and push only when the user asked for it. It "
        "is remembered for the contract (default: finish, the files stay uncommitted)",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON")
    args = parser.parse_args(argv)
    OPTIONS["docs"] = not args.no_docs_sources
    where = Path(args.repo or Path.cwd())
    try:
        if args.arrive:
            task = Task(CONTRACT["find_repo"](where), "finish")
            step = arrive(task.root, args.arrive == "asked")
        else:
            if args.last:
                last = last_task(where)
                args.contract, args.until = last["contract"], last["until"]
                args.no_contract, args.after = args.contract is None, True
                OPTIONS["docs"] = last.get("docs") is not False
            task, step = next_step(
                where, args.contract, args.until, args.no_contract, args.after
            )
    except Problem as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        print(f"next_step.py: error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        data = {
            "ok": True,
            "step": step.id,
            "title": step.title,
            "do": step.do,
            "notes": step.notes,
            "then": _again(task, step),
            "until": task.until,
            "contract": task.path if task.name else None,
        }
        print(_with_options(json.dumps(data, indent=2, ensure_ascii=False)))
    else:
        print(_with_options(render(task, step)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
