---
description: List the scripts that the agent saved for later tasks; show, check, remove or restore one
argument-hint: "[show|check|remove|restore <name>]"
---
I typed `/scripts $ARGUMENTS`. This is about my script library: the tested scripts that earlier tasks saved as skills, so that every later task can reuse them.

Run `python3 ~/.prime/agent/skills/script-library/library.py $ARGUMENTS` in the project folder. If my words are not one of its commands (nothing or `list`, `show <name>`, `check <name>`, `remove <name>`, `restore <name>`), read the `script-library` skill and do what I mean. `remove` needs no further question, because `restore` undoes it.

Answer with what the command says, a list as a table with name, what it does and state. Beyond that, do only what the command tells you.
