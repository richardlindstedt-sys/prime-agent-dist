---
name: answer-first
description: Works by itself in every session and needs no call. It stops the agent's next step, at most twice for each message, when the user wrote something and got no visible answer yet, and says when the same steps came back for the third time.
disable-model-invocation: true
---

# Answer first

Prime Agent loads `src/answer_first/gate.py` into the Python of each session. When you
write to the agent after your first request, while it works or later, and it goes on
without an answer, its next step ends with `AnswerFirst` and does not run. The agent then
writes its answer and sends the step again. After two replies without an answer the
steps run again, so that the work never hangs on this.

`repeats.py` counts what the steps of the session do. When the same commands, or the same
small program, came back for the third time, the output of that step says so: the agent
then saves them as a script or says why not. This never stops a step, and about the same
commands it comes again only when they were done three times as often. It names programs
with their subcommands and functions, never a line, a value or another argument.

It reads only the record of its own session on this computer. It saves and sends nothing.
It finds the record only in the usual folder, or the one that `PRIME_AGENT_SESSION_DIR`
names, and not with `--session-dir`.
