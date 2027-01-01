---
name: answer-first
description: Works by itself in every session and needs no call. It stops the agent's next step, at most twice for each message, when the user wrote something and got no visible answer yet.
disable-model-invocation: true
---

# Answer first

Prime Agent loads `src/answer_first/gate.py` into the Python of each session. When you
write to the agent after your first request, while it works or later, and it goes on
without an answer, its next step ends with `AnswerFirst` and does not run. The agent then
writes its answer and sends the step again. After two replies without an answer the
steps run again, so that the work never hangs on this.

It reads only the record of its own session on this computer. It saves and sends nothing.
It finds the record only in the usual folder, or the one that `PRIME_AGENT_SESSION_DIR`
names, and not with `--session-dir`.
