# Installed settings

Setup writes these values to `~/.prime/agent/settings.json` for Prime Agent
0.10.10 and leaves other settings alone. A project's own settings can override the
retry and wait values, automatic refinement, the delegation effort and the built-in
skills, but not depth, inbox, factories or MCP servers, and they cannot switch data
upload on. No login, provider or model choice is included.

They favor finishing a task over saving tokens: long tasks, deep delegation and
patient retries can use a lot of tokens, time and parallel sessions. Lower the
values if your account has tight limits; the next setup run writes them back.

## Keep a task going

| Setting | Value | Effect |
| --- | --- | --- |
| `retry.enabled` | `true` | Retry temporary provider errors. |
| `retry.maxRetries` | `10` | Up to ten retries for each request. |
| `retry.baseDelayMs` | `2000` | First wait of 2 seconds, doubled each time; ten retries last about 34 minutes. |
| `retry.provider.maxRetryDelayMs` | `600000` | Accept waits of up to 10 minutes that a provider asks for. |
| `retry.provider.waitForUsage.pauseUntilReset` | `true` | When a usage limit is reached, wait until it resets and continue. Not with `-p`: there a wait of more than 10 minutes ends the run. |
| `bashAwaitTimeoutMs` | `120000` | Wait up to 2 minutes for a command, so that most checks return their result directly. After Prime Agent's own limit of 30 seconds, or less when much runs in parallel, the agent has to end its turn and is woken later. |
| `pythonCellTimeoutMs` | `150000` | The same for the Python cell that runs the command; it must be longer than the wait above. |
| `autonomous.maxContinuations` | `25` | Limits for autonomous runs only; they do not turn it on. **No effect in Prime Agent 0.10.10, see below.** |
| `autonomous.maxTurns` | `"unlimited"` | A turn is one agent message, so a limit would cut long tasks short. |
| `autonomous.maxTokens` | `"unlimited"` | As above. |
| `autonomous.timeoutMs` | `28800000` | Stop an autonomous run after 8 hours. |

In normal sessions, the rules make the agent set a goal, and Prime Agent then
continues the session until the goal is complete.

Prime Agent 0.10.10 accepts the `autonomous` settings but does not use them:
`prime-agent --autonomous` keeps its own limits of 3 follow-ups, 12 turns, 80,000
tokens and 30 minutes. They do not interrupt work, but after them a failed gate ends
the run. Give the limits on the command line instead, for example
`--autonomous-max-turns 100000 --autonomous-max-tokens 1000000000
--autonomous-timeout-ms 28800000`. Setup still writes the settings for a later version
that uses them.

## Delegation and learning

| Setting | Value | Effect |
| --- | --- | --- |
| `rlmMaxDepth` | `4` | Subagents can start their own subagents, four levels deep. |
| `defaultSubagentEffort` | `medium` | How hard subagents think, unless the agent chooses otherwise for one. |
| `agentInbox.enabled`, `agentInbox.mode` | `true`, `auto` | Agents can message each other. |
| `enableBuiltinSkills`, `enableSkillCommands` | `true` | Keep Prime Agent's own skills and skill commands. |
| `factory.enabled` | `true` | Allow factories; none is installed or started. |
| `harnessRefinements` | `true` | Let the agent save lessons for later sessions. The rules and `next_step.py` ask it to; nothing forces it. |
| `autoRefine.enabled`, `autoRefine.compact` | `true` | Prime Agent also takes notes by itself when it compacts the context. In 0.10.10 they last only for that session. |
| `autoRefine.turnInterval` | `25` | Not a trigger every 25 turns in 0.10.10. |
| `autoRefine.cooldownMs` | `1200000` | At most once in 20 minutes. |

## Code navigation

| Setting | Value | Effect |
| --- | --- | --- |
| `mcpServers.serena` | starts `start_serena.py` | Prime Agent starts Serena in the background with every main session, and for a subagent at its first use. Setup adds this entry only when there is none of that name, so your own or changed entry stays. Settings in a repository's `.serena/project.yml` that name programs to start are ignored. To allow them for your own projects, name their folder under `trusted_project_path_patterns` in `~/.local/share/prime-agent-serena/home/serena_config.yml`. |

## Privacy

| Setting | Value | Effect |
| --- | --- | --- |
| `telemetry.enabled` | `false` | No usage telemetry. |
| `agentTraces.enabled` | `false` | No upload of agent traces. |

Serena's usage reports and its dashboard are switched off as well.
These settings do not prove that no other data is collected.

## Sources

The following official source links are pinned to upstream revision
`f607828c5d60fb5d49470f638a214855f30857ff` (the v0.10.10 tag). The settings
and trigger sources were reviewed for this project; the separately installed
binary reports 0.10.10 but its provenance was not independently established:

- [Settings types, lines 133–188](https://github.com/PrimeIntellect-ai/prime-agent/blob/f607828c5d60fb5d49470f638a214855f30857ff/crates/pa-core/src/settings/types.rs#L133-L188)
- [Default subagent effort setting](https://github.com/PrimeIntellect-ai/prime-agent/blob/f607828c5d60fb5d49470f638a214855f30857ff/crates/pa-core/src/settings/types.rs#L377) and [effort values](https://github.com/PrimeIntellect-ai/prime-agent/blob/f607828c5d60fb5d49470f638a214855f30857ff/crates/pa-types/src/ai/subagent_effort.rs#L9-L25)
- [Auto-refine trigger](https://github.com/PrimeIntellect-ai/prime-agent/blob/f607828c5d60fb5d49470f638a214855f30857ff/crates/pa-core/src/session_engine/auto_refine_trigger.rs)
- [Autonomous limits](https://github.com/PrimeIntellect-ai/prime-agent/blob/f607828c5d60fb5d49470f638a214855f30857ff/crates/pa-core/src/autonomous/mod.rs#L20-L25) and [continuation handling](https://github.com/PrimeIntellect-ai/prime-agent/blob/f607828c5d60fb5d49470f638a214855f30857ff/crates/pa-core/src/autonomous/mod.rs#L166-L183)

Tests in the full gate confirm that Prime Agent reads this file and uses the
retry limit. The other values follow the sources above; for the `autonomous` ones
the source and a trial with 0.10.10 show that nothing uses them yet.
