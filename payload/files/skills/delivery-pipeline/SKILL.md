---
name: delivery-pipeline
description: Write and prove the checks of a project. Use at the start of every new project, in a takeover, after a yes to missing checks, and when the user asks to set up or improve QA, local CI, a check gate or a pipeline, or for a release or a deployment.
---

# QA and delivery pipelines

Use when a project starts, in a takeover, after a yes to missing checks, and when
a user asks to set up, improve or verify QA, local CI, a delivery pipeline or a
repository check gate. To start a project, the next section is enough. Follow
global `AGENTS.md`, project instructions and the user's explicit scope. A
read-only review stays read-only. Do not assume a language, Git host, model,
cloud provider, container or hosted CI. Is the request to use Prime Agent in an
existing project, or to align or convert one? Then follow
`~/.prime/agent/prompts/takeover.md`, which uses this skill for the pipeline.

## The pipeline of a project

A new project gets this form from the start, and a takeover replaces the old
pipeline with it. In other projects improve what is there and do not add a second one;
after a yes to their missing checks, setup adds what is missing. Two scripts do the
work, so do not write these files by hand:

1. `python3 ~/.prime/agent/skills/delivery-pipeline/pipeline.py setup`. In a new project:
   `git init` first, so that the scaffold command of the framework makes no commit of its
   own; then that command; then this, before you add packages. In a folder without a
   framework: `--language TypeScript` (or another language). Does the scaffold command
   refuse a folder with files? Run it in an empty temporary folder and move its files
   here. Setup writes what is missing: `scripts/check` with the checks for the languages
   here, strict settings for their tools, the browser tests of a web page, settings that
   keep out versions younger than three days, the scan and the hook. It keeps the tools
   that the project has. It changes no file that exists, except that it adds its settings
   at the end of a `pyproject.toml` that has none for these tools. It leaves out what a
   `Not wanted:` line in `ENVIRONMENT.md` names, and prints what is left to do, in order.
   The packages that it names need no `look` and no lock file first. It knows JavaScript,
   TypeScript, Python, Go, Rust, C# (`dotnet format whitespace`, a build with
   `-warnaserror`, `dotnet test`), PowerShell (PSScriptAnalyzer with its settings file,
   Pester), Bicep (`bicep lint` with `bicepconfig.json` rules at `error`), Dockerfiles
   (hadolint), shell scripts (shellcheck) and Blood (`blood check`, `lint` and `test`, each
   with its own store). Every project also gets `scripts/check_text.py` with two rows: no
   trailing whitespace (excuse a file with `<path> -whitespace` in `.gitattributes`; a line
   break in Markdown is a backslash; CRLF line ends are fine) and no broken relative link in Markdown (excuse one
   with `<!-- link-check: ignore -->` in its line). In the table, `{*.sh,*.bash}` stands
   for the files that Git knows. These checks and Ruff leave out the files of a skill from
   a project source, and the copy of its license, while nobody changed them. The other tools
   that setup adds for JavaScript, TypeScript, Python and Rust leave out the whole folder
   `.prime`: by themselves, with an option in the table, or through `biome.json` and
   `knip.json`. The package scan and the secret scan read it. A repository of only Markdown documents gets these two
   rows and the hook as well (`--language Markdown` when it has no file yet). Declining
   uses the names of the scan: `Not wanted: whitespace check` or `link check`. In a project
   with a check of its own, setup names each
   missing row with its command. It installs nothing and names how to get a missing tool.
   For another language add its formatter, linter and tests to the table yourself.
   Does a script name an older `scripts/check`? `pipeline.py setup --update` puts the
   current one around the table of the project, without a question.
2. `python3 ~/.prime/agent/skills/delivery-pipeline/pipeline.py prove`. It plants typical
   mistakes in a copy of the project, one at a time: a wrong type, a swallowed error, a
   forgotten promise (also one returned by a library, which Biome's rule misses), a
   failing test, an empty catch block, an unused Bicep variable,
   `MAINTAINER` in a Dockerfile, an unquoted `[ -n $VAR ]`, trailing whitespace, a broken
   link, and a token where the check itself scans for secrets. The check has to fail for
   each. A product bug that a test of the product catches, and what prove does not know,
   go into `.prime/agent/mistakes.json`: `{"mistakes": [{"name": "...", "check": "<row>",
   "file": "<path>", "replace": "...", "with": "..."}]}`, or `"text"` for a new file;
   `"failed_line"` (default `^FAILED  {check}: `) says how the check names a failed row.
   Each counts only when its own row fails and no other. Without them prove says that no
   product bug was planted. The mistakes are planted one after another in one copy, with
   one run of the check at a time. Repair what lets one through and repeat it, also after
   a later change of `scripts/check`, of the settings or of `mistakes.json`.
   Is a port fixed in the tests, or a container name or host port in a compose file? Then
   stop your own server or containers first. A database outside the project, such as one
   that `.env` names, is used by each run of prove too, and so is a Docker volume with a
   fixed `name:`, which the copy shares by that name. At the end prove removes only the
   containers, networks, volumes and images of its own copy. A trial that was killed
   leaves its copy, with your `.env`, in the folder of temporary files. The next one
   removes it and its containers.

`contract.py report` of a new project or a takeover stays open until both are done.

| Part | What it does |
| --- | --- |
| `scripts/check` | The one command for all checks. It can be in the language that the project uses for scripts (`scripts/check.sh`, `scripts/check.ps1`). Without an option it is fast enough to run after every change: format, lint, types and the quick tests. `--full` (`-Full` in PowerShell) adds the slow tests and builds, among them the browser or terminal tests of a project with an interface: without a visible window, and with the browser of the computer (`ui-testing` skill). It only calls the tools of the project, side by side where they do not depend on each other, and ends with exit code 0 only when all of them ran and passed; a missing tool is a failure. On WSL the one that setup wrote leaves the folders of Windows (`/mnt/c/...`) out of `PATH`. The one that setup wrote runs nothing twice: for 24 hours it remembers each row that passed, for exactly these files (contracts left out), `.env` files, ignored folders of generated code, installed packages, tools and variables. So after a failure only the rows without a pass run, the slow ones wait until the fast ones pass, `--full` uses the passes of the fast run, and the hook those of the task. When a LAST row has to run, the FULL rows run before it once more, because it needs their build. `--again` repeats all; use it when something changed that it cannot see: a database, a library outside the project (`npm link`, a Go `replace`), a build output or another file that Git ignores. A change of any file repeats every row, because any test can read any file. No other records, no more levels, no switches that skip a check |
| `scripts/supply_chain.py` | Secrets, vulnerable packages and the SBOM, from `supply_chain.py setup` (below) |
| `.githooks/pre-push` | Written by `pipeline.py setup`: a look for secrets in the outgoing commits and, when these change a lock file or a manifest, for malicious packages and vulnerabilities that they bring in, then `scripts/check --full` on the files as they are here, unless the pushed commits change only documentation, as `next_step.py` counts it. It stops when a file that the pushed commits have changed is changed again and not committed, and only names other differences. Each clone turns it on with `git config --local core.hooksPath .githooks`, the "Once after cloning" command in `ENVIRONMENT.md`. That turns off every hook in the folder that `git config core.hooksPath` names now, or else in `.git/hooks`, so look there first: what has to go on needs a place in ours. The upload of Git LFS is part of it already. The hook reads Git's list of pushed commits once, into `$refs`: give that to a command that wants it on standard input. A branch or worktree from before this commit has no hook at all: merge the new commit into it before you push it. A small `.gitattributes` beside each of the two lets them work in a clone with Windows line ends. It replaces a hook manager |
| Hosted CI, such as GitHub Actions | Only where the user asks for it (`Wanted: hosted CI` in `ENVIRONMENT.md`), or a result that the user asked for has no other way. Otherwise its workflows are switched off on GitHub, or in a repository of others the runs that a push starts are cancelled (`version-control-workflows`, Hosted CI). It runs `scripts/check --full` and `scripts/supply_chain.py` once more, nothing that only exists there. It replaces the run on this computer only after `Wanted: hosted CI`: then its passed run of the pushed commit is the complete check (`hosted_ci.py wait`). `supply_chain.py setup --github` writes a workflow for the second one |
| Release or deployment | The command that delivers runs `scripts/supply_chain.py` first, with `--artifact` for what is delivered (a folder with a built web page, a file, an image), and stops when it fails or cannot run. This finds vulnerabilities that became known since the last change, and secrets that the build put into the pages |

`ENVIRONMENT.md` names these commands below "Commands".

## Discover and plan

1. Establish the requested outcome, authorized effects and target. Consult
   only documentation and configuration the user permits. Inspect the actual
   stack, toolchains, lockfiles, existing checks, version-control state and
   delivery artifacts without exposing credentials or other secrets.
2. Reuse existing project-native checks and compatible tools, and a starter for
   this language or toolchain from the script library, if it has one
   (`script-library` skill). For real gaps,
   research current official guidance, maintenance, compatibility, security,
   licensing and artifact integrity before selecting or installing tools.
   Project dependencies belong in their project environment. Every other tool is on
   the computer once: the system's, or else one in the home folder that all projects
   share ([ENGINEERING.md](../../ENGINEERING.md) has the order).
   Do not alter shared environments, persistent PATH or unrelated software
   without authorization; name the PATH change that a tool needs.
3. Treat a specific setup request and specific approvals already given as
   authorization for their stated scope. Do not ask again for the same action.
   Group genuinely missing consequential permissions into one clear request;
   never infer permission to disclose private source or credentials, overwrite
   existing hooks, deploy, or push to an unapproved destination.
4. Follow the planning and review requirements in global
   [AGENTS.md](../../AGENTS.md) before acting; a review is not authorization.

## Build and verify the workflow

1. Run the applicable authorized checks for any QA request. Build or change
   project-specific fast and full gates only when implementation is authorized;
   a read-only review reports missing workflow pieces without changing them.
   Include applicable formatting, lint, type checks, unit and integration
   tests; do not silently skip required checks. Follow global
   [AGENTS.md](../../AGENTS.md) for impact-based selection, evidence reuse and
   gate-change requirements. Use task-appropriate parallelism and disk-backed scratch for large work;
   follow [ENGINEERING.md](../../ENGINEERING.md) for worker lifecycle and concurrency.
   Do not disable Prime Agent subagents or impose global memory limits unless
   the user explicitly requests them.
2. Put the security and supply-chain check into every pipeline you set up, unless the
   repository already has an equivalent one or the user does not want it.
   `pipeline.py setup` adds it. Is only this part missing? In the repository, run
   `python3 ~/.prime/agent/skills/delivery-pipeline/supply_chain.py setup`. It adds
   `scripts/supply_chain.py`. A copy from an older version stays until `setup --update`
   replaces it, together with a hook that an older version of it wrote, and lists the
   settings for safe installs that the project still lacks. When a script names that
   step, do it and add those settings, without a question. Does the user want hosted CI
   on GitHub? Then `--github` also adds a workflow, which runs each week too, because new
   vulnerabilities become known without a change, and `ENVIRONMENT.md` needs the line
   `Wanted: hosted CI`, which the script names. Then
   - in the pre-push hook, use
     `python3 scripts/supply_chain.py --commit <pushed sha> --outgoing <remote>`. It
     looks for secrets, and at the packages only when the pushed commits change them.
     Then only known bad packages stop the push: malware in any package, and a
     vulnerability that the packages of the remote did not have yet. A known
     vulnerability of an old package, a missing lock file or a missing setting must not
     stop the push of other work. `Not wanted: vulnerability scan` in `ENVIRONMENT.md` is
     for a user who wants only the secret scan: of the packages, then only malware stops
     a push or the full check. `setup --hook` writes such a hook.
     Found the full check in an older hook? Change it to this, once the CI or the command
     that releases or deploys stops on a vulnerability; ask first, because it changes
     what stops a release;
   - for another CI system, add `python3 scripts/supply_chain.py` as a job on a full
     clone;
   - when packages change, before their code runs here: (1) for a new name,
     `python3 ~/.prime/agent/skills/delivery-pipeline/supply_chain.py look npm:<name>`
     (`pypi:`, `cargo:`, `composer:`), because a remembered name can be invented, one
     letter off, or only the name of a module of another package; (2) add it without
     running its code: `npm install --ignore-scripts <name>`, `uv add --no-sync <name>`;
     (3) `python3 scripts/supply_chain.py --worktree`, which checks the files as they are
     now. Of the known vulnerabilities, it stops only on those that the packages of HEAD
     did not have. It also stops on install scripts that nobody decided on yet:
     `npm install-scripts ls` lists them, then `npm install-scripts deny <name>`, or
     `approve <name>` and `npm rebuild <name>` when the package does not work without it;
     (4) then `uv sync`. Never use `--force`, `--legacy-peer-deps` or
     `--dangerously-allow-all-scripts`: raise the package that npm names;
   - let the command that releases or deploys run it first and stop when it fails or
     cannot run;
   - run it, and fix what it reports: update vulnerable packages, create missing lock
     files, add the missing settings for safe installs, and tell the user about a leaked
     secret, which only they can replace. For what cannot be fixed now, add an exception
     for that one finding, with a reason and an end date, and name it in the final
     answer. Is a security fix too new for the age limit? Exempt only that package, never
     lower the limit: `minimumReleaseAgeExclude` (pnpm) and `npmPreapprovedPackages`
     (Yarn) take `<name>@<version>`, `exclude-newer-package` (uv) a name with a date.
     `min-release-age-exclude` (npm) takes only a name: remove the line once the lock
     file has the version;
   - for a Maven project, or a Gradle one without lock files, check what it builds with
     `--artifact` and accept its project file with `--unlocked-ok <path>`;
   - for software that is delivered as a file or an image, run it after the build with
     `--artifact <path, docker-archive:FILE or docker:image> --sbom <file>` and ship that
     SBOM. A path is also searched for secrets, and for the values of the project's `.env`
     files; a value that is public by design, such as an anon key or a Google API key for
     the browser, is only named. An image is searched for secrets only as a file: `docker
     save -o image.tar NAME`, then `--artifact docker-archive:image.tar` (or
     `oci-archive:FILE`), layer by layer with the scanner's rules, but not for the values of
     the `.env` files; `docker:NAME` checks only its packages. Has the release of its Linux
     distribution fixes that the image lacks? Build on the newest image of that release,
     or update its packages in the Dockerfile, such as `apk upgrade --no-cache` or
     `apt-get update && apt-get upgrade -y`. For rpm images, AlmaLinux and Rocky Linux
     packages are checked in their major release's OSV ecosystem (such as `AlmaLinux:9`);
     Fedora has no OSV database and Red Hat advisories need repository-qualified
     ecosystems that a syft purl does not carry, so those rpm packages are skipped.

   It scans the commit and its history for secrets, writes a CycloneDX SBOM and fails on
   known vulnerabilities from severity 7 (`--fail-on`). A vulnerability in a package of a
   Linux distribution that has no fix for it yet is listed but does not stop. When the
   download of the vulnerability list fails, the list of the last download that worked is
   used if it is up to 7 days old, and the output says from when it is. A comment such
   as `betterleaks:allow` in a line does not count, only `.betterleaksignore` does. A
   finding of a general rule that is not sure, in tests and their data, translations and
   samples, is named but does not fail; a token fails everywhere. Pictures, fonts, binary
   files over 20 MB, the files that Git LFS keeps and the message of a tag are not
   searched. The lines of a key inside a program (ELF, Mach-O or PE) are named as left
   out; in other binary files they count. A path in `.betterleaks.toml` begins with `(?:^|/)`, not `^`, because binary
   files are scanned below another folder. It downloads pinned scanners and the
   vulnerability list, and sends nothing about the project; `--online` is faster but
   sends package names, so use it only when the user agrees. It runs on Linux and macOS.
   It does not analyze the project's own code: add the ecosystem's scanner for that when
   the risk calls for it.

3. In a pipeline with its own tools, cover the same. Does it keep results for a
   state of the files? Leave `.prime/agent/contracts/` out of the key. Use redacted secret scans of the current
   tree and the exact authorized outgoing content when a push is possible,
   an up-to-date dependency vulnerability audit,
   and an artifact-matched SBOM for distributable artifacts. Assess the tools
   themselves, including compiled binary dependencies where applicable.
   Check scanner coverage with a known-detectable positive control and
   representative-path canaries in disposable fixtures for each applicable scan
   mode. Use the same scanner version and coverage-relevant rules, exclusions and
   options, or a sanitized equivalent; do not copy credentials or insert canaries
   into real outgoing history. If required coverage is missing or unknown, block
   or use an authorized alternative; canaries are limited evidence, not proof. A verified false-positive exception must be
   documented and limited to the exact content and finding, never a whole file or
   rule. Unresolved findings of a scan block unless the user explicitly accepts a specific
   exception; never call such a check a pass. Distinguish module matches from
   proven reachable vulnerable code; never claim an unavailable audit passed.
   If a required outgoing range cannot be determined or scanned, report it as
   blocked.
   Obtain authorization before network access or transmitting private
   dependency metadata, source, artifacts or findings to external services.
   Use disposable fixtures and explicit authorization for dynamic testing.
4. The CI is local: the full gate runs on this computer before a push of code and
   before a release, unless the user says something else; a push of documentation
   alone needs only the secret scan of the outgoing commits. Hosted CI is an
   addition. Never leave a check to it because the check is slow, or cannot run here:
   solve that, for example in a container, or report the check as blocked. A
   versioned per-repository
   pre-push hook may run the full local gate when authorized, with the check of the
   packages only when they change (step 2); preserve any
   existing hook configuration and never change global Git configuration.
   Prefer impact-based pre-commit checks and one full pre-push gate with a
   single owner. Avoid an identical full run immediately beforehand when the
   required gate will run on equivalent inputs; preserve all mandatory checks,
   broader pre-commit requirements and existing gate rules.
   The look for secrets covers the pushed commits; the other checks see the files as
   they are, so do not call them a check of the commit when the hook names a
   difference. Ensure that the gate reports blocked
   prerequisites and documents recovery and any deliberate bypass.
5. Verify the final workflow with project-native commands and independent
   evidence. Follow global [AGENTS.md](../../AGENTS.md) for risk-based
   implementation review, evidence reuse, commit-snapshot guards, pre- and
   post-commit QA, and authorized
   push/PR/MR safeguards. An implemented gate must fail or stop when a required
   check cannot pass; a full workflow pass requires every applicable required
   check to succeed. The optional [EVIDENCE.md](EVIDENCE.md) is a form for
   recording the evidence, not a gate or proof.
6. Did you set up a pipeline for a language that `pipeline.py` does not know, and the
   library has no starter for it? Save the setup as one, so that the next project
   begins with it: `script-library` skill, Save a starter for new projects.
7. Report exact checks and outcomes, remaining risks, resource and network
   effects, changed paths, and local setup still needed. Tests, scans, model
   reviews and completed automation are evidence, not proof of correctness or
   security.
