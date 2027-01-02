# Portable Prime Agent setup

This setup turns a plain [Prime Agent](https://github.com/PrimeIntellect-ai/prime-agent)
0.10.10 into a coding harness that plans, builds, tests and reviews a task by itself.
It installs rules, skills, scripts, roles for subagents and settings below
`~/.prime/agent`. It is not made by or connected with the makers of Prime Agent.

## What you get

- **Research first:** before the agent advises, asks or chooses, it looks up what is best
  today, in your project sources and on the web. Its questions come with recommended
  answers and links. It skips this for what you or your project decided already, for
  small changes, and when you forbid outside services.
- The agent asks its questions once at the start and works until the task is done. It
  writes down the parts of your request, proves each one with a check and has the
  result reviewed before it calls it finished.
- **Answers while it works:** write to the agent at any time. It answers before its next
  step: a step without an answer is stopped, at most twice for each message, so that
  the work never hangs. Ask what it thinks, and it is told to give its view and to
  leave that point alone until you decide.
- **Stops when you say so:** write "stop for now". The agent stops what it has running,
  says what is open and ends its goal, so that Prime Agent does not wake it again.
  "continue" goes on with the work, also in a new session.
- **UI testing:** it runs web pages in a real browser and terminal programs in a real
  terminal, uses them and looks at pictures of them, without a window or your help.
- **Web search:** the agent searches the web and reads pages, also pages that need
  JavaScript or check for bots, with two servers on your computer: no hosted service
  and no key.
- **Project sources:** name a website, Git repository or folder, and the agent finds out
  what it is good for: rules to follow, documentation to look up, examples, a design or
  components. It compares it with your project first and asks only about what is unclear.
  `/sources` shows them.
- **Scripts from its own work:** when the same steps come back, the agent is told so and
  makes a tested script of them: in the project when only that project needs it, else in
  your library for all your projects. `/scripts` shows the library.
- **Projects that travel:** a project's `ENVIRONMENT.md` names the tools, MCP servers
  and lessons that belong to it. In a new clone, the agent compares that with the
  computer and asks once what it may set up.
- **New projects:** each one gets its checks before its features: format, linter, types,
  tests, a browser test for web pages, secrets and vulnerable packages, in one command
  and before each push. A script plants typical mistakes in a copy of the project and
  the work goes on only when the checks stop them. Package versions younger than three
  days have to wait.
- **Existing projects:** `/takeover`, or asking for it in your own words, converts a
  project in full: agent rules, `ENVIRONMENT.md`, `TASKS.md`, checks, hook and CI get
  the form of this setup, after you saw what happens to each file.

## Install or update

You need Linux x86_64 or aarch64 with glibc 2.35 or later, Bash, CPython 3.11 or
later, and a normal user account. Use a normal terminal, not a Prime Agent
session. On Windows, use WSL 2 and work on its Linux filesystem; WSL 1 is not supported. A
clean install was tested on WSL 2 with Ubuntu 26.04 on 2026-12-29; aarch64 and
systems with SELinux such as Fedora have not been tested.

```sh
tar -xzf prime-agent-setup.tar.gz
cd prime-agent-setup
./setup.sh
```

### Without network

On a computer with network, build an offline bundle for the architecture of the
computer without network (x86_64 or aarch64):

```sh
tar -xzf prime-agent-setup.tar.gz
cd prime-agent-setup
python3 -I -B scripts/build_offline.py --output ~/prime-agent-offline --machine x86_64
```

`--machine` selects `x86_64` or `aarch64`; it defaults to this computer's
architecture. It writes `~/prime-agent-offline/prime-agent-setup-offline-<arch>.tar.gz`.
Copy that file to the computer without network, unpack it and run `./setup.sh` there.
Setup finds the `offline/` folder beside it and needs `manifest.json` inside it;
`./setup.sh --offline <dir>` selects another bundle directory and setup prints the
selected path. The bundle holds the pinned downloads of setup: Prime Agent, uv, Serena
with Python 3.13, Node.js, PowerShellEditorServices, PSScriptAnalyzer and its language
servers, the Prime Agent kernel (Python 3.11, the wheels of its runtime and default
packages, and the runtime source from the installed Prime Agent), the web search
packages and Chromium, and agent-browser. Setup builds the kernel venv from it, so the
first session needs no network for the kernel. The npm language servers still need
`node` and `npm`, and PowerShell needs `pwsh`, on PATH. System packages (`gh`,
`pdftotext`, `tmux`, Docker, a browser package) and the QA tools that
`scripts/bootstrap` installs in a project are not bundled: setup names missing system
packages and continues. Without a system browser, page tests use the bundled Chromium.
Every file of the bundle is checked against the manifest's size and SHA-256 before use.
A missing manifest stops setup before any step. An invalid manifest fails the step that
reads it: bootstrap on a fresh install stops setup, while on an existing Prime Agent and
uv install each optional step prints its error and setup continues. A missing or changed
Prime Agent or uv file stops the mandatory bootstrap step; an optional component whose
file is missing or changed fails that step, and setup prints its output and continues
without it. The offline bundle has no separate SBOM: the release SBOM describes the
installer archive and its pinned packages, while the kernel wheels are resolved from
PyPI when the bundle is built. The bundle manifest records the exact URL, size and
SHA-256 of every bundled file, including those wheels.

Setup shows one line per step and prints the output of a step that fails.
`NO_COLOR` turns colors off. It continues without asking, except for:

- your `sudo` password, when it installs a system package or sets up Docker access;
- whether to stop Prime Agent, if it is running;
- whether the agent may use Docker, if Docker was already installed and your
  account has no access to it;
- whether to install a browser for testing web pages, if there is none.

1. **System packages.** Installs GitHub CLI, `pdftotext` (for documentation in PDF
   files), `tmux` (for testing terminal programs) and Docker if they are missing, with
   `apt-get` or `pacman`, also uv where the system has a package of it, as Arch and
   Ubuntu 26.10 have. Then it adds you to the `docker` group and starts Docker.
   If Docker was already installed, it does the latter two only when you agree.
   A browser is installed only when you agree: `chromium` on Arch, and on Ubuntu and
   Debian Google Chrome from Google's package (about 460 MB), which adds Google's
   package source so that updates come with the others.
   **Members of the `docker` group can control the computer as root, and so can
   every program they run, including the agent.** Without `sudo`, or with another
   package manager, setup prints a warning and continues.
2. **Prime Agent 0.10.10 and uv 0.14.0.** Downloads the pinned official archives
   if they are missing. It keeps a supported existing installation and never
   replaces an unknown one. So a uv that an older version of this setup put into
   `~/.local/bin` stays. To use the package of the system instead:
   `sudo pacman -S uv && rm ~/.local/bin/uv`, or with `sudo apt install uv`.
3. **Running sessions.** After you confirm, stops every Prime Agent session of
   your user with `prime-agent shutdown --force`. Active work is interrupted and
   not resumed; transcripts stay.
4. **The harness.** Writes the packaged files, [settings](docs/SETTINGS.md) and <!-- link-check: ignore -->
   harness entries below `~/.prime/agent`, and removes what older versions of
   this setup left there. A leftover that you changed is kept and named. With an
   offline bundle it also builds the Prime Agent kernel venv under
   `~/.prime/agent/kernel-venv` from the bundled Python 3.11 and wheels, and
   records the installed Python skills, so the first session needs no
   network for the kernel.
5. **Serena 2.1.0**, for code navigation. Downloads it and its packages from PyPI
   (about 90 MB, each checked against a hash in this archive) into
   `~/.local/share/prime-agent-serena` (uv's cache stays in a temporary folder), and Python 3.13 with uv if you have neither
   3.12 nor 3.13. With `pwsh` it also installs PowerShellEditorServices 4.4.0 (pinned
   by URL and SHA-256, so its first PowerShell use needs no download) and
   PSScriptAnalyzer 1.25.0 (a 15 MB download checked against its size and SHA-256,
   about 290 MB unpacked, also if you never open PowerShell files) into the same
   folder. Serena is separate software under GPL-3.0-or-later. A failure is
   only a warning, because everything else works without it. Pyright, the language server for
   Python, comes with a Node.js 26.15.1 of its own (a 35 MB download checked against
   its size and SHA-256, about 230 MB unpacked), whatever `node` you have; it is
   never on your `PATH`. With `node` and `npm`, setup also installs the language
   servers for shell scripts, TypeScript, Vue, Svelte, Astro and PHP (about 390 MB).
   Setup runs `npm ci` with the npm of that Node.js, so your own npm never runs; your
   `node` runs them, and Serena checks for `node` and `npm` on your `PATH`. `npm ci`
   checks each package against a SHA-512 in this archive. A language server that fails
   is a warning of its own, and its language stays off until setup runs again; so does a
   language whose program you install later. Other language servers Serena downloads
   itself at their first use, into the same folder. A Serena that you installed yourself
   and `~/.serena` stay untouched.
6. **Web search**: duckduckgo-mcp-server 0.8.0 and Scrapling 0.5.4 with their
   packages from PyPI (60 packages, about 110 MB download, 320 MB installed, each
   checked against a hash in this archive), and Chrome for Testing 161.0.8219.4 from
   Playwright's download server (218 MB, checked against its size and SHA-256 before
   it is unpacked), into `~/.local/share/prime-agent-web`. Setup then starts both
   servers once as Prime Agent does, and checks that the browser starts. It never
   uses `sudo` for this: when the browser lacks system libraries, a warning names
   them, and searching works without the browser. Any other failure is only a warning
   too. A second run with unchanged pins does nothing.
7. **agent-browser 0.45.1**, when there is a browser. Downloads this one program
   (about 26 MB, checked against a hash) into `~/.local/share/agent-browser`, with a
   link in `~/.local/bin`, because no system has a package of it. A failure is only a
   warning; the agent can install it later.
8. **Old histories.** Deletes saved sessions whose project folder was deleted, as
   described below.

At the end, setup tells you if you have to log out and in again, for example to
use Docker, or to add `~/.local/bin` to PATH. It does not edit shell startup
files. Online, the first session after setup may download Python packages for the
kernel; with an offline bundle, setup prepares the kernel venv from the bundle and
records its Python skills.

To update, unpack the new version and run its `./setup.sh`. A project keeps its copy of
the security check until a task there changes packages; then the agent replaces it.

## Your first task

```sh
cd ~/Code/my-project
prime-agent
```

Log in when Prime Agent asks, then say what you want, for example: "Add a dark mode to
the settings page. Commit it when it is done." The agent looks at the project, asks all
its questions at once and works until the task is done. It tests the result and lets a
second agent review it. Without the word "commit" or "push", the work stays uncommitted
for you to look at. Is something urgent or tiny? Say "without a review".

## What to know first

- **There is no backup and no undo.** Setup replaces packaged files
  and harness entries with the same kind and ID. Other files, settings
  and entries, and your login, stay. The first update from version 0.7.0 or older sets
  the values in [settings](docs/SETTINGS.md) once more. Copy `~/.prime/agent` first if you changed <!-- link-check: ignore -->
  packaged files that you want to keep. An `AGENTS.md` that you
  wrote yourself is moved to `~/.prime/agent/APPEND_SYSTEM.md`, which Prime Agent
  reads as well. Put your own rules there; no update touches them. Text that you add
  to the installed `AGENTS.md` is overwritten.
- **An interrupted run can leave part of the changes.** Fix the cause and run
  setup again. When a lock or a temporary file blocks it, setup names the full path:
  look at it before you delete it; a temporary file can contain private values.
- **Stop other programs that write to `~/.prime`**, such as custom daemons,
  schedulers and persistent shells. Setup finds and stops only Prime Agent's own
  sessions, and can miss some that use another `TMPDIR`.
- **Setup is not a sandbox.** It trusts this archive, PATH, Python and an existing
  Prime Agent. It refuses unsafe permissions, some symbolic links, and a home
  directory that is inside a Git worktree or has a colon or newline in its path.
- **Only the standard locations are supported.** Setup stops if
  `RLM_GLOBAL_HARNESS_STATE_DIR`, `PI_PACKAGE_DIR`, `RLM_HARNESS_STATE_DIR` or
  `RLM_SESSION_DIR` is set, or if `PRIME_AGENT_CODING_AGENT_DIR` or
  `PRIME_AGENT_DAEMON_SOCKET` points somewhere else.
- **Known upstream issue.** Prime Agent 0.10.10 permits `opentelemetry-api`
  1.45.1, which is affected by
  [GHSA-mf5v-w3w3-f6cg](https://github.com/advisories/GHSA-mf5v-w3w3-f6cg); 1.45.2
  fixes it. Setup does not control or check which version is installed.

- **Known issue in Serena's packages.** `pillow` 13.0.0 is affected by
  [GHSA-rr9w-vmjp-9cg9](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9)
  (moderate), which has no fix yet. Only Serena's dashboard uses it, and that is
  switched off.
- **To remove Serena,** delete `~/.local/share/prime-agent-serena` and the entry
  `mcpServers.serena` in `~/.prime/agent/settings.json`. The next setup run
  installs both again. In an offline install the web search environment uses the
  bundled Python stored under `~/.local/share/prime-agent-serena`, so delete that
  directory only if you also stop using web search until the next setup run.
- **Web search sends data out.** The agent searches by itself when a task leaves open how
  to do it. Its rules allow public names and general words only, not your code, names,
  data or what is special about your idea; no program enforces that. Say so in your
  request when a task must not use outside services. Search words go to DuckDuckGo, or to
  Bing when DuckDuckGo blocks or finds nothing, and opened pages are fetched from their
  sites, from your IP address. While it runs, the browser also contacts Google by
  itself, as Chrome does. Sites' terms may forbid automated access; you are responsible
  for how the agent uses it. The browser runs without Chromium's sandbox.
- **Internal servers and proxies.** The web servers read internal servers by DNS name,
  trust the CA certificates of the system, and use a proxy only when you add it to
  their entries in `~/.prime/agent/settings.json`: in `scrapling`, add
  `HTTPS_PROXY=http://proxy.corp.example:8080 HTTP_PROXY=http://proxy.corp.example:8080 NO_PROXY=.corp.example,localhost`
  after `SCRAPLING_STATE_DIR=...` in its `export`; in `duckduckgo`, put
  `export HTTPS_PROXY=http://proxy.corp.example:8080;` before `exec`. Names in
  `NO_PROXY` are reached directly. Setup keeps an entry that you changed, so it also
  does not bring later changes of the entry to it. The browser accepts any
  certificate; `make_request` checks them against the system's store.
- **To switch web search off,** set `"enabled": false` in `mcpServers.duckduckgo`
  and `mcpServers.scrapling` in `~/.prime/agent/settings.json`; setup keeps it, but
  still installs and updates `~/.local/share/prime-agent-web`. To remove it, delete
  that folder and both entries; the next setup run installs them again.

## Preview

To see every change without making one, stop Prime Agent, then run this. It needs
Prime Agent 0.10.10 on PATH and an existing `~/.prime`:

```sh
python3 -I -B installer.py preview --home "$HOME"
```

## Cleaning old histories

A saved session is deleted together with its subagent transcripts, artifacts and
caches when its project folder is gone. There is no backup, and the output names
each folder. A renamed or moved project, or one whose parent folder was renamed,
counts as gone too. To keep its histories, make a link at the old path before you
run setup, for example `ln -s ~/Code/app ~/Projects/app`. While setup cleans, it shows
what it is at and how far it is, such as `temporary folders 41 of 169`.

The cleaner keeps a session when:

- its folder, or a link in its place, still exists;
- a Git repository around the folder still exists, because the folder may only be
  missing on the current branch;
- its file was copied or restored after the session, for example from another
  computer or a backup, where the projects may not be back yet;
- its folder may be on a drive or share that is not connected. That is assumed
  for everything below `/mnt`, `/media`, `/run`, `/net` and `/misc`, except on a
  mounted drive from `/etc/fstab` (without `noauto` or `user`) or the Windows
  drive `/mnt/c` in WSL. It is also assumed
  for a missing top-level folder, for a mount from `/etc/fstab` that is missing
  now, and when nothing around the folder has changed since the session;
- it holds improvements that were saved only in that session, or unfinished work,
  or is in use;
- it holds data that the cleaner does not recognize.

Keep drives with projects mounted while setup runs: a mount point elsewhere that
disappears together with its drive looks like a deleted folder.

The cleaner also deletes these leftovers, by the same rules for deleted projects:

- copies of documentation sources in `~/.cache/prime-agent-docs`, or in
  `$XDG_CACHE_HOME/prime-agent-docs` when that is an absolute path, once every project
  that used them was deleted. Copies of sources in `~/.prime/agent/docs-source.json`,
  your list for all projects, stay, also when nothing used them yet. The cleaner never
  changes a list of sources;
- scripts that you removed from the script library (`/scripts` in the chat)
  more than 30 days ago. Scripts in the library stay;
- what Serena stored for deleted projects, unless it holds notes, and its logs after
  30 days;
- folders of nested subagents, which stay behind when you delete a session in Prime
  Agent;
- temporary folders of this setup's programs that were killed more than a day ago,
  also what a killed offline kernel step left in `~/.prime/agent`. The folder of a
  Serena that still runs stays;
- checking tools in `~/.prime/agent/qa-tools` that `scripts/bootstrap` or
  `scripts/bootstrap-security` installed, a week after a newer version;
- older pinned tools in `~/.cache/prime-agent-setup-ci` and
  `~/.cache/supply-chain`, a week after a newer pinned version is there (the CI
  Python 3.11 under `~/.cache/prime-agent-setup-ci/home/.local/share/prime-agent-ci-python` stays);
- an old install copy (`~/.local/share/prime-agent.old.*` and
  `~/.local/share/.prime-agent-install-generations`) once the current
  `~/.local/share/prime-agent` installation exists;
- owned staging leftovers of an interrupted setup (`.prime-setup-stage-*` and
  `.prime-setup-*.tmp`) older than a day;
- containers, networks, volumes and images of stopped `prime-pipeline-*` compose
  projects that a killed `pipeline.py prove` left; a project with a running
  container keeps its objects, and a volume with a fixed name stays, because your
  project can use it by now.

When the cleaner is interrupted, its next run deletes the rest. It leaves caches of
other programs alone, such as the one of uv. Usage records (token counts and costs) of
sessions that you delete in Prime Agent itself stay too.

Setup runs the cleaner each time and reports what it removed. You can also run it
yourself:

```sh
~/.local/bin/prime-agent-clean          # show what would be deleted, and why not
~/.local/bin/prime-agent-clean --yes    # delete
```

Leaving Prime Agent does not stop it: sessions stay open in the background, and a
restart does not close them properly. If that keeps old histories from being
deleted and all open sessions are idle, `--yes` names the sessions and what it
would delete, and asks before it closes Prime Agent. Values and processes in the
open Python sessions are then lost. If a session is still working, is open in a
terminal, was interrupted or has moved to another folder, `--yes` deletes nothing
and says what to do. The same happens without a terminal, where it cannot ask, and
while another Prime Agent runs, for example with a different `TMPDIR`.
When Prime Agent is stopped, `--yes` deletes without a question.

On WSL and in containers the cleaner cannot see every process. There, sessions
that a crash left open stay until the computer or WSL (`wsl --shutdown`) restarts.

When several computers share your home folder over a network, sessions that are open
or were left open by a crash stay, and so do those of projects outside that share.
The cleaner cannot see that a container uses the same `~/.prime` from a local drive:
its project folders look deleted here, unless you mount them at the same path. Do not
share `~/.prime` with such a container, or run setup with those paths present.

## License

[PolyForm Noncommercial 1.0.0](LICENSE.md): free for personal use and other <!-- link-check: ignore -->
noncommercial purposes. Commercial use needs a separate license; ask in the
[issues](https://github.com/richardlindstedt-sys/prime-agent-dist/issues).
[THIRD-PARTY.md](THIRD-PARTY.md) names the software that setup downloads, which has <!-- link-check: ignore -->
its own licenses.

What the setup puts into your repositories is free for everyone, also at work:
`supply_chain.py`, the security check, with the workflow and the hook that it writes, and
the files that `pipeline.py setup` writes are under the MIT License.
