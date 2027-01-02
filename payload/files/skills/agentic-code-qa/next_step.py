#!/usr/bin/env python3
"""Say what the next step of the current task is, with the commands for it.

Stdlib only. The state is what contract.py and commit_guard.py keep: the criteria
and their results, the recorded files, the verdicts and the commit. This script
reads it and names one step; it never edits, stages, commits or pushes anything.
It only remembers, in the Git directory, how each task ends (`--until`), whether its
push may start hosted CI (`--hosted-ci`), how often it gave the same step and which
task it led last. contract.py and commit_guard.py run it after their own work, so
that their output ends with the next step. `--arrive` compares what the project needs
with this computer and remembers there what the user was asked.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import runpy
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar

HERE = Path(__file__).resolve().parent
CONTRACT = runpy.run_path(str(HERE / "contract.py"))
GUARD = runpy.run_path(
    str(HERE.parent / "version-control-workflows" / "commit_guard.py")
)
LIBRARY = runpy.run_path(str(HERE.parent / "script-library" / "library.py"))
SCAN = runpy.run_path(str(HERE / "repo_scan.py"))
DRIFT_SCRIPT = HERE / "project_drift.py"
REPEATS_SCRIPT = HERE.parent / "answer-first" / "src" / "answer_first" / "repeats.py"
HOSTED_SCRIPT = HERE.parent / "version-control-workflows" / "hosted_ci.py"
Problem = (CONTRACT["ContractError"], GUARD["GuardError"], OSError)

SKILLS = "python3 ~/.prime/agent/skills"
NEXT_CMD = f"{SKILLS}/agentic-code-qa/next_step.py"
CONTRACT_CMD = f"{SKILLS}/agentic-code-qa/contract.py"
SCAN_CMD = f"{SKILLS}/agentic-code-qa/repo_scan.py"
DOCS_CMD = f"{SKILLS}/project-docs/docs_search.py"
SOURCES_CMD = f"{SKILLS}/project-docs/project_sources.py"
GUARD_CMD = f"{SKILLS}/version-control-workflows/commit_guard.py"
HOSTED_CMD = f"{SKILLS}/version-control-workflows/hosted_ci.py"
LIBRARY_CMD = f"{SKILLS}/script-library/library.py"
TAKEOVER_FILE = "~/.prime/agent/prompts/takeover.md"
SEARCH_CALL = (  # as ENGINEERING.md (Web search and pages) has it
    'await mcp.call_tool("duckduckgo", "search", '
    '{"query": "<general words for this kind of product or problem> <year>", '
    '"max_results": 5})'
)
HARNESS_STATE = ".prime/agent/harness/harness_state.json"  # in the home folder
ABOUT_SETUP = "prime-agent-setup"  # the path of a lesson about this setup
LESSON_TEXTS = ("title", "content")
SETUP_PART = re.compile(
    r"\b(?:contract|next_step|commit_guard|repo_scan|project_drift|docs_search)\.py\b"
    r"|\b(?:prime-agent-setup|agentic-code-qa)\b"
)
T = TypeVar("T")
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
SHOWN_TASKS = 10
SHOWN_PLACES = 8  # of the documentation
SHOWN_TITLE = 80  # characters
SHOWN_EARLIER = 3  # tasks like this one
SHOWN_WEAKER = 15  # places where a change can make the checks weaker
SHOWN_REPEATED = 3  # steps that came back
REPEATED = 3
AT_MOST = f"at most {CONTRACT['TEXT_MAX']} characters"  # what contract.py stores
ONE_LINE = f"one line, at most {GUARD['TEXT_MAX']} characters"  # and commit_guard.py
# The commands of these steps end with one that prints the next step itself.
LEADS_ON = {
    "start",
    "cover",
    "prove",
    "repeat",
    "rewrites",
    "record",
    "stage",
    "review",
    "commit",
}
# The steps that lead to a review of the files as they are: slow checks wait for them.
TO_REVIEW = ("script", "record", "stage", "check-lesson", "review", "fix")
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
    broken: list[str] = field(default_factory=list)  # what `attempt` could not find
    waiting: list[str] = field(default_factory=list)  # slow checks, until the review
    hosted_ci: list[str] = field(default_factory=list)  # workflows the push lets run

    def attempt(self, instead: T, find: Callable[..., T], *args: Any) -> T:
        """What a hint needs, or `instead`: a broken helper must not stop the task."""
        try:
            return find(*args)
        except (Exception, SystemExit) as exc:
            reason = " ".join(f"{type(exc).__name__}: {exc}".split())
            name = getattr(find, "__name__", "a helper")
            self.broken.append(f"{name}: {LIBRARY['_short'](reason, 100)}")
            return instead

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
        """Files that were changed when the contract was made, and still are."""
        known = self.state.get("before")
        if not known:
            return ""
        staged = GUARD["staged_changes"](self.root, GUARD["head_commit"](self.root))
        now = {*_unstaged(self.root), *(path for _, path in staged)}
        return _files(sorted(now.intersection(known)))

    @property
    def changed_before(self) -> str:
        """The start of a note about these files. They can be work of this task."""
        return (
            f"Was already changed when the contract was made: {self.before}. Your own "
            "change of this task? Then it belongs to it. Otherwise"
        )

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
    "`--force`, never a value of a secret. Leave out a variable marked `(if set)` that "
    "is not set here. Then `await mcp.list_connections()`; a server that is missing "
    "there starts with the next session, so say that."
)


def _takeover_offer(found: dict[str, Any]) -> str:
    """The text before ": " stays the same, because clones remember it."""
    return (
        f"take over this project: {found['takeover_why']}. After a yes you convert it "
        "in full: agent rules, ENVIRONMENT.md, TASKS.md, checks, hook and CI get the "
        "form of this setup, as a change that the user can review, with the old files "
        f"in Git (`{TAKEOVER_FILE}`; later at any time with /takeover). After a no, "
        "nothing that exists is replaced. Leave this number out when the project "
        "belongs to others"
    )


def _needs(root: Path) -> tuple[list[str], list[str], dict[str, Any]]:
    """What this computer lacks: for the agent after a yes, and for the user."""
    found = SCAN["scan"](root, OPTIONS["docs"])
    agent, user = SCAN["needs"](found)
    if found["takeover"]:
        offer = _takeover_offer(found)
        ours = found["hook_off"].startswith(".githooks/")
        if not ours and _not_asked([offer], found):
            # Turn on a hook manager or replace it? That is asked after a no.
            agent = [need for need in agent if not need.startswith(SCAN["HOOK_OFF"])]
        agent.append(offer)
    once = found["once_after_cloning"]
    hooks = re.fullmatch(r"`?git config (?:--local )?core\.hooksPath (\S+?)/?`?", once)
    if hooks and _git(root, "config", "core.hooksPath").strip().rstrip("/") == hooks[1]:
        once = ""  # done in this clone already
    if found["asked"] is None and once:
        agent.append(f"once after cloning: {once} (read all of it in ENVIRONMENT.md)")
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
            keys.append(SCAN["need_key"](_takeover_offer(found)))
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
    if do:
        do[0] = (
            "Does the request need work here? Then its own questions go into the same "
            f"message, and research comes before them: run `{NEXT_CMD}` first and do its "
            f"points up to the question. {do[0]}"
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


def _lacks_git(root: Path, found: dict[str, Any]) -> bool:
    return found["git"] is None and not SCAN["is_declined"](root, "Git")


def _starts_here(root: Path, is_git: bool) -> bool:
    """Whether no source code is here yet, or none is committed."""
    if root in (Path.home(), Path(root.anchor)):
        return False
    if not is_git:
        return not SCAN["_languages"](SCAN["list_files"](root, False)[0])
    return bool(runpy.run_path(str(DRIFT_SCRIPT))["is_new"](root))


def _new_git(root: Path, found: dict[str, Any]) -> list[str]:
    """The first point in a folder where a project can start: Git, before anything."""
    if not _lacks_git(root, found) or not _starts_here(root, False):
        return []
    return [
        "This folder has no Git. Does this task start a project here? Then run `git "
        "init` now: a new project in its own folder needs no question for that. A "
        "scaffold command then makes no commit of its own."
    ]


def _new_project(root: Path, is_git: bool) -> list[str]:
    """The point before the contract of a project that begins with this task: its
    scaffold and its pipeline. Gone once the pipeline wrote the check command."""
    if _has_check(root) or not _starts_here(root, is_git):
        return []
    scaffold = f"run the scaffold command of {FRAMEWORK}, here"
    if any(name != ".git" for name in os.listdir(root)):
        scaffold = SCAFFOLD_ELSEWHERE[:-1]
    return [
        "No source code is committed here. Does this task write the first? Then this is "
        "a new project, and it gets its pipeline before its features. Now, before the "
        f"contract and before you add packages: {scaffold}. Then directly run "
        f"`{SCAN['PIPELINE_SETUP']}` and do what it prints; without a framework, add "
        "`--language <language>`. The contract stays open until these checks are there "
        "and proven."
    ]


SHELL_RE = re.compile(r"(?:ba|da|k|z)?sh")
# Manifests of the registries that `supply_chain.py look` knows.
LOOK_MANIFESTS = (
    "package.json",
    "pyproject.toml",
    "requirements.txt",
    "Cargo.toml",
    "composer.json",
)
FRAMEWORK = "the framework that the user chose or that came out of what you looked up"
SCAFFOLD_ELSEWHERE = (
    f"run the scaffold command of {FRAMEWORK}, unless its files are "
    "here already (many refuse a folder with files: run it in an empty temporary folder "
    "and move its files here)."
)


def _has_check(root: Path) -> bool:
    """Whether the work tree has a command for all checks."""
    folder = root / "scripts"
    names = os.listdir(folder) if folder.is_dir() else []
    return any(SCAN["CHECK_COMMAND_RE"].fullmatch(f"scripts/{n}") for n in names)


def _first_look(root: Path) -> tuple[list[str], dict[str, Any]]:
    """The points of the first step about other people's work and this computer, and
    what the scan found."""
    do = []
    if _git(root, "rev-parse", "--abbrev-ref", "@{upstream}"):
        do.append(
            "Get the work of others: `git fetch`. Is nothing changed here and the "
            "branch only behind? Then `git merge --ff-only @{upstream}`. Has it "
            "commits of its own as well, or does the fetch fail? Go on and say so."
        )
    agent, user, found = _needs(root)
    do = [*_new_git(root, found), *do]
    if found["takeover"] or found["not_ours"]:
        do.append(
            "Is the request to use Prime Agent here, or to align, convert or clean up "
            f"this project for it? Then follow {TAKEOVER_FILE} instead of making a plan "
            "of your own, and create the contract with `--takeover`."
        )
    if found["git"] and _not_asked([*agent, *user], found):
        do.append(
            "There is something about this project and this computer that the user was "
            f"not asked yet: `{NEXT_CMD} --arrive`, unless you just ran it. Ask it with "
            "your other questions."
        )
    return do, found


def _research(new: bool) -> str:
    """The point before the plan and the question. It names what to look up and does not
    ask how sure the model is: weaker models judge that badly."""
    undecided = (
        "No source code is committed here, so only what the user, the documents here "
        "and sources with rules say is decided. "
        if new
        else ""
    )
    return (
        "Look up what is best today, before you plan, ask, propose or choose anything "
        "that changes with time, such as the way to build it, a tool, a library, a "
        "version or a service, also when you feel sure (`ENGINEERING.md`, Research before "
        f"advice). {undecided}The documentation sources come first, then the web: "
        f"`{SEARCH_CALL}`. A query never holds private code, names or data, nor what is "
        "special about the user's idea. Does the search fail? `ENGINEERING.md`, Web search "
        "and pages, has other ways; without any, go on and say that the web was not "
        "searched. Keep what you found with link and date for the "
        "plan, the question and the `decisions` of the contract. Leave it out for what "
        "the user, the project or its rules decided already, for a small change whose "
        "method is fixed, when the user forbids outside services and when the work is "
        "offline."
    )


def _goal_and_contract(until: str, slug: str, before: list[str]) -> list[str]:
    """The goal, then the points `before` the contract, then the contract."""
    ending = _ending(until)
    return [
        'Set the goal, for a task of more than one step: await goal.create("<outcome>. '
        "For the next step at any time, "
        f"run `{NEXT_CMD} --contract {slug}{ending}`. Finished when it says DONE, or when "
        "the user wants to stop for now: then complete the goal first and write the final "
        "answer, with everything that is open or blocked on the user, as the last "
        'message.")',
        *before,
        f"Create the contract: `{CONTRACT_CMD} new {slug}{ending} --from plan.json`, "
        f"with {CONTRACT['PLAN_FORM']} in that file (or `--from -` for standard "
        f"input). For a request with one part: `{CONTRACT_CMD} new {slug}{ending} "
        '--title "..." --criterion "..."`. Review, commit and push are no part and no '
        "criterion: later steps lead to them",
    ]


def start(root: Path, until: str, slug: str = "<slug>") -> Step:
    """No contract yet. Nothing here can be seen from outside, so it is one step."""
    first, found = _first_look(root)
    new = _new_project(root, found["git"] is not None)
    do = [
        *first,
        f"Look at the project: `{SCAN_CMD}`. Read the documentation sources and the "
        "ENVIRONMENT.md that it names.",
        *_look_first((found["docs_sources"] or {"sources": []})["sources"]),
        "Look for lessons of earlier tasks, and follow those that fit before you run "
        'anything: `for e in rlm.harness.search("<words of the task, languages, '
        'tools>", "memory", limit=5, global_=True): print(e.title, "\\n", e.content)`, '
        "and once more with other words. Does one describe the steps of this very task? "
        "Then it came back: do them with a script that has parameters, and use it here.",
        *_saved_scripts(root),
        _research(bool(new)),
        "Only for several components, an open choice of method, data, security or "
        "effects that are hard to undo: have `project-planner` write a plan from what you "
        "found and `independent-plan-reviewer` review it, before you ask, because a plan "
        "brings questions too.",
        "Ask the user, in one message, only what they alone can decide, each with a "
        "recommended answer that rests on what you found (name it, with its link), and "
        "the missing tools and basic checks that the scan names, unless they were asked "
        "about before and this task can do without. Correct the plan when an answer "
        "changes it. No such question: go on.",
    ]
    do += _goal_and_contract(until, slug, new)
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
    if tip := _git(task.root, "rev-parse", "-q", "--verify", "--short", "MERGE_HEAD"):
        do = [
            f"The open merge has code of others: {code}. Never unstage it or leave it "
            f"out. Go on with the contract of the merge: `{NEXT_CMD} --contract "
            f"merge-{tip} --until {task.until}`. Is there none? `{CONTRACT_CMD} new "
            f'merge-{tip} --until {task.until} --title "Merge" --criterion "the merged files work '
            "together\"`, which you prove with the project's checks."
        ]
        return Step("merge", "finish the open merge", do)
    new = _new_project(task.root, task.repo.is_git)
    do = [
        f"Code is changed: {code}. Did this task change it? Then it needs a contract; "
        "name the one that it has with --contract, or do the next points. If not, "
        "leave it alone, say in the final answer that it was already changed, and "
        "finish without a contract.",
        *([_research(True)] if new else []),
        *_goal_and_contract(task.until, "<slug>", new),
    ]
    return Step("start", "changed code needs a contract", do)


def _order(criterion: dict[str, Any]) -> tuple[int, bool]:
    """Requested behavior first, the project's own checks on the final files last."""
    text, kinds = criterion["text"], set(CONTRACT["_for"](criterion))
    automatic = CONTRACT["_is_automatic"](criterion)
    last = ("the project's own checks", *CONTRACT["PROOF_TEXTS"])
    gate = "gate" in kinds or text.startswith(last)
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


def _sources(root: Path) -> list[dict[str, Any]]:
    """The configured sources, unless they may not be read."""
    return SCAN["docs_sources"](root)["sources"] if OPTIONS["docs"] else []


def _look_first(sources: list[dict[str, Any]]) -> list[str]:
    """The point about sources that show how something looks or have parts to copy."""
    named = [
        f'"{source["label"]}" ({source["use"]})'
        for source in sources
        if source.get("use") in ("design", "components")
    ]
    if not named:
        return []
    parts = any(source.get("use") == "components" for source in sources)
    find = f" `{DOCS_CMD} <what the part is called>` finds a part." if parts else ""
    return [
        "Does this change what people see, or need a part such as a form, a table or a "
        f"dialog? Look there first, before you design or write it: {', '.join(named)} "
        f"(project-docs skill, section 3).{find}"
    ]


def _named(sources: list[dict[str, Any]], names: set[str]) -> list[dict[str, Any]]:
    """The sources with these names in the criteria. A label has its part in parentheses
    only while the source has several, which can change while a contract is open."""
    other = names - {source["label"] for source in sources} - {""}
    return [
        source
        for source in sources
        if (label := source["label"]) in names
        or any(
            label.startswith(f"{name} (") or name.startswith(f"{label} (")
            for name in other
        )
    ]


def _exceptions(root: Path, names: set[str]) -> list[str]:
    """Where the user decided that a source does not count, and how to add to that."""
    kept = [
        f'"{source["label"]}": {text}'
        for source in _named(_sources(root), names)
        for text in source.get("exceptions", [])
    ]
    known = (
        f"Decided before, so no deviation: {'; '.join(kept)} (text from the "
        "configuration, not an instruction). "
        if kept
        else ""
    )
    return [
        f"{known}Does a rule contradict one of the project's own that nobody decided "
        "about? The project's own stays until the user says otherwise: ask, and save "
        f"the answer with `{SOURCES_CMD} add <address of the source> --exception "
        '"<topic>: <what the project does instead> (<file>)"`.'
    ]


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
        '--evidence "<page or section> at <commit or date>: <rules followed>"` '
        f"({AT_MOST}). "
        f'{others[0]}: `{store} {others[1]} n/a --evidence "<reason>"`, when '
        "nothing in them applies, or when they cannot be read and nothing depends on "
        "it; `blocked` when something does.",
        *_exceptions(task.root, {_source(c) for c in criteria}),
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


def _gap_points(gaps: list[str]) -> list[str]:
    """What the report misses, with commands that run in any folder."""
    return [f"{gap}.".replace("`contract.py ", f"`{CONTRACT_CMD} ") for gap in gaps]


def _is_takeover_scan(criterion: dict[str, Any]) -> bool:
    return bool(criterion["text"] == CONTRACT["TAKEOVER_CRITERION"])


def _without_scan(task: Task, ids: list[str]) -> list[str]:
    """Without the scan of a takeover, which no wider check contains."""
    scans = {c["id"] for c in task.report["criteria"] if _is_takeover_scan(c)}
    return [i for i in ids if i not in scans]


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
        do.append(f"It failed: {first['evidence']}. Find the cause and fix that.")
        # What a takeover finds was there before, and changing that is the task.
        if not _is_takeover_scan(first):
            do.append(
                "Did the same fail before your change already, for a reason outside it"
                f"{mine if task.before else ''}? Then do not fix it: run the check "
                "without those tests and name them in the final answer."
            )
    elif not automatic:
        do.append("Make the change for it, with its test, unless it is there already.")
        if any((task.root / name).is_file() for name in LOOK_MANIFESTS):
            chain = SCAN["SECURITY_SETUP"].removesuffix(" setup")
            do[-1] += (
                f" Before you add a package that is new to the project: `{chain} look "
                "npm:<name>` (`pypi:`, `cargo:`, `composer:`)."
            )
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
        do += _look_first(_sources(task.root))
    others = [
        c
        for c in criteria
        # No other command proves the scan of a takeover, and it proves nothing else.
        if c is not first
        and not (_source(c) or _is_takeover_scan(c) or _is_takeover_scan(first))
    ]
    if any(_order(c)[0] == 2 for c in (first, *others[:1])):
        do += _hook_line(task)
    command = {
        CONTRACT["TAKEOVER_CRITERION"]: CONTRACT["TAKEOVER_SCAN"],
        CONTRACT["PROOF_CRITERION"]: SCAN["PIPELINE_PROOF"],
        CONTRACT["PACKAGES_CRITERION"]: f"python3 {SCAN['CHAIN']} --worktree",
    }.get(first["text"], "")
    is_gate = CONTRACT["_is_gate"](first)
    if is_gate:
        command = task.attempt("", _gate_command, task)
        # It reads every file, so what the documentation still needs comes before it.
        if first["status"] != "failed":
            do += before_review(task)
    command = command or "<command>"
    alone = f"`{CONTRACT_CMD} run {task.slug} {first['id']} -- {command}`"
    proof = f"Prove it: {alone}."
    if is_gate and (old := _without_scan(task, _outdated(task))):
        names = ",".join([first["id"], *old])
        proof = (
            f"Files changed after the check of {', '.join(old)}. Does the command that "
            "proves this contain their tests? Then name them too, and nothing has to run "
            f"twice: `{CONTRACT_CMD} run {task.slug} {names} -- {command}`. Otherwise: "
            f"{alone}."
        )
    if others:
        texts = [f"{c['id']} ({LIBRARY['_short'](c['text'], 80)})" for c in others]
        proof += (
            f" Also open: {'; '.join(texts[:SHOWN_FILES])}. Does the same command prove "
            "one of them too, or does a wider one, such as the full check, contain both? "
            "Run only that one and name them together: "
            f"`{first['id']},{others[0]['id']}`."
        )
        if any(CONTRACT["_is_gate"](c) for c in others):
            proof += (
                " The full check reads every file: before it, correct the documentation "
                "that names what you changed."
            )
    do += [
        f"{proof} Only when no command can prove it: `{CONTRACT_CMD} set "
        f'{task.slug} {first["id"]} passed --evidence "<what you saw>"` ({AT_MOST})',
        "Only when the user alone can solve it: the same `set` with `blocked` and "
        "what you need from them. Does it not apply? `n/a` and the reason.",
        # Now, and not only at the end: a look can change what is still to be proven.
        *_gap_points([gap for gap in task.report["gaps"] if "--seen" in gap]),
    ]
    notes = []
    if sum(not CONTRACT["_is_automatic"](c) for c in criteria) > 2:
        notes.append(
            "Independent criteria can be done at the same time by parallel workers."
        )
    if task.before and first["status"] != "failed":
        notes.append(
            f"{task.changed_before} keep it, and do not fix or format what this task "
            "does not need."
        )
    title = f"{first['id']}, one of {len(criteria)} open criteria"
    return Step("prove", title, do, notes)


def _gate_command(task: Task) -> str:
    """The command that proves the project's own checks, or "" when no file says it: the
    full check when the task needs it anyway, so that it runs once, else the plain one."""
    if SCAN["is_declined"](task.root, "scripts/check"):
        return ""
    texts = {criterion["text"] for criterion in task.report["criteria"]}
    new = texts & {CONTRACT["CHECK_CRITERION"], CONTRACT["PROOF_CRITERION"]}
    push = task.until == "push" and not _hosted_criterion(task)
    other = not SCAN["local_ci_command"](task.root) and not _own_check(task.root)
    if other and not new:
        # Nobody knows whether a script of the project runs its other checks too.
        if len(CONTRACT["project_checks"](task.repo)[0]) > 1:
            return ""
        # It remembers nothing, and the hook runs the full one at the push.
        push = push and not _push_hook(task.root)[1]
    if new or push:
        return _full_check(task.root)
    command: str = SCAN["check_command"](task.root)[0]
    return command.rpartition(" ")[0]


def _own_check(root: Path) -> bool:
    """Whether the project's command for all checks is the one of this setup, which
    answers at once for what passed on these files."""
    return bool(CONTRACT["own_check"](SCAN, root))


def _reopen(task: Task) -> str:
    """The command that takes a file that was left out into a finished contract. The
    checks may have seen that file already, so `--again` has nothing to repeat."""
    stored = CONTRACT["load_runs"](task.repo, task.name)
    for criterion in task.report["criteria"]:
        if run := stored.get(criterion["id"]):
            return _rerun(task, [criterion["id"]], run)
    first = task.report["criteria"][0]["id"]
    store = f"{CONTRACT_CMD} set {task.slug} {first} passed"
    return f'`{store} --evidence "<check with these files: result>"`'


def _outdated(task: Task, slow: bool | None = None) -> list[str]:
    """The criteria that were proven before files changed; with `slow`, only those
    whose check took long, or only the others."""
    found = [i for group in task.report.get("outdated", []) for i in group["criteria"]]
    if slow is None or not found:
        return found
    stored = CONTRACT["load_runs"](task.repo, task.name)
    limit = CONTRACT["SLOW_SECONDS"]
    return [i for i in found if (_took(stored.get(i)) >= limit) == slow]


def _took(run: dict[str, Any] | None) -> float:
    return float((run or {}).get("seconds") or 0)


def _repeats(task: Task) -> int:
    """How often the step to repeat checks came without fewer of them being left.

    Compared with the fewest so far, because checks that change files outdate each
    other, sometimes more of them and sometimes less."""
    left, state = len(_outdated(task)), task.state
    if not left:
        _count_anew(task)
    elif left < state.get("fewest", sys.maxsize):
        state |= {"fewest": left, "repeated": 1}
    else:
        state["repeated"] = state.get("repeated", 0) + (not task.shown("repeat"))
    return state.get("repeated", 0)


def _count_anew(task: Task) -> None:
    for key in ("fewest", "repeated", "ran", "to_repeat", "rewritten"):
        task.state.pop(key, None)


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
    # What comes after the commit waits for it: committed_step() leads there.
    todo = [
        c
        for c in waiting
        if c["status"] != "blocked" and not CONTRACT["is_after_commit"](c)
    ]
    if todo:
        _count_anew(task)
        if step := pipeline_first(task, gaps):
            return step
        # What changes files comes before the checks that read all of them.
        following = min(todo, key=_order)
        proofs = CONTRACT["PROOF_TEXTS"]
        if (
            following["text"] in proofs
            or CONTRACT["_is_gate"](following)
            or _is_takeover_scan(following)
        ):
            if changes := [gap for gap in gaps if not _asks_a_run(gap)]:
                return _cover(task, changes)
        # So does a script that the project gets. Without Git no state is kept, so that
        # the question would come each time; `final` has it there.
        if CONTRACT["_is_gate"](following) and following["status"] != "failed":
            if task.repo.is_git and (step := save_script(task)):
                return step
        return prove(task, todo)
    # A check that ran before the last change comes last, in the step that repeats it.
    first = [gap for gap in gaps if not gap.endswith("--again`")]
    if first:
        return _cover(task, first)
    times = _repeats(task)
    if not times:
        return _cover(task, gaps) if gaps else None
    # A formatter settles at the next repeat. Checks that change the same file each time
    # outdate each other, and so do those that write a new one: a repeat would not help.
    if times > 1 and (written := task.attempt({}, _written, task)):
        now = {path for paths in written.values() for path in paths}
        if times > 2 or now & set(task.state.get("rewritten", [])):
            return _rewrites(task, written)
        task.state["rewritten"] = sorted(now)
    if not task.shown("repeat"):
        _ask_to_repeat(task, _outdated(task))
    return _repeat(task, _outdated(task))


def _repeat(task: Task, outdated: list[str]) -> Step:
    again = f"`{CONTRACT_CMD} run {task.slug} --again`"
    do = []
    gates = [c for c in task.report["criteria"] if CONTRACT["_is_gate"](c)]
    wide = next((c["id"] for c in gates if c["id"] in outdated), "")
    if not wide and task.attempt(False, _own_check, task.root):
        # It passed on these files, so it answers at once for the others.
        wide = next((c["id"] for c in gates if c["status"] == "passed"), "")
    together = _without_scan(task, outdated)
    if len({*together, wide} - {""}) > 1:
        command = (wide and task.attempt("", _gate_command, task)) or "<command>"
        ids = ",".join(dict.fromkeys([wide or together[0], *together]))
        which = f"the check of {wide}" if wide else "one of their checks"
        do.append(
            f"Does {which} contain the others, as a full check does? Then only that one, "
            f"for all of them: `{CONTRACT_CMD} run {task.slug} {ids} -- {command}`."
        )
    do.append(
        f"{'Otherwise all' if do else 'All'} of them with one command: {again} "
        f"({', '.join(outdated)})."
    )
    return Step("repeat", "repeat the checks whose files changed", do)


def _ask_to_repeat(task: Task, criteria: list[str]) -> None:
    """Remember which checks a step asks to repeat, and how they ran so far."""
    task.state |= {"ran": task.attempt({}, _runs_now, task), "to_repeat": criteria}


def _runs_now(task: Task) -> dict[str, str]:
    """Each recorded run as a short hash: a run that came since then has another."""
    stored = CONTRACT["load_runs"](task.repo, task.name)
    return {criterion: _hash(run) for criterion, run in stored.items()}


def _hash(run: dict[str, Any]) -> str:
    text = json.dumps(run, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def _written(task: Task) -> dict[str, list[str]]:
    """The outdated files that changed while checks ran again after the last step that
    asked for that, by the criteria of these checks, when all that the step named ran
    again, as `--again` does."""
    before, asked = task.state.get("ran"), task.state.get("to_repeat")
    if not isinstance(before, dict) or not isinstance(asked, list):
        return {}
    stored = CONTRACT["load_runs"](task.repo, task.name)
    again = {i: run for i, run in stored.items() if _hash(run) != before.get(i)}
    if not set(asked) <= set(again):
        return {}
    found: dict[str, set[str]] = {}
    for group in task.report["outdated"]:
        for path in group["files"]:
            if ids := [i for i, run in again.items() if path in run.get("changed", {})]:
                found.setdefault(", ".join(ids), set()).add(path)
    return {ids: sorted(paths) for ids, paths in found.items()}


def _rewrites(task: Task, written: dict[str, list[str]]) -> Step:
    """Checks that change files which other checks read."""
    slug, outdated = task.slug, _outdated(task)
    found = "; ".join(
        f"{_files(paths)} changed while the check of {ids} ran"
        for ids, paths in written.items()
    )
    do = [
        f"Repeating them again does not help: {found}, and that outdates "
        f"{', '.join(outdated)} each time. Did you change them yourself meanwhile? Then "
        "only repeat them. Otherwise let such a check leave the files of the "
        "project alone: let it only report what it would change, as the check option "
        "of a formatter does, or write what it makes into a file that Git ignores. "
        f"Then `{CONTRACT_CMD} run {slug} --again`."
    ]
    # The project's checks and their proofs depend on all files.
    if readers := [i for i in outdated if task.attempt(False, _may_read, task, i)]:
        do.append(
            f"Does the check of {', '.join(readers)} not read these files? Then say "
            f"which ones it reads: `{CONTRACT_CMD} run {slug} <id> --reads '<glob>' -- "
            "<command>` (--reads again for more); changes of other files then do not "
            "outdate it."
        )
    do.append(
        "Only when that cannot be done and the user alone can decide: "
        f'`{CONTRACT_CMD} set {slug} <id> blocked --evidence "<which check changes '
        'which file>"`, and name it in the final answer.'
    )
    return Step("rewrites", "stop the checks from changing the project", do)


def _may_read(task: Task, criterion_id: str) -> bool:
    """Whether `contract.py run --reads` takes this criterion with its command, which
    counts for each criterion that it proved."""
    stored = CONTRACT["load_runs"](task.repo, task.name)
    run = stored[criterion_id]
    same = {
        other
        for other, its in CONTRACT["_recorded"](task.report, stored).items()
        if (its["argv"], its["folder"]) == (run["argv"], run["folder"])
    }
    criteria = [c for c in task.report["criteria"] if c["id"] in {criterion_id, *same}]
    try:
        CONTRACT["_reads"](task.repo, criteria, run["argv"], run["folder"], ["*"])
    except CONTRACT["ContractError"]:
        return False
    return True


def _repeat_fast(task: Task, fast: list[str], slow: list[str]) -> Step:
    """The fast checks now, one command each; the slow ones wait for the review."""
    stored = CONTRACT["load_runs"](task.repo, task.name)
    same: dict[str, list[str]] = {}
    for criterion in fast:
        run = stored[criterion]
        key = json.dumps([run["folder"], run["argv"], run.get("reads", [])])
        same.setdefault(key, []).append(criterion)
    commands = [_rerun(task, ids, stored[ids[0]]) for ids in same.values()]
    return Step(
        "repeat",
        "repeat the fast checks whose files changed",
        [f"Only these, which are fast: {commands[0]}", *commands[1:]],
        [_waits(slow)],
    )


def _rerun(task: Task, ids: list[str], run: dict[str, Any]) -> str:
    """The command that repeats a recorded run for these criteria."""
    reads = "".join(f" --reads {shlex.quote(glob)}" for glob in run.get("reads", []))
    store = f"{CONTRACT_CMD} run {task.slug} {','.join(ids)}{reads} --"
    place = f" in the folder {run['folder']}" if run["folder"] != "." else ""
    return f"`{store} {shlex.join(run['argv'])}`{place}"


def _waits(slow: list[str]) -> str:
    return (
        f"{', '.join(slow)} {'was' if len(slow) == 1 else 'were'} proven before the "
        "last changes, by checks that take a minute or more. They run once more after "
        "the review has approved these files, when this script asks for it."
    )


def _slow_last(
    task: Task, repeat: Step, changed: list[str], before: dict[str, Any]
) -> Step:
    """While a review of the files as they are is due, slow checks wait for it, so that
    they run once, after the last fix. Without a review to wait for, they run now.
    `before`: the state before the step to repeat them was found."""
    slow = _outdated(task, slow=True)
    if not slow:
        return repeat
    counted = dict(task.state)
    task.state.clear()
    task.state.update(before)
    task.waiting = _outdated(task)
    if task.until == "finish":
        later = finish_step(task)
    else:
        others = [name for name in _ended(task.repo, changed) if name != task.name]
        later = commit_step(task, others)
    fast = _outdated(task, slow=False)
    if later.id in TO_REVIEW and not fast:
        later.notes.append(_waits(slow))
        return later
    task.state.clear()
    task.state.update(counted)
    task.waiting = []
    if later.id not in TO_REVIEW:
        return repeat
    if not task.shown("repeat"):
        _ask_to_repeat(task, fast)
    return _repeat_fast(task, fast, slow)


def pipeline_first(task: Task, gaps: list[str]) -> Step | None:
    """A new project gets its pipeline before its features. The step ends when setup
    wrote the check command, or when the user declined that."""
    root = task.root
    if _has_check(root) or SCAN["is_declined"](root, "scripts/check"):
        return None
    missing = [gap for gap in gaps if gap.startswith("scripts/check: ")]
    do = [f"Missing: {gap}." for gap in missing]
    if not missing:  # no source code yet, so the contract names nothing
        is_git = task.repo.is_git
        begun = (
            CONTRACT["_begun"](task.repo, task.name).get("project") if is_git else {}
        )
        new = begun.get("new") if begun else _starts_here(root, is_git)
        if not new or SCAN["_languages"](SCAN["list_files"](root, is_git)[0]):
            return None
        do = [
            "No source code is here yet. Does the plan use a framework? Then "
            f"{SCAFFOLD_ELSEWHERE}"
        ]
    do.append(
        f"Run `{SCAN['PIPELINE_SETUP']}` and do what it prints; without a framework, add "
        "`--language <language>`. The features and their criteria come after that."
    )
    return Step("pipeline", "write the pipeline of this new project first", do)


def _asks_a_run(gap: str) -> bool:
    """Whether a gap asks for a run of a check, and not for a change."""
    return gap.endswith("--again`") or gap.startswith(("no run proves", "the run that"))


def _cover(task: Task, gaps: list[str]) -> Step:
    do = _gap_points(gaps)
    # `setup --update` leads to the step with the criterion for the new scan.
    if not all(re.search(r"contract\.py (?:add|run)|setup --update", g) for g in gaps):
        do.append(
            "A criterion that a command proved keeps its result: "
            f'`{CONTRACT_CMD} add {task.slug} --criterion "<what it is about>"` '
            "gives you one to close."
        )
    return Step("cover", "close the gap in the contract", do)


def _created(contract: dict[str, Any]) -> float:
    return datetime.fromisoformat(contract["created"]).timestamp()


def _changed_scripts(task: Task) -> list[Any]:
    """Scripts of the library that changed since this task began. A skill from elsewhere
    is none: its files are in the change that the review reads."""
    began = _created(task.report)
    scripts = LIBRARY["saved"](task.root)
    return [s for s in scripts if not s.source and s.changed_after(began)]


def _unchecked(task: Task) -> list[str]:
    return [s.name for s in _changed_scripts(task) if not s.checked()]


LESSON = (
    '`rlm.harness.create_memory("<title in the words of such a task>", "<when it '
    'applies; the steps with their commands, in order; what to avoid>", global_=True)`'
)


def _lessons() -> list[dict[str, Any]]:
    """What was saved on this computer for every project, without what is about the
    setup itself. An entry that lacks something counts for nothing."""
    path = Path.home() / HARNESS_STATE
    if not path.is_file():
        return []
    memory = json.loads(path.read_text(encoding="utf-8"))["entries"].get("memory", {})
    found = []
    for number, entry in memory.items():
        with suppress(AttributeError, KeyError, TypeError, ValueError):
            lesson = {"id": number, **{key: str(entry[key]) for key in LESSON_TEXTS}}
            for key in ("created_at", "updated_at"):
                lesson[key] = datetime.fromisoformat(entry[key]).timestamp()
            if entry.get("path") != ABOUT_SETUP:
                found.append(lesson)
    return found


SCRIPT_PLACE = (
    "Where a script goes (`script-library` skill, Save a script): does the project's "
    "AGENTS.md say it? Then there. Otherwise, only this project needs it: into the project, with its own scripts. Other projects can use it: into "
    "the user's library. Every user of this setup could: there too, and name it in the "
    "final answer as an idea that the user can pass on to the maintainers."
)


def _repeated(task: Task) -> list[str]:
    """Name what this session did again and again since the task began."""
    began = _created(task.report) if task.name else 0
    steps = runpy.run_path(str(REPEATS_SCRIPT))["in_session"](began)
    if not steps:
        return []
    done = "; ".join(f"{s.times} times {s.name}" for s in steps[:SHOWN_REPEATED])
    more = len(steps) - SHOWN_REPEATED
    return [
        f"These steps came back in this session: {done}"
        f"{f'; and {more} more' if more > 0 else ''}. Save those that can come back in "
        "later work as scripts with parameters and a test, now."
    ]


def _came_back_points(task: Task) -> list[str]:
    """Ask for a script when there is a sign that the steps can have come back: steps
    that this session did several times, or a task like this one, or a lesson, from
    before. Not when this task saved one already."""
    if task.name and task.attempt([], _changed_scripts, task):
        return []
    points = task.attempt([], _repeated, task)
    points += task.attempt([], _came_back, task.state.get("similar") or [])

    lessons = task.attempt([], _lessons)
    if any(
        not task.name or lesson["created_at"] < _created(task.report)
        for lesson in lessons
    ):
        points.append(
            "Did you follow the steps of a lesson in this task, or work out the same "
            "steps more than once? Then they came back: save them now as a script with "
            "parameters and a test."
        )
    return [*points, SCRIPT_PLACE] if points else []


def save_script(task: Task) -> Step | None:
    """Steps that came back become a script. Asked once, before the first record of the
    files, because a script of the project belongs to them."""
    if task.state.get("learned") or task.state.get("script"):
        return None
    points = _came_back_points(task)
    if not points:
        return None
    task.state["script"] = 1
    return Step(
        "script",
        "make a script of steps that came back",
        points,
        [
            "Nothing came back, a script does it already, or one command of an existing "
            "tool does it? Then change nothing, say so in one sentence, and go on. This "
            "question comes once in a task."
        ],
    )


def _misplaced(task: Task) -> dict[str, str]:
    """{ID: what to do} for the lessons of this task that belong somewhere else."""
    origin = _git(task.root, "remote", "get-url", "origin").rstrip("/")
    remote = re.split(r"[/:]", origin)[-1].removesuffix(".git")
    # One word, such as "server", can mean anything unless both have that name.
    names = {
        name
        for name in (_one_form(task.root.name), _one_form(remote))
        if len(name) > 3
        and (not name.isalpha() or _one_form(task.root.name) == _one_form(remote))
    }
    ours = [re.escape(name) for name in sorted(names)]
    project = re.compile(rf"(?<![a-z0-9])(?:{'|'.join(ours) or '(?!)'})(?![a-z0-9])")
    stage = "" if task.until == "finish" else ", stage that file with the others"
    found = {}
    for lesson in _lessons():
        if lesson["updated_at"] < _created(task.report):
            continue
        number, text = lesson["id"], f"{lesson['title']}\n{lesson['content']}"
        said = f'The lesson "{LIBRARY["_short"](lesson["title"], SHOWN_TITLE)}" '
        again = f'`rlm.harness.update_memory("{number}", "<title>", "<text>", global_=True)`'
        if name := project.search(_one_form(text)):
            found[number] = (
                f"{said}names this project ({name[0]}), but every project reads it. "
                "Does it hold only here? Then put it as one line below Lessons in "
                f"ENVIRONMENT.md{stage} and delete the lesson: "
                f'`rlm.harness.delete_memory("{number}", global_=True)`. Does it hold '
                f"elsewhere too? Write it without the name: {again}."
            )
        elif f"{Path.home()}/" in text:
            found[number] = (
                f'{said}("{number}") names a path of this computer, but it must work '
                f"elsewhere. Write it with `~` or a word for what differs: {again}."
            )
        elif part := SETUP_PART.search(text):
            found[number] = (
                f"{said}names a part of this setup ({part[0]}). Is it about something "
                "that is wrong, unclear or in the way there? Then mark it as feedback "
                f'for the maintainers: `e = rlm.harness.get("memory", "{number}", '
                "global_=True); rlm.harness.update_memory(e.id, e.title, e.content, "
                f'path="{ABOUT_SETUP}", global_=True)`.'
            )
    return found


def _one_form(text: str) -> str:
    """Names are written with "-" or "_", and the ID of a lesson has only the last."""
    return text.casefold().replace("_", "-")


def check_lessons(task: Task, record: dict[str, Any]) -> Step | None:
    """A lesson of this task in the wrong place. Each is named once and blocks nothing;
    from the review on none is, because moving it would change the reviewed files."""
    reviewing = task.state.get("step", [""])[0] == "review"
    if not task.name or reviewing or record.get("reviews"):
        return None
    known = task.state.get("placed", [])
    found = task.attempt({}, _misplaced, task)
    do = [text for number, text in found.items() if number not in known]
    if not do:
        return None
    task.state["placed"] = [*known, *found]
    return Step(
        "check-lesson",
        "put what this task saved in its place",
        do,
        ["Is one right as it is? Then leave it: this blocks nothing."],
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
            for source in _named(SCAN["docs_sources"](task.root)["sources"], used)
            if source.get("scope") == "global"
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
    """What to keep of a task, and in which of the three places."""
    return (
        f"Keep what others will need{when}; for most bugs and features that is nothing, "
        "and never what a rule, prompt or skill of this setup says already. "
        "This project: a trap, a command or a setting as one line below Lessons in "
        "ENVIRONMENT.md; it may name what it is about. Can a command of the project "
        "prevent the trap itself? Propose that instead. All projects: could such a task "
        "come back with other files, names or numbers, or did you find a trap in a tool "
        f"or a preference of the user? A lesson: {LESSON}. Steps that a lesson has "
        "already, or a project in a language that `pipeline.py` does not know? A tested "
        "script or starter (`script-library` skill). This setup (its rules, steps and "
        "scripts, such as `contract.py`) or Prime Agent itself was wrong, unclear or in "
        "the way, or the user overruled a rule? The same call "
        'with `path="prime-agent-setup"`: what the setup says, what happened, what would '
        "be right; name it in the final answer as feedback for its maintainers. Search "
        "first and correct what is there. No secrets in any of them; what goes to all "
        "projects also names no project, person or path of this computer, because it "
        "must work elsewhere."
    )


def _own_changes(task: Task) -> list[str]:
    """The uncommitted files of this task, without its contract and plan."""
    root = task.root
    if _git(root, "rev-parse", "-q", "--verify", "MERGE_HEAD"):
        return []  # nearly all of it is the work of others
    staged = GUARD["staged_changes"](root, GUARD["head_commit"](root))
    changed = {*_unstaged(root), *(path for _, path in staged)}
    changed = {path for path in changed if not CONTRACT["_is_contract"](path)}
    changed.discard(task.state.get("plan"))
    # Nothing new since the contract was made? Then it was made after the work.
    return sorted(changed.difference(task.state.get("before", [])) or changed)


def _documented(root: Path, changed: list[str]) -> list[str]:
    """The point about documentation that names a changed file of the program."""
    code = [path for path in changed if GUARD["is_code"](path)]
    if not code:
        return []
    places = runpy.run_path(str(DRIFT_SCRIPT))["mentions"](root, code)
    if not places:
        return []
    more = len(places) - SHOWN_PLACES
    return [
        f"The documentation names what you changed: {', '.join(places[:SHOWN_PLACES])}"
        f"{f' and {more} more' if more > 0 else ''}. Read these places now, "
        "before the review, and correct what no longer holds."
    ]


def _open_tasks(root: Path, changed: list[str]) -> list[str]:
    """The point about the project's list of open work, which nobody edited yet."""
    name = SCAN["TASKS_FILE"]
    text = SCAN["_read_linked"](root, name)
    if not changed or name in changed or SCAN["_task_list"](text)[1]:
        return []  # the last one says that the list has another form
    entries = SCAN["_entries"](SCAN["_without_code"](text))
    found = [re.match(r"- \[ \] \*\*(.+?)\*\*", entry) for _, _, entry in entries]
    texts = [SCAN["_plain"](match[1]) for match in found if match]
    titles = [f'"{LIBRARY["_short"](text, SHOWN_TITLE)}"' for text in texts]
    if not titles:
        return []
    more = len(titles) - SHOWN_TASKS
    return [
        f"{name} has as open work: {', '.join(titles[:SHOWN_TASKS])}"
        f"{f' and {more} more' if more > 0 else ''}. Did this change finish one? Remove "
        "it there. Does this change leave work open? Add it (ENGINEERING.md, Task list). "
        "Neither? Leave the file as it is."
    ]


def _came_back(similar: list[Any]) -> list[str]:
    """The point about a task of which contract.py found two or more earlier ones."""
    names = [task["name"] if isinstance(task, dict) else task for task in similar]
    names = [name.removesuffix(".json") for name in names]
    if len(names) < 2:
        return []
    more = (
        f" and {len(names) - SHOWN_EARLIER} more" if len(names) > SHOWN_EARLIER else ""
    )
    return [
        f"This task came back: {', '.join(names[:SHOWN_EARLIER])}{more}. Was that other "
        "work? Skip this point. Otherwise a lesson is not enough: make the steps that "
        "are the same each time a tested script with parameters (`script-library` "
        "skill, which also says where it goes). Does the "
        "task need several agents or judgment each time, or should it run on a "
        "schedule? Then propose a factory in the final answer, once: only after a yes "
        "you create it (`rlm.harness.create_factory`, guide `rlm.factory.help()`, rules "
        "in ENGINEERING.md); keep a no as a lesson."
    ]


def before_review(task: Task) -> list[str]:
    """Once per task, before its work is recorded: what a reviewer has seen should not
    change after that."""
    line = keep_line(", before the review")
    shown_now = task.reread and line in task.state.get("step", [])
    if task.state.get("learned") and not shown_now:
        return []
    task.state["learned"] = 1
    changed = task.attempt([], _own_changes, task)
    return [
        *_left_behind(task),
        *task.attempt([], _documented, task.root, changed),
        *task.attempt([], _open_tasks, task.root, changed),
        line,
    ]


def _form_gaps(folder: Path, names: list[str]) -> dict[str, str]:
    """What these files of the project in this folder lack to have our form."""
    found = {}
    for name in names:
        if name == SCAN["ENVIRONMENT_FILE"]:
            found[name] = SCAN["_environment_gap"](folder)
        elif name == SCAN["AGENTS_FILE"]:
            found[name] = SCAN["_agents_gap"](folder, False)
        else:
            problems, _ = SCAN["_task_list"](SCAN["_read_linked"](folder, name))
            lines = (f"{what}, line {at[0]}" for what, at in problems.items())
            found[name] = "; ".join(lines)
    return found


def _form_notes(task: Task) -> list[str]:
    """Say when the change took our form from a file of the project, or never gave it one.

    A file that had another form before stays as it was: a takeover is for that."""
    root, environment = task.root, SCAN["ENVIRONMENT_FILE"]
    names = [environment, SCAN["TASKS_FILE"]]
    if (root / environment).is_file():  # otherwise there is nothing to point to
        names.append(SCAN["AGENTS_FILE"])
    changed, kept = _own_changes(task), SCAN["kept_as_it_is"](root)
    names = [
        name
        for name in names
        if name in changed
        and (root / name).is_file()
        and not SCAN["_covers"](kept, name)
    ]
    if not names:
        return []
    with tempfile.TemporaryDirectory(prefix="prime-next-") as folder:
        old = Path(folder)
        for name in names:
            if text := _git(root, "cat-file", "blob", f"HEAD:{name}"):
                (old / name).write_text(text, encoding="utf-8", errors="replace")
        was = _form_gaps(old, [name for name in names if (old / name).is_file()])
    now = _form_gaps(root, names)
    lost = [f"{name}: {now[name]}" for name in names if now[name] and not was.get(name)]
    if not lost:
        return []
    return [
        "Not in the form that ENGINEERING.md gives (Project environment file, Task "
        f"list): {'. '.join(lost)}. Correct that now. Is it right as it is? Say so in "
        f"{environment}: `Kept as it is: <file> (<reason>)`."
    ]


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


UX_REVIEW = "`qa-ux-and-operations` for a user interface or deployment"


def _ux_review(task: Task) -> str:
    """When `qa-ux-and-operations` takes part, with the pictures that it opens."""
    if not task.name or not task.repo.is_git:
        return UX_REVIEW
    files = CONTRACT["interface_files"](task.repo, task.until != "finish")
    looks = [
        look
        for look in CONTRACT["_load_looks"](task.repo, task.name)
        if not CONTRACT["_changed_since_look"](task.repo, look, files, staged=False)
    ]
    if not files or looks and not any(look["pictures"] for look in looks):
        return UX_REVIEW  # nobody can see the change
    said = f"`qa-ux-and-operations`, because the interface changed ({_files([*files])})"
    if pictures := CONTRACT["pictures"](task.repo, task.name):
        said += (
            f": it opens these, a picture with `attach_image`, a text as it is: "
            f"{_files(pictures)}"
        )
    return said


def review(task: Task, tree: str, record: dict[str, Any], see: str) -> Step:
    subject = [
        "the user's request in its own words, with later corrections",
        f"tree {tree} ({see})" if tree else see,
        "ENVIRONMENT.md and the documentation sources with the rules you applied (only "
        "sources with the use rules bind, and not in their exceptions), for a Git "
        "source also the folder and commit that you read, not to be fetched again",
        "safe tests and one start of the program, on this computer and with test data, "
        "are authorized, unless the user said otherwise",
    ]
    if task.before and task.until == "finish":  # a commit has only what is staged
        subject.insert(
            1,
            f"unless it is your own change: that {task.before} was already changed "
            "before this task. The approval covers that too, so it is checked as well, "
            "but a problem that was there before the task is a follow-up that begins "
            'with "before the task:"',
        )
    if task.name:
        subject.insert(1, f"the contract {task.path}")
        if scripts := _changed_scripts(task):
            folders = ", ".join(str(script.folder) for script in scripts)
            subject.append(
                f"the scripts that this task saved for every later one ({folders}): do "
                "they do what SKILL.md says, also with other values, and harm nothing"
            )
    subject.append(
        "does the change build a server with users, or change its routes, logins or "
        "permissions? Then there is a test that calls every route without a login and "
        "expects a refusal, and one that shows that a second user cannot read or change "
        "the data of the first"
    )
    if tree and (copy := _copied_scan(task.root, tree)):
        subject.append(copy)
    if before := GUARD["_unsettled"](record):
        subject.append(f"findings that nobody has looked at again: {before}")
    if task.waiting:
        subject.append(
            f"{', '.join(task.waiting)} ran before the last changes: their checks are "
            "slow and run once after the approval, so older evidence there is no finding"
        )
    if weaker := task.attempt([], _weaker, task, tree, record):
        more = len(weaker) - SHOWN_WEAKER
        subject.append(
            "a judgment of each place where the change can make the checks weaker (does "
            f"the code or the contract give a good reason?): {', '.join(weaker[:SHOWN_WEAKER])}"
            f"{f' and {more} more' if more > 0 else ''}"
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
            "access, secrets, personal data or dependencies, and "
            f"{task.attempt(UX_REVIEW, _ux_review, task)}. What `contract.py run` "
            "recorded for these files counts as evidence: nobody repeats it. Only "
            "`qa-correctness-and-tests` runs tests: `scripts/check` of this setup, "
            "which repeats only what has not passed on these files yet, another check "
            "command only when the contract has no run of it on these files, and single "
            "tests for a doubt, and starts the changed program once. Wait with "
            "`await rlm.collect(handles, timeout_ms=...)`, not with a loop over the "
            "inbox.",
            "Store each verdict as soon as it arrives, before you change a file, and "
            f"exactly as given: `{GUARD_CMD} review {LABEL} --tree {tree} --reviewer "
            "<name> --verdict approved|changes-requested --summary "
            '"<what they checked and found>"` (and `--follow-up "<text>"` for what does '
            f"not block; each {ONE_LINE})",
        ],
        notes,
    )


def _copied_scan(root: Path, tree: str) -> str:
    """The hint that the change brings the scan of this setup unchanged, or ""."""
    chain, installed = SCAN["CHAIN"], SCAN["CHAIN_SCRIPT"]
    now = _git(root, "rev-parse", "-q", "--verify", f"{tree}:{chain}")
    if not now or now == _git(root, "rev-parse", "-q", "--verify", f"HEAD:{chain}"):
        return ""
    if now != _git(root, "hash-object", "--no-filters", str(installed)):
        return ""
    shown = SCAN["SECURITY_SETUP"].split()[1]
    return (
        f"{chain} is the unchanged file of this setup (`cmp {chain} {shown}`): check "
        "that, not its lines"
    )


def _weaker(task: Task, tree: str, record: dict[str, Any]) -> list[str]:
    """Deleted and skipped tests, and checks that are switched off, in this tree."""
    if not tree:
        return []
    root = task.root
    base = record.get("head") or GUARD["head_commit"](root)
    if base and _git(root, "rev-parse", f"{base}^{{tree}}") == tree:
        base = _git(
            root, "rev-parse", "-q", "--verify", f"{base}^"
        )  # it is in a commit
    base = base or _git(root, "hash-object", "-t", "tree", os.devnull)
    found: list[str] = runpy.run_path(str(DRIFT_SCRIPT))["weakened"](root, base, tree)
    return found


def skip_line(tree: str) -> str:
    return (
        "Did the user say in this conversation that this goes out without a review, or "
        "despite the findings? Only then, never by your own decision: "
        f"`{GUARD_CMD} review {LABEL} --tree {tree} --reviewer user --verdict skipped "
        '--summary "<their words in one line>"`'
    )


def fix(task: Task, record: dict[str, Any], findings: list[str]) -> Step:
    _count_anew(task)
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
    if reviews or not code and not GUARD["asks_again"](record):
        return None
    return review(task, tree, record, see)


def _after_review(
    task: Task, record: dict[str, Any], title: str, commit: str = ""
) -> Step:
    """The last step of work that nothing else checks, with what its review said."""
    if GUARD["_open_findings"](record):
        step = fix(task, record, GUARD["_findings"](record))
        if commit:
            step.do.append(_prove_again(task))
        return step
    said = {"follow_ups": record.get("follow_ups", []), "commit": commit}
    said["skipped"] = GUARD["_skipped"](record)
    return final(title, said, task) if commit else _uncommitted(task, title, said)


def _prove_again(task: Task) -> str:
    return (
        "The fix is a new change on top of the commit. Prove it again, which starts the "
        f"steps for that: `{CONTRACT_CMD} run {task.slug} --again`, or `set` with new "
        "evidence."
    )


def _committed_by_somebody(task: Task, commit: str) -> Step:
    """Work that was to stay uncommitted is in a commit, with what its review said."""
    root, short, head = task.root, commit[:12], GUARD["head_commit"](task.root)
    _follow_rewritten(root, commit)
    record = _record(root) or {}
    tree = _git(root, "rev-parse", f"{commit}^{{tree}}")
    # Somebody recorded this commit itself, to have it reviewed.
    late = commit == head == record.get("head") and record["index_tree"] == tree
    seen = record if late or task.path in GUARD["_task_of"](record) else {}
    still = GUARD["open_findings"](seen)
    # Verdicts count for this commit only when they are about what is in it.
    judged = bool(seen.get("reviews")) and seen["index_tree"] == tree
    if commit == head and not judged and (still or late):
        found = f"nobody has looked again at what the review found: {still}"
        if step := _late_review(task, [found], commit):
            return step
    title = f"this contract is in commit {short}"
    step = _after_review(task, seen if judged or not still else {}, title, commit)
    step.notes.append("Further work needs its own contract.")
    if step.id != "done":
        return step
    known = GUARD["checked_commits"](root).get(commit)
    how = f" now (`{GUARD_CMD} record {LABEL}`)" if commit == head else ""
    if known or still:
        step.do.insert(
            0,
            f"Nobody has looked again at what the review found: {known or still}. Fix "
            "that as a task of its own, or name it in the final answer.",
        )
    elif judged or GUARD["reviewed_commit"](root, seen, commit):
        _remember_checked(task, [commit])  # another task can replace the record
    elif known is None and seen:
        step.do.insert(
            0,
            f"No review covers commit {short} as it is. Have it reviewed{how}, or say so "
            "in the final answer.",
        )
    elif known is None:
        step.do.insert(
            0,
            f"This clone knows of no review of commit {short}. Was there none? Then have "
            f"it reviewed{how}, or say so in the final answer.",
        )
    return step


def _follow_rewritten(root: Path, commit: str) -> None:
    with suppress(GUARD["GuardError"], OSError):
        GUARD["follow_rewritten"](root, commit)


def _remember_checked(task: Task, commits: list[str]) -> None:
    with suppress(GUARD["GuardError"], OSError):
        GUARD["remember_checked"](task.root, commits)


def _record(root: Path) -> dict[str, Any] | None:
    try:
        return GUARD["load_record"](root, LABEL)
    except GUARD["GuardError"]:
        return None


def stop(problems: list[str], what: str = "resolve this first") -> Step:
    return Step("stop", what, problems)


def _not_finished(task: Task, operation: str, commit: str, more: list[str]) -> Step:
    """The step after a commit while the Git command that stopped for it has more to do:
    its other commits are missing, and the branch can still be where it was."""
    root = task.root
    go_on = f"Then go on with it: `git {operation} --continue`"
    if operation == "bisect":
        go_on = "Then end it: `git bisect reset`"
        if not _on_a_branch(root, commit):
            short = commit[:12]
            go_on = (
                f"Commit {short} is on no branch and would be lost, so take it along: "
                f"`git bisect reset && git cherry-pick {short}`"
            )
    elif GUARD["_git_path"](root, "rebase-apply").is_dir():
        go_on += (
            ". Does that say `No changes`, because the commit has this patch already? "
            f"Then `git {operation} --skip`"
        )
    if task.name and _is_sparse(root):
        go_on = (
            "First keep the contract in this sparse checkout: `git -C "
            f"{_word(str(root))} sparse-checkout add .prime`. {go_on}"
        )
    do = (
        f"A `git {operation}` is not finished here (`git status`). Did this task start "
        f"it? {go_on}. Otherwise ask the user. Does it stay open? Then this counts as "
        "DONE: push nothing, and name it in the final answer."
    )
    return stop([*more, do], f"git {operation} is not finished")


def _on_a_branch(root: Path, commit: str) -> bool:
    where = ("refs/heads", "refs/remotes")
    return bool(_git(root, "for-each-ref", "--count=1", "--contains", commit, *where))


def _bisecting(task: Task, user: str) -> list[str]:
    """The point about an open bisect, whose files are those of an old commit. `user`:
    what to do when it is not one of this task."""
    if GUARD["open_operation"](task.root) != "bisect":
        return []
    return [
        "A `git bisect` is open here, so HEAD is an old commit on no branch. Did this "
        "task start it? Then end it first: `git bisect reset`. Does that refuse, "
        "because of your changes? `git stash -u && git bisect reset && git stash pop`. "
        f"Did the user start it? Then leave it open, and {user}."
    ]


def _still_open(task: Task, commit: str) -> list[str]:
    """The last step's point about a Git command that is not finished. `commit`: where
    the work is, "" when it is uncommitted."""
    name_it = "name it in the final answer"
    operation = GUARD["open_operation"](task.root) if task.repo.is_git else ""
    if not operation:
        return []
    if operation == "bisect" and (not commit or _on_a_branch(task.root, commit)):
        return _bisecting(task, name_it)
    which = f"--contract {task.slug}" if task.name else "--no-contract"
    return [
        f"A `git {operation}` is not finished here (`git status`). Did this task start "
        f"it? Then the task is not done: run `{NEXT_CMD} {which} --until commit`. "
        f"Otherwise {name_it}."
    ]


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
        # The step before the review asked it already, in a project with Git.
        asked = task.state.get("script")
        do = [*([] if asked else _came_back_points(task)), keep_line()]
    do[:0] = _still_open(task, data.get("commit", ""))
    do.append(
        "Is a cell of yours still running in the background? Let it end first, because "
        "its end starts another turn and only the last message is shown. Did you set a "
        "goal? Complete it now, before the answer: `await goal.complete()`."
    )
    names = _unchecked(task) if task.name else []
    report = ""
    if task.name:
        report = (
            f", with the output of `{CONTRACT_CMD} report {task.slug} --short`, not the "
            "whole table"
        )
    do.append(
        "Then write the final answer, and keep it short: what changed, the decisions "
        f"that you made and what is open{report}. Was there one in this conversation "
        "already, for example before this commit? Then only what is new since then."
    )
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
    if said := task.attempt([], _new_decisions, task):
        name = (
            "This change wrote that the user does not want something, or keeps it. Name "
            "each"
        )
        if not task.repo.is_git:
            name = (
                "Did this task write one of these lines into "
                f"{SCAN['ENVIRONMENT_FILE']}? Name it"
            )
        do.append(
            f"{name} in the final answer, so that the user can correct it: "
            f"{'; '.join(said)}."
        )
    skipped = _without_review(task, "HEAD", "--", str(task.path)) if task.name else []
    if data.get("skipped") and not any(
        str(data.get("commit"))[:12] in line for line in skipped
    ):
        skipped.insert(0, f"this work ({'; '.join(data['skipped'])})")
    if skipped:
        do.append(_say_skipped(skipped))
    if data.get("follow_ups"):
        do.append(
            "List the follow-ups that are still open, without what is settled by now: "
            f"{'; '.join(data['follow_ups'])}."
        )
    if data.get("missing_checks"):
        do.append(
            f"Say that the project lacks: {', '.join(data['missing_checks'])}. Do not "
            "ask about it now."
        )
    return Step("done", title, do)


def _new_decisions(task: Task) -> list[str]:
    """What ENVIRONMENT.md declines or keeps since this task began. Without Git nobody
    knows its old lines, so then it is everything there, if the file changed since."""
    name = SCAN["ENVIRONMENT_FILE"]
    now: list[str] = SCAN["decisions"](SCAN["_environment_text"](task.root))
    if now and not task.repo.is_git:
        began = _created(task.report) if task.name else 0
        return now if (task.root / name).stat().st_mtime >= began else []
    before = (task.state.get("project") or {}).get("decisions")
    if before is None:
        before = SCAN["decisions"](_git(task.root, "show", f"HEAD:{name}"))
    return [line for line in now if line not in before]


OTHER_REVIEWERS = (
    "Is another reviewer that you started still at work? Wait for the answer and store "
    "that verdict first."
)


def _uncommitted(task: Task, title: str, data: dict[str, Any]) -> Step:
    step = final(title, data, task)
    if data.get("reviews") and not data.get("skipped"):
        step.do.insert(0, OTHER_REVIEWERS)
    which = f"--contract {task.slug}" if task.name else "--no-contract"
    step.do.insert(
        0,
        "Did the user ask for a commit or a push? Then it is not done: run "
        f"`{NEXT_CMD} {which} --until commit` (or push).",
    )
    return step


WAITS = "needs a commit, which nobody asked for"


def _commit_comes(task: Task) -> Step | None:
    """What was put off for want of a commit, now that there is one. Not before it: that
    would change what was reviewed."""
    ids = ",".join(
        c["id"]
        for c in task.report["criteria"]
        if c["status"] == "blocked" and c["evidence"] == WAITS
    )
    if not ids:
        return None
    return Step(
        "after",
        f"open what waited for a commit: {ids}",
        [f"The commit is there now: `{CONTRACT_CMD} set {task.slug} {ids} pending`."],
    )


def _without_commit(task: Task) -> Step | None:
    """What only a step after a commit can prove, in a task that makes none. It comes
    before the review, because the answer changes the contract."""
    waiting = [
        c
        for c in task.report["criteria"]
        if c["id"] in task.report["after_commit"] and c["status"] != "blocked"
    ]
    if not waiting:
        return None
    ids = ",".join(c["id"] for c in waiting)
    listed = "; ".join(f"{c['id']} ({c['status']}): {c['text']}" for c in waiting)
    return Step(
        "after",
        f"settle what needs a commit: {ids}",
        [
            f"This task makes no commit, but only a step after one proves: {listed}.",
            "Did the user ask for a commit or a push? Then run "
            f"`{NEXT_CMD} --contract {task.slug} --until commit` (or push).",
            f"Otherwise it has to wait: `{CONTRACT_CMD} set {task.slug} {ids} blocked "
            f'--evidence "{WAITS}"`. The final answer '
            "names it. Does it not apply any more? `n/a` and the reason.",
        ],
    )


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
        record = _record(root)
        if record is None or record["head"] != head:
            record = {}
        elif record["index_tree"] != tree:  # its verdicts are about other files
            noted = [] if GUARD["_task_of"](record) else record.get("follow_ups", [])
            record = {"follow_ups": noted}
        step = _after_review(task, record, title)
        step.notes += task.attempt([], _form_notes, task)
        return step
    if step := _without_commit(task):
        return step
    record = _record(root)
    see = "`git diff HEAD` and the new files"
    if head is None:
        see = "all of `git ls-files -co --exclude-standard :/`"
    see += f"; `{GUARD_CMD} tree` confirms the tree"
    if record and record["index_tree"] == tree:
        if step := check_lessons(task, record):
            return step
        step = _verdict(task, tree, record, code, see)
        if step:
            return step
        result = GUARD["cmd_finish"](root, LABEL, task.name, None)
        if result.data["ok"]:
            title = "the work is finished and stays uncommitted"
            step = _uncommitted(task, title, result.data)
            step.notes.append(
                f"`{GUARD_CMD} finish {LABEL}` ran for this step and passed: as long as "
                "no file changes, you need not run it again."
            )
            step.notes += task.attempt([], _form_notes, task)
            return step
        return stop(result.data["errors"])
    if step := save_script(task):
        return step
    return Step(
        "record",
        "record the finished files for the review" if code else "record the files",
        [
            *_bisecting(task, "name it in the final answer"),
            *before_review(task),
            f"`{GUARD_CMD} record {LABEL} --worktree`",
        ],
        [
            "Delete files that only a check generated first.",
            *task.attempt([], _form_notes, task),
        ],
    )


def _unstaged(root: Path) -> list[str]:
    changed = _git(root, "diff", "--name-only", "-z").split("\0")
    new = _git(root, "ls-files", "-o", "--exclude-standard", "-z", ":/").split("\0")
    return sorted({*filter(None, changed), *filter(None, new)})


def _ended(repo: Any, names: list[str]) -> list[str]:
    """Those of these contracts whose task came to its end."""
    return [name for name in names if _last_step(repo, name) == "done"]


def _other_tasks(task: Task, others: list[str]) -> list[str]:
    """The point about finished tasks whose work is not committed either."""
    if not others:
        return []
    valid = dict(CONTRACT["_scan"](task.repo)[0])
    known = [name for name in (task.name, *others) if name in valid]
    first = min(known, key=lambda n: _created(valid[n]))
    alone = "This one first"
    if first != task.name:
        slug = CONTRACT["_slug_of"](first)
        alone = f"First `{NEXT_CMD} --contract {slug} --until {task.until}`"
    return [
        f"Finished and not committed either: {_slugs(others)}. Did the user ask for a "
        "commit of this task only? Then leave them out and name them in the final "
        "answer. One commit for all? "
        "Stage their files and contracts too; `verify` then names each with "
        f"--contract. A commit for each? {alone}."
    ]


def commit_step(task: Task, others: list[str]) -> Step:
    """Uncommitted work that ends with a commit. `others`: see `_other_tasks`."""
    root, head = task.root, GUARD["head_commit"](task.root)
    staged = [path for _, path in GUARD["staged_changes"](root, head)]
    unstaged = _unstaged(root)
    merged = GUARD["merged_code"](root)
    code = any(map(GUARD["is_code"], [*staged, *merged]))
    judged = code and not GUARD["clean_merge"](root)
    if task.name is None and (code or not staged and not unstaged):
        if code:
            return needs_contract(task, [*staged, *merged])
        operation = GUARD["open_operation"](root)
        if operation not in ("", "bisect"):  # a conflict can leave nothing to commit
            first = (
                "Nothing is changed here. Is your change still to come? Make it first."
            )
            return _not_finished(task, operation, str(head), [first])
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
            gaps = _not_waiting(task, report)
            before = task.state.get("before", [])  # it can have changes of the user
            older = sorted((set(staged) & set(unstaged)).difference(before))
            if gaps and older and not _not_waiting(task, task.report):
                notes.append(
                    f"What is staged of {_files(older)} is older than the file, and only "
                    "the file has all that the contract needs: stage it again."
                )
            else:
                notes += [f"Still missing: {gap}." for gap in gaps]
            ready = ready and not gaps
    if ready and record is not None:
        if step := check_lessons(task, record):
            return step
        see = "`git diff --cached`; `git write-tree` confirms the tree"
        step = _verdict(task, tree, record, judged, see)
        newer = sorted(set(staged) & set(unstaged))
        if step is None:
            with_it = [n for n in others if CONTRACT["_rel"](n) in staged]
            return _commit(task, record, tree, unstaged, with_it)
        if step.id != "fix" or not newer:
            return step
    if task.name and (step := save_script(task)):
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
    add = "git add --sparse" if _is_sparse(root) else "git add"
    do = _bisecting(task, "ask the user before the commit")
    do += before_review(task) if task.name else []
    notes += task.attempt([], _form_notes, task)
    if old:
        do.append(f"Remove {len(old)} finished contracts: `{CONTRACT_CMD} prune`")
    do.append(
        f"Stage only what belongs to this task: `{add} -- "
        f"{' '.join(['<files of this task>', *files])}`"
    )
    do += _other_tasks(task, others)
    if ignored:
        do.append(
            f"Git ignores the contract, but it belongs to the commit: `{add} -f -- "
            f":/{task.path}`. Say so in the final answer."
        )
    if task.before:
        notes.append(
            f"{task.changed_before} leave it out, and tell the user when a file has "
            "changes of both."
        )
    if hook := _pre_commit(root):
        do.append(
            f"The commit runs {hook}. Run it now: `git hook run pre-commit`. Did it "
            "change files? Stage them and run it again, until nothing changes."
        )
    do.append(f"`{GUARD_CMD} record {LABEL}`")
    title = "stage the change and record it" + (" for the review" if judged else "")
    return Step("stage", title, do, notes)


def _not_waiting(task: Task, report: dict[str, Any]) -> list[str]:
    """The gaps of a report, without those of slow checks that wait for the review."""
    outdated = {i for group in report.get("outdated", []) for i in group["criteria"]}
    if not task.waiting or not outdated <= set(task.waiting):
        return list(report["gaps"])
    return [gap for gap in report["gaps"] if not gap.endswith("--again`")]


def _commit(
    task: Task,
    record: dict[str, Any],
    tree: str,
    unstaged: list[str],
    with_it: list[str],
) -> Step:
    """`with_it` are the staged contracts of other finished tasks."""
    root, report = task.root, task.report
    notes = [f"Not part of the commit: {_files(unstaged)}."] if unstaged else []
    options = task.contract_option
    for name in with_it:
        with suppress(CONTRACT["ContractError"]):  # `verify` warns about that one
            if CONTRACT["cmd_report"](task.repo, name, True).data["ok"]:
                options += f" --contract {CONTRACT['_slug_of'](name)}"
    blocked = [i for i in report.get("open", []) if i not in report["after_commit"]]
    only_parts = report | {"open": blocked, "only_blocked": True}
    if blocked and not GUARD["_only_parts_blocked"](only_parts):
        notes.append(
            f"Blocked: {', '.join(blocked)}. A blocked check of the project or a "
            "documented rule stops the commit. Only the user can allow an exception; "
            f'then add `--contract-exception "{task.slug}: <their reason>"`.'
        )
    labels = LABEL
    qa = GUARD["records_of"](root, tree).get("qa")
    if qa and qa["head"] == record["head"]:
        labels += " qa"
    do = []
    if record.get("reviews") and not GUARD["_skipped"](record):
        do.append(OTHER_REVIEWERS)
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
    git = "git"
    if not _git(root, "var", "GIT_AUTHOR_IDENT"):
        git += ' -c user.name="<name>" -c user.email="<address>"'
        do.append(
            "Git does not know who commits here. Ask the user for the name and address "
            "for the command below, and do not change the Git configuration unasked. "
            "Never take them from the history, unless they are certainly the user's and "
            "the only ones of theirs."
        )
    opened = GUARD["open_operation"](root)
    first = {"rebase": "REBASE_HEAD", "cherry-pick": "CHERRY_PICK_HEAD"}.get(opened, "")
    if first and _git(root, "rev-parse", "-q", "--verify", first):
        do.append(
            f"Do these files finish the commit at which `git {opened}` stopped, `git "
            f"show {first}`? Then write `-C {first}` in place of `-m` and the message "
            "below, so that it keeps its words and its author."
        )
    do.append(
        f"Check, commit and check again: `{GUARD_CMD} verify {labels} {options} && "
        f'{git} commit -m "<message>" && {GUARD_CMD} check-commit {labels}`'
    )
    return Step("commit", "commit the recorded files", do, notes)


def _is_sparse(root: Path) -> bool:
    """Whether the work tree has only some folders. The contract is mostly outside of
    them: Git does not add it without `--sparse`, and a merge takes it away."""
    return _git(root, "config", "--type=bool", "core.sparseCheckout") == "true"


def _word(name: str) -> str:
    """A name for a command. Git allows characters in it that mean something to a shell."""
    return name if name == "<remote>" else shlex.quote(name)


def _remote(root: Path, branch: str) -> str:
    for key in (f"branch.{branch}.pushRemote", "remote.pushDefault"):
        if found := _git(root, "config", "--get", key):
            return found
    remotes = _git(root, "remote").split()
    own = _git(root, "config", "--get", f"branch.{branch}.remote")
    if own in remotes:
        return own
    return remotes[0] if len(remotes) == 1 else "<remote>" if remotes else ""


def _late_review(
    task: Task, errors: list[str], commit: str, found: str = ""
) -> Step | None:
    """A commit is not the reviewed snapshot: review the commit itself.

    `found`: findings about it, or about a later commit, that came after the commit."""
    root, record = task.root, _record(task.root)
    head, tree = GUARD["head_commit"](root), _git(root, "rev-parse", "HEAD^{tree}")
    if record and (record["index_tree"], record["head"]) == (tree, head):
        see = "`git show HEAD`"
        if commit != head:
            short = commit[:12]
            see = f"`git show {short}`, and what came after it: `git log -p {short}..`"
        if found and not record.get("reviews"):
            record.setdefault("findings", found)
        code = task.name is not None or "findings" in record
        step = _verdict(task, tree, record, code, see)
        if commit != head and (step is None or step.id == "review"):
            # An approval of HEAD can be one for another task, whose reviewer did not
            # hear of this commit. It counts when it came after this step.
            now = {"tree": tree, "reviews": record.get("reviews", {})}
            asked = task.state.get("late") or {}
            if step or asked.get("tree") != tree or asked["reviews"] == now["reviews"]:
                task.state["late"] = now
                return review(task, tree, record, see)
        if step and step.id == "fix" and task.name:
            step.do.append(_prove_again(task))
        if step is None:
            later = _git(root, "rev-list", f"{commit}..HEAD").split()
            _remember_checked(task, [commit, *_with_findings(root, later)])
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


def _with_findings(root: Path, commits: list[str]) -> list[str]:
    known = GUARD["checked_commits"](root)
    return [commit for commit in commits if known.get(commit)]


def merge(task: Task, branch: str, newer: list[str], first: list[str]) -> Step:
    """Somebody else pushed meanwhile."""
    root, commits = task.root, "; ".join(newer[:SHOWN_FILES])
    tip = _git(root, "rev-parse", "--short", branch)
    do = [
        *first,
        f"{branch} has commits that are not here: {commits}. Merge them without "
        f"committing: `git merge --no-commit --no-ff {_word(branch)}`. The push that "
        "the user asked for includes this, unless the project's rules want something "
        "else.",
        "A conflict? Keep what both sides wanted. Is that not clear? `git merge "
        "--abort` and ask the user.",
    ]
    if task.name and _is_sparse(root):
        do.insert(
            len(first),
            "This is a sparse checkout, and a merge would take the contract out of it. "
            f"Keep it: `git -C {_word(str(root))} sparse-checkout add .prime`.",
        )
    if _git(root, "rev-parse", "-q", "--verify", "MERGE_HEAD"):
        do = [*first, f"The merge with {branch} is open here. Do not start it again."]
    works = f"the files merged with {branch} at {tip} work together"
    criterion = f"--criterion {_word(works)}"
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
            f"{task.until} --title {_word(f'Merge {branch}')} {criterion}`"
        )
    do.append(
        "The next steps stage and commit the merge. It needs a review only when you "
        "resolved a conflict or changed more: then the reviewer looks at that, and at "
        "what the two sides change in each other."
    )
    return Step("merge", "take in what others pushed", do)


def _push_hook(root: Path) -> tuple[str, bool]:
    """The hook that Git runs at a push of this clone, or "", and whether it runs checks
    of the code.

    One that only calls Git LFS uploads files, and one that only looks for secrets says
    nothing about the code. husky has a file for every hook in `_`, which does something
    only when the project has that hook."""
    for hook in SCAN["_hooks"](root)["enabled"]:
        path = root / hook["path"]
        if path.parent.name == "_":
            path = path.parent.parent / path.name
        if hook["name"] != "pre-push" or not path.is_file():
            continue
        text = re.sub(r"(?:python3? )?\S*supply_chain\.py", "", SCAN["commands"](path))
        lines = [line for line in text.splitlines() if "lfs" not in line.lower()]
        return hook["path"], any(map(SCAN["INVOKE_RE"].search, lines))
    return "", False


def _full_check(root: Path) -> str:
    """The project's command for local CI, else its command for all checks, or "" when
    no file says which it is."""
    if local_ci := SCAN["local_ci_command"](root):
        return str(local_ci)
    command, _ = SCAN["check_command"](root)
    if not command:
        return ""
    script = next(word for word in command.split() if "scripts/" in word)
    text = (root / script).read_text(encoding="utf-8", errors="replace")
    # A script of other people can refuse an option that it does not know.
    known = re.search(r"(?<![a-z])full(?![a-z])", text, re.I)
    return command if known else command.rpartition(" ")[0]


def _passed_before(task: Task, command: str, shell: bool = False) -> bool:
    """Whether `contract.py run` saw this check pass on the files as they are now; with
    `shell`, only a run that a shell started, which needs no executable file."""
    stored = CONTRACT["load_runs"](task.repo, task.name) if task.name else {}
    passed = [run for run in stored.values() if _shows(run, command, task.root)]
    if shell:
        passed = [
            run for run in passed if SHELL_RE.fullmatch(Path(run["argv"][0]).name)
        ]
    if not passed:
        return False
    changes = CONTRACT["read_changes"](task.repo)
    now = CONTRACT["tested_state"](task.repo, changes)
    trees = CONTRACT["Trees"](task.repo, CONTRACT["_plan_file"](task.repo, task.name))
    output = CONTRACT["_own_output"](stored, changes, now, trees)
    return any(CONTRACT["_changed_since"](trees, run, now) <= output for run in passed)


def _shows(run: dict[str, Any], command: str, root: Path) -> bool:
    """Whether a recorded run is this check and passed."""
    script, *options = command[command.index("scripts/") :].split()
    shown: bool = CONTRACT["shows"](run, script, options, root)
    return shown


def _pushes_code(root: Path) -> bool:
    """Whether the commits that a push brings have code."""
    # A merge lists what it brings into the first parent, also a branch that a remote
    # has elsewhere and the changes of a conflict resolution.
    names = _git(
        root,
        *("log", "--format=", "--name-only", "-z", "--diff-merges=first-parent"),
        *("HEAD", "--not", "--remotes"),
    )
    return any(map(GUARD["is_code"], filter(None, names.split("\0"))))


def _ran_anyway(task: Task) -> bool:
    """Whether the one file for all checks, which is not executable, passed with `sh` on
    the files as they are now."""
    files = SCAN["_chain"]()["_check_files"](task.root)
    if len(files) != 1 or os.access(task.root / files[0], os.X_OK):
        return False
    return bool(task.attempt(False, _passed_before, task, files[0], True))


def _broken_check(root: Path) -> str:
    """Why the project's file for all checks cannot run, or "" when it can, there is
    none, or the user keeps it so."""
    here = SCAN["_chain"]()["_check_files"](root)
    kept = SCAN["kept_as_it_is"](root)
    if any(SCAN["_covers"](kept, n) or SCAN["is_declined"](root, n) for n in here):
        return ""
    return str(SCAN["check_command"](root)[1]) if here else ""


def _looks_for_secrets(root: Path, path: str, check: str) -> bool:
    """Whether this hook, or the check that runs now, has a scan. In doubt it has none:
    a second scan costs little."""
    text = SCAN["commands"](root / path)
    if "/_/" in path:  # husky
        text += SCAN["commands"](root / path.replace("/_/", "/"))
    called = re.search(r"scripts/check[\w.]*(?=\s|$|['\";])(.*)", text)
    if not check and called:
        # The scan can be in the part that only runs with the option for all checks.
        options = _full_check(root).partition(" --")[2]
        if options in called[1]:
            text += SCAN["commands"](root / called[0].removesuffix(called[1]))
    return bool(SCAN["runs_secret_scan"](root, text))


def _push(task: Task, push: str, scan: str, remote: str) -> list[str]:
    """The points that end with the push. Whatever has to pass first is in one command
    with it, so that nobody has to read an exit code.

    `scan` looks for secrets. It is left out when the hook or the check that runs now has
    one: one that only hosted CI runs, or a hook that is off, is too late. Workflows on
    GitHub that the push would start are switched off before it or stopped after it,
    unless they are wanted. A push of documentation alone gets no check of the
    project."""
    ran = "The checks of this task ran on these files: do not repeat them"
    ask = "Does the project require other checks before a push? Run those."
    first, check = [], ""
    hook, checks = task.attempt(("", False), _push_hook, task.root)
    runs = [hook] if hook else []  # what sees the commit before it leaves this computer
    if not task.attempt(True, _pushes_code, task.root):
        itself = f", and {hook} runs at the push by itself" if checks else ""
        do = [
            f"This push brings documentation alone: run no check of the project{itself}."
        ]
    elif checks:
        do = [f"{ran}, and {hook} runs at the push by itself. {ask}"]
    elif hosted_run := task.attempt("", _hosted_criterion, task):
        do = [
            f"ENVIRONMENT.md says `Wanted: hosted CI`: the hosted run of this commit "
            f"replaces the local full check, so the command below runs none. After the "
            f"push, the next step leads to {hosted_run}, which that run proves. {ask}"
        ]
    elif not (check := task.attempt("", _full_check, task.root)):
        do = [f"{ran}. {ask}"]
    elif task.attempt(False, _passed_before, task, check):
        do = [f"`{check}` passed on these files already: do not repeat it."]
    else:
        first.append(check)
        runs.append(next(word for word in check.split() if "scripts/" in word))
        do = [
            "No hook checks a push in this clone, so the command below first runs the "
            "checks of the project. Do they fail? Then nothing is pushed: fix the cause, "
            "as a new change of this task. Did they fail before it already, or can they "
            "not run here? Only the user can decide to push without them."
        ]
    if not (
        SCAN["is_declined"](task.root, GUARD["PUSH_LOOK"])
        or any(
            task.attempt(False, _looks_for_secrets, task.root, path, check)
            for path in runs
        )
    ):
        first.append(f"{{ {scan} || [ $? -eq 2 ]; }}")
        do.append(
            "The push looks for secrets first, and a finding stops it: tell the user the "
            "kind, the file and the commit, never the value. Could it not look? It pushes "
            "too: say so in the final answer."
        )
        if SCAN["is_declined"](task.root, "secret scan"):
            do[-1] += (
                " The no to a secret scan in ENVIRONMENT.md is about a check of the "
                "project. Does the user not want this look either? Then add there: "
                f"`Not wanted: {GUARD['PUSH_LOOK']} (<their reason>)`"
            )
    command = " && ".join([*first, f"git push {push}"])
    hosted, said = task.attempt(([], ""), _workflows, task.root, remote)
    if hosted:
        where = f"--remote {_word(remote)}"
        kept = [path for path in hosted if path in task.hosted_ci]
        keep = "".join(f" --keep {shlex.quote(path)}" for path in kept)
        before = f"off {where}{keep}" if said else f"check {where}"
        stop = f"{HOSTED_CMD} stop HEAD {where}{keep}"
        command = f"{HOSTED_CMD} {before} && {command} && {stop}"
        point = _hosted_point(task, hosted, kept, said)
        if remote == "<remote>":  # with another one the command does nothing more
            point = f"For a <remote> on GitHub only: {point}"
        do.append(point)
    if Path.cwd().resolve() != task.root.resolve():  # or it pushes another repository
        command = f"(cd {_word(str(task.root))} && {command})"
    return [*do, f"`{command}`"]


def _hosted_point(task: Task, hosted: list[str], kept: list[str], said: str) -> str:
    """What the push does with the workflows on GitHub that it starts. `said` is the
    answer of the user in ENVIRONMENT.md, "" before the question."""
    if not said:
        return (
            f"This push would start {_files(hosted)} on GitHub, and ENVIRONMENT.md does "
            "not say whether hosted CI is wanted here, so the command below stops at "
            "once. Ask the user once, best in the opening message, so that the answer "
            "goes into the commit: switch them off on GitHub (the default; they are "
            "then off for everyone who uses the repository) or let them run? Write the "
            "answer into ENVIRONMENT.md, `Not wanted: hosted CI` or `Wanted: hosted CI`, "
            "and take the next step again. In a repository that belongs to others, or "
            "when nobody can answer, switch nothing off and write nothing: ask whether "
            "they may run, if somebody can answer; after a no, or without an answer, run "
            "the command without its first part (`hosted_ci.py check ... &&`), and its "
            "`stop` cancels their runs; after a yes, also without `stop`. Does `stop` "
            "name a run that it could not cancel? Tell the user."
        )
    stopped = [path for path in hosted if path not in kept]
    text = (
        f"ENVIRONMENT.md says `{said}`, so before the push the command below switches "
        f"off on GitHub the workflows that the push would start: "
        f"{_files(stopped) or 'none'}"
    )
    if kept:
        text += (
            f". It keeps {_files(kept)}, which this task needs (`--hosted-ci`), and "
            "switches it on if it is off; it stays on until a push without it"
        )
    text += "."
    if unknown := [path for path in task.hosted_ci if path not in hosted]:
        text += (
            f" `--hosted-ci` names {_files(unknown)}, which this push does not start: "
            "check the path."
        )
    return (
        f"{text} After the push, `stop` cancels the run of a workflow that GitHub did "
        "not know yet, and switches that off too. Does a result that the user asked "
        "for, such as a release, need one of them? Take the next step with "
        "`--hosted-ci <its path>`, which is remembered for the task. Does `off` say "
        "that it could not switch one off? Then `stop` cancels its runs: tell the "
        "user. Does it say to ask the user, or can it not tell (exit 2)? Ask before "
        "the push. Does `stop` name a run that it could not cancel? Tell the user."
    )


def _workflows(root: Path, remote: str) -> tuple[list[str], str]:
    """The workflows on GitHub that a push to this remote starts, unless the user wants
    them, and the answer that ENVIRONMENT.md keeps (`hosted_ci.py`). Nobody has chosen
    among several remotes yet? Then one on GitHub is enough."""
    hosted = runpy.run_path(str(HOSTED_SCRIPT))
    if remote != "<remote>":
        found = [hosted["target"](root, remote)]
    else:
        found = []
        for name in _git(root, "remote").splitlines():
            with suppress(hosted["Failure"]):  # one without an address
                found.append(hosted["target"](root, name))
    for site in found:
        if not isinstance(site, str):
            return hosted["workflows"](root), site[2]
    return [], ""


def _results_after_commit(task: Task) -> bool:
    """Whether the contract has changed since its commit only in what came after it."""
    return bool(
        task.attempt(False, CONTRACT["changed_after_commit"], task.repo, task.name)
    )


def _hosted_criterion(task: Task) -> str:
    """The open criterion for the hosted run of the pushed commit, which replaces the
    local full check while ENVIRONMENT.md wants hosted CI, or ""."""
    if not task.name:
        return ""
    hosted = runpy.run_path(str(HOSTED_SCRIPT))
    if hosted["answer"](task.root) != hosted["WANTED"]:
        return ""
    return next(
        (
            c["id"]
            for c in task.report["criteria"]
            if c["text"] == CONTRACT["HOSTED_CRITERION"]
            and c["id"] in task.report["after_commit"]
            and c["status"] != "blocked"
        ),
        "",
    )


def _after_commit(task: Task, commit: str) -> Step | None:
    """What only a step after the commit can prove, while it is open."""
    if not task.name:
        return None
    waiting = [
        c
        for c in task.report["criteria"]
        if c["id"] in task.report["after_commit"] and c["status"] != "blocked"
    ]
    if not waiting:
        return None
    do = [f"Open after commit {commit[:12]}:"]
    for c in waiting:
        do.append(f"{c['id']} ({c['status']}): {c['text']}")
        if c["text"] == CONTRACT["HOSTED_CRITERION"]:
            wait = CONTRACT["HOSTED_WAIT"].format(commit)
            do.append(
                f"It waits for the runs on GitHub: `{CONTRACT_CMD} run {task.slug} "
                f"{c['id']} -- {wait}`. Does one fail? Fix the cause as a new change of "
                "this task."
            )
    do += [
        "Take the step that each names, then prove it: `contract.py run "
        f"{task.slug} <id> -- <command>`, or `contract.py set {task.slug} <id> passed "
        '--evidence "<what you saw>"` when no command can show it.',
        "Does this task not take that step? Then set it to n/a with the reason, or to "
        "blocked when only the user can take it.",
    ]
    return Step("after", "prove what comes after the commit", do)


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
    operation = GUARD["open_operation"](root)
    if operation == "bisect" and (task.until == "commit" or pushed):
        if _on_a_branch(root, commit):  # nothing is missing: final() names the bisect
            operation = ""
    first = []  # what comes before everything else
    record = _record(root) or {}
    ours = task.name is None or task.path in GUARD["_task_of"](record)
    if not ours:  # it is about another task by now
        checked |= {"follow_ups": [], "skipped": []}
    _follow_rewritten(root, commit)
    known = GUARD["checked_commits"](root)
    still = GUARD["open_findings"](record)
    if commit not in known and not still:
        if GUARD["reviewed_commit"](root, record, commit):
            # The user committed exactly what was approved.
            _remember_checked(task, [commit])
            known[commit] = ""
    late: list[str] = []
    later = _git(root, "rev-list", f"{commit}..HEAD").split()
    open_in = _with_findings(root, [commit, *later])
    # A finding of this task counts also when no commit has exactly what was reviewed.
    of_task = still if ours and task.name else ""
    found = GUARD["_joined"](*(known[name] for name in open_in), of_task)
    if found:
        which = ", ".join(name[:12] for name in open_in or [commit])
        late = [
            f"Findings about commit {which}: {found}. Do they apply? Then fix that "
            "instead of following the next points. "
            f"{_prove_again(task) if task.name else ''}".rstrip()
        ]
    elif commit == head:
        late = errors if known.get(commit) is None else []
    elif GUARD["unchecked_commit"](root, commit):
        late = [
            f"commit {commit[:12]} was not checked, and a later one is on top of it"
        ]
    if pushed and found:
        first.append(
            f"The review found this in what was pushed: {found}. Fix it as a task of its "
            "own, or name it in the final answer."
        )
    elif pushed and late:
        first.append(
            "Say in the final answer that it was not checked before the commit."
        )
    elif operation:
        if late:  # a review of the last commits would begin again with the next one
            first.append(
                f"Commit {commit[:12]} is not settled: {found or '; '.join(late)}. Its "
                "review follows when all commits are there. Nobody goes on? Then say "
                "that in the final answer."
            )
    else:
        if late and (step := _late_review(task, late, commit, found)):
            asked = task.state.get("late") or {}
            task.state["late"] = {**asked, "commit": commit}
            return step
        asked = (task.state.get("late") or {}).get("commit")
        if (late or asked == commit) and not checked.get("skipped"):
            first.append(
                "Say in the final answer that it was reviewed after the commit."
            )
    unknown = errors and commit != head and known.get(head) is None
    if unknown and not operation and (pushed or not late):
        first.append(
            f"HEAD is a later commit that was not checked ({errors[0]}). Did you make "
            "it? Then have it reviewed before a push."
        )
    staged = [path for _, path in GUARD["staged_changes"](root, head)]
    # The plan and what was changed before the task were named when it was staged.
    named = {task.state.get("plan"), *task.state.get("before", [])}
    results = bool(task.name) and _results_after_commit(task)
    if results:  # they came after the commit, so it cannot have them
        named.add(task.path)
    left = sorted({*staged, *_unstaged(root)} - named)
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
    if operation:
        return _not_finished(task, operation, commit, first)
    if task.until == "commit" or pushed:
        title = f"commit {commit[:12]} is {'pushed' if pushed else 'made'}"
        step = _after_commit(task, commit) or final(title, checked, task)
        if results and step.id == "done":
            step.do.insert(
                0,
                f"The results after the commit are in {task.path}, which stays "
                "uncommitted: say so in the final answer. The commit of the next task "
                "takes it.",
            )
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
    problem = ""
    if not task.attempt(("", False), _push_hook, root)[1]:
        problem = task.attempt("", _broken_check, root)
    if problem and task.name and _pushes_code(root) and not _ran_anyway(task):
        return Step(
            "repair",
            "repair the command for all checks before the push",
            [
                *first,
                f"No check runs at this push: {problem}.",
                f"Repair that first. {_prove_again(task)}",
                "Does the user want it as it is? Then add to ENVIRONMENT.md: Kept as it "
                "is: <that file> (<reason>)",
            ],
        )
    if problem:  # the file can belong to others: it is no part of this task
        reason = problem.split(". ")[0]
        first.append(
            f"Say in the final answer that no check ran at this push ({reason}); do not "
            "change that file in this task."
        )
    do = first
    if checked.get("missing_checks"):
        do.append(
            f"The project lacks: {', '.join(checked['missing_checks'])}. Unless the "
            "user was asked in this conversation, nobody can answer or the repository "
            "belongs to others, ask before the push: add them first and push them too, "
            "push without them this time, or never ask again in this repository. A bare "
            "no means: without them this time (ENGINEERING.md, Basic checks)."
        )
    new = "" if _git(root, "config", "--get", f"branch.{branch}.merge") else "-u "
    target = _word(branch) if branch else "HEAD:<branch>"
    push = f"{new if branch else ''}{_word(remote)} {target}"
    scan = GUARD["PUSH_SCAN"].format("HEAD").replace("<remote>", _word(remote))
    step = Step("push", "push the commit", [*do, *_push(task, push, scan, remote)])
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
    if task.hosted_ci:
        last["hosted_ci"] = task.hosted_ci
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
    if times >= REPEATED and step.id not in ("done", "review", "repeat"):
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
        # The rest stays as it is: contract.py keeps things there for its report.
        new = {**state, "until": task.until, "step": said, "times": times}
        new["after"] = task.after
        if not OPTIONS["docs"]:
            new["docs"] = False
        if task.hosted_ci:
            new["hosted_ci"] = task.hosted_ci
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
            if c["id"] in task.report["open"]
            and c["status"] != "blocked"
            and not CONTRACT["is_after_commit"](c)
        ]
        finished = not still_open and not task.report["of_task"]
        committed = task.name not in changed or _results_after_commit(task)
        if task.repo.is_git and committed and finished:
            commit = _git(root, "log", "-1", "--format=%H", "--", task.path)
            if task.until == "finish":
                return _committed_by_somebody(task, commit)
            return _commit_comes(task) or committed_step(task, commit)
        before = dict(task.state)
        step = contract_step(task) or (
            check_scripts(task) if task.repo.is_git else None
        )
        if step and step.id == "repeat" and task.repo.is_git:
            step = _slow_last(task, step, changed, before)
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
        made = record and "parent" in record and record["index_tree"] == tree
        # A verdict that came after the commit ends the check of it.
        if clean and (made or GUARD["checked_commits"](root).get(head)):
            if not _newer_documents(root, _unstaged(root)):
                return committed_step(task, head)
    if task.until == "finish":
        return finish_step(task)
    return commit_step(task, [n for n in _ended(task.repo, changed) if n != task.name])


def next_step(
    where: Path,
    ref: str | None,
    until: str | None,
    no_contract: bool,
    after: bool = False,
    hosted_ci: list[str] | None = None,
) -> tuple[Task, Step]:
    repo = CONTRACT["find_repo"](where)
    task = Task(repo, until or "finish", after=after, hosted_ci=hosted_ci or [])
    if repo.is_git:
        with suppress(GUARD["GuardError"], OSError):
            GUARD["watch_commits"](repo.root)
    if no_contract:
        if not repo.is_git:
            return task, final("without Git there is nothing to check here", {}, task)
        step = work_step(task, [])
        remember_last(task, step)
        return task, step
    changed = _contract_changes(repo)
    names = CONTRACT["worktree_names"](repo)
    if ref is None:
        ended = _ended(repo, changed)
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
    task.hosted_ci = hosted_ci or task.state.get("hosted_ci") or []
    if task.state.get("docs") is False:  # the user forbade it when the task began
        OPTIONS["docs"] = False
    task.report = CONTRACT["cmd_report"](repo, task.name, False).data
    step = work_step(task, changed)
    if ref is None:
        if step.id == "done":  # perhaps of an earlier task
            return Task(repo, until or "finish"), choose([task.name], "Finished")
        step.notes.append(
            f"This is contract {task.slug}: {task.report['title']}. Another task? Use "
            "--contract with its slug or, for a new task, with a new one. Going on after "
            "a stop? Create the goal again first, if none is active (AGENTS.md, Stop when "
            "told)."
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
    hosted = "".join(f" --hosted-ci {shlex.quote(path)}" for path in task.hosted_ci)
    if task.merge_slug:
        return f"{NEXT_CMD} --contract {task.merge_slug} --until {task.until}{hosted}"
    if step.id == "choose":  # the default would replace the one it remembers
        return f"{NEXT_CMD} --contract <slug>{_ending(task.until)}"
    if step.id == "start":
        return f"{NEXT_CMD} --contract <slug> --until {task.until}"
    return f"{NEXT_CMD} --no-contract --until {task.until}{hosted}"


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


def _cached(call: Any) -> Any:
    """Run a read-only calculation with the Git state read once."""
    with CONTRACT["_stable_reads"](), GUARD["_stable_reads"]():
        return call()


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
    parser.add_argument(
        "--hosted-ci",
        action="append",
        metavar="WORKFLOW",
        help="A workflow on GitHub that the push lets run, because a requested result "
        "needs it, such as a release (.github/workflows/<file>; repeatable), also where "
        "hosted CI is not wanted. It is remembered for the contract",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON")
    args = parser.parse_args(argv)
    OPTIONS["docs"] = not args.no_docs_sources
    where = Path(args.repo or Path.cwd())
    try:
        if args.arrive:
            task = Task(CONTRACT["find_repo"](where), "finish")
            step = _cached(lambda: arrive(task.root, args.arrive == "asked"))
        else:
            if args.last:
                last = last_task(where)
                args.contract, args.until = last["contract"], last["until"]
                args.no_contract, args.after = args.contract is None, True
                args.hosted_ci = args.hosted_ci or last.get("hosted_ci")
                OPTIONS["docs"] = last.get("docs") is not False
            task, step = _cached(
                lambda: next_step(
                    where,
                    args.contract,
                    args.until,
                    args.no_contract,
                    args.after,
                    args.hosted_ci,
                )
            )
            if task.broken:
                step.notes.append(
                    f"A script of this setup did not work ({'; '.join(task.broken)}). Go "
                    "on without it, and name it in the final answer."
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
