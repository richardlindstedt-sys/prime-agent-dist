# Installed settings

Setup adds these values to `~/.prime/agent/settings.json` for Prime Agent
0.10.10. It leaves other settings alone, and also a value that you changed, except for
the two under Privacy. The first update from version 0.7.0 or older writes them once
more. A project's own settings can override the
retry and wait values, automatic refinement, the delegation effort and the built-in
skills, but not depth, inbox, factories or MCP servers, and they cannot switch data
upload on. No login, provider or model choice is included.

They favor finishing a task over saving tokens: long tasks, deep delegation and
patient retries can use a lot of tokens, time and parallel sessions. Lower the
values if your account has tight limits; an update keeps yours.

## Keep a task going

| Setting | Value | Effect |
| --- | --- | --- |
| `retry.maxRetries` | `10` | Up to ten retries for each request after temporary provider errors. The first wait is 2 seconds, doubled each time; ten retries last about 34 minutes. |
| `retry.provider.maxRetryDelayMs` | `600000` | Accept waits of up to 10 minutes that a provider asks for. |
| `bashAwaitTimeoutMs` | `120000` | Wait up to 2 minutes for a command, so that most checks return their result directly. After Prime Agent's own limit of 30 seconds, or less when much runs in parallel, the agent has to end its turn and is woken later. |
| `pythonCellTimeoutMs` | `150000` | The same for the Python cell that runs the command; it must be longer than the wait above. |

When a usage limit is reached, Prime Agent waits by itself until it resets and
continues. Not with `-p`: there a wait of more than 10 minutes ends the run.

In normal sessions, the rules make the agent set a goal, and Prime Agent then
continues the session until the goal is complete. Tell the agent to stop for now, and
it ends the goal too; "continue" sets it again. Leaving Prime Agent or pressing Esc
does not end a goal: type `/goal pause` for that, and `/goal resume` later, or
`/goal clear`.

`prime-agent --autonomous` has its own limits of 3 follow-ups, 12 turns, 80,000
tokens and 30 minutes. They do not interrupt work, but after them a failed gate ends
the run. Prime Agent 0.10.10 accepts `autonomous` settings but does not use them. Give
the limits on the command line instead, for example
`--autonomous-max-turns 100000 --autonomous-max-tokens 1000000000
--autonomous-timeout-ms 28800000`.

## Delegation and learning

| Setting | Value | Effect |
| --- | --- | --- |
| `rlmMaxDepth` | `4` | Subagents can start their own subagents, four levels deep. |
| `defaultSubagentEffort` | `medium` | How readily the agent gives parts of the work to subagents. |
| `factory.enabled` | `true` | Allow factories. Prime Agent brings three (`builder`, `pr-manager`, `review-sweep`); setup adds and starts none. |

This setup also relies on defaults of Prime Agent, so do not switch these off:
`harnessRefinements` (the agent can save lessons for later sessions), `agentInbox.enabled`
(agents can message each other), `enableBuiltinSkills` and `enableSkillCommands`.

## Code navigation

| Setting | Value | Effect |
| --- | --- | --- |
| `mcpServers.serena` | starts `start_serena.py` | Prime Agent starts Serena in the background with every main session, and for a subagent at its first use. Setup adds this entry only when there is none of that name, so your own or changed entry stays. Language servers that run code of the project while they load it (Rust, Java, C#, Ruby, Vue, Svelte, Astro), and its own `.serena/project.yml`, are used after `start_serena.py --trust yes` in its folder: the agent does that when it built the project or installed its dependencies there itself, or when you say that you trust it. The answer is kept outside of the project. A `.venv` for Python is used when it was made in that place after the clone or `git init`. Programs named in `.serena/project.yml` are never started, unless you name the folder under `trusted_project_path_patterns` in `~/.local/share/prime-agent-serena/home/serena_config.yml`. PowerShell in a project with a `PSScriptAnalyzerSettings.psd1` in its top folder waits for `--trust yes` alone. Python, shell scripts, TypeScript, Vue, Svelte, Astro, PHP and PowerShell are served once setup installed their pinned language servers. Serena gets `POWERSHELL_TELEMETRY_OPTOUT=1`, `POWERSHELL_UPDATECHECK=Off` and `UVX`, a script that runs the pinned Pyright with the pinned Node.js of setup in place of the one that Serena would download, and at each start a new private temporary folder (`TMPDIR`, below `/tmp` when the usual one has a long name); the next start removes it once that Serena ended. |

## Web search

| Setting | Value | Effect |
| --- | --- | --- |
| `mcpServers.duckduckgo` | starts `duckduckgo-mcp-server --parse-mode markdown` from `~/.local/share/prime-agent-web` | Searches DuckDuckGo. 30 seconds to start, 60 per call. |
| `mcpServers.scrapling` | starts `scrapling-mcp` from the same folder | Reads pages over HTTP or in its browser. 30 seconds to start, 120 per call, because getting past a bot check can take a minute. Its browser and saved logins stay in that folder (`PLAYWRIGHT_BROWSERS_PATH`, `SCRAPLING_STATE_DIR`), not in the project. Both entries use the CA certificates of the system (`SSL_CERT_FILE`). |

Prime Agent starts both in the background with every main session, and for a subagent
at its first use. Setup adds an entry only when there is none of that name, so
`"enabled": false` or your own entry stays. When the servers are not installed, a
session starts as usual and a call fails with "MCP stdio server failed during
startup ... not found".

## Privacy

| Setting | Value | Effect |
| --- | --- | --- |
| `telemetry.enabled` | `false` | No usage telemetry. |
| `agentTraces.enabled` | `false` | No upload of agent traces. |

Serena's usage reports and its dashboard are switched off as well, and so are the
telemetry and update check of the PowerShell that Serena starts.
These settings do not prove that no other data is collected.

## Sources

The following official source links are pinned to upstream revision
`f607828c5d60fb5d49470f638a214855f30857ff` (the v0.10.10 tag). The settings
and trigger sources were reviewed for this project; the separately installed
binary reports 0.10.10 but its provenance was not independently established:

- [Settings types, lines 133–188](https://github.com/PrimeIntellect-ai/prime-agent/blob/f607828c5d60fb5d49470f638a214855f30857ff/crates/pa-core/src/settings/types.rs#L133-L188)
- [Default subagent effort setting](https://github.com/PrimeIntellect-ai/prime-agent/blob/f607828c5d60fb5d49470f638a214855f30857ff/crates/pa-core/src/settings/types.rs#L377) and [effort values](https://github.com/PrimeIntellect-ai/prime-agent/blob/f607828c5d60fb5d49470f638a214855f30857ff/crates/pa-types/src/ai/subagent_effort.rs#L9-L25)
- [Default values of the retries](https://github.com/PrimeIntellect-ai/prime-agent/blob/f607828c5d60fb5d49470f638a214855f30857ff/crates/pa-core/src/session_engine/provider_retry.rs#L26-L32)
- [Autonomous limits](https://github.com/PrimeIntellect-ai/prime-agent/blob/f607828c5d60fb5d49470f638a214855f30857ff/crates/pa-core/src/autonomous/mod.rs#L20-L25) and [continuation handling](https://github.com/PrimeIntellect-ai/prime-agent/blob/f607828c5d60fb5d49470f638a214855f30857ff/crates/pa-core/src/autonomous/mod.rs#L166-L183)

Tests in the full gate confirm that Prime Agent reads this file and uses the
retry limit. The other values follow the sources above; for the `autonomous` ones
the source and a trial with 0.10.10 show that nothing uses them yet.
