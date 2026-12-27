---
name: delivery-pipeline
description: Establish or improve a project-adaptive QA or delivery pipeline when the user requests it. Covers local or hosted gates, toolchain and supply-chain verification, independent pre-commit review, safe automation and evidence.
---

# Requested QA and delivery pipelines

Use when a user asks to set up, improve or verify QA, local CI, a delivery
pipeline or a repository check gate. Follow global `AGENTS.md`, `project-docs`,
`agentic-code-qa`, project instructions and the user's explicit scope. A
read-only review stays read-only. Do not assume a language, Git host, model,
cloud provider, container or hosted CI.

## Discover and plan

1. Establish the requested outcome, authorized effects and target. Consult
   only documentation and configuration the user permits. Inspect the actual
   stack, toolchains, lockfiles, existing checks, version-control state and
   delivery artifacts without exposing credentials or private configuration.
2. Reuse existing project-native checks and compatible tools, and a starter for
   this language or toolchain from the script library, if it has one
   (`script-library` skill). For real gaps,
   research current official guidance, maintenance, compatibility, security,
   licensing and artifact integrity before selecting or installing tools.
   Project dependencies belong in their project environment; languages, compilers
   and other large tools are installed once for the user; approved tools
   intended for reuse may live in the selected Prime Agent `qa-tools/` tree.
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
2. Put the security and supply-chain check into every pipeline you set up, unless
   the repository already has an equivalent one or the user does not want it. In
   the repository, run
   `python3 ~/.prime/agent/skills/delivery-pipeline/supply_chain.py setup`. It adds
   `scripts/supply_chain.py`, and for a GitHub repository a workflow that also runs
   each week, because new vulnerabilities become known without a change. Then
   - in the pre-push hook, look only for secrets:
     `python3 scripts/supply_chain.py --commit <pushed sha> --outgoing <remote>`. A new
     vulnerability in an old package must not stop the push of other work. Found the
     full check in an older hook? Change it to this;
   - for another CI system, add `python3 scripts/supply_chain.py` as a job on a full
     clone. Without any CI, run it when dependencies change and before a release;
   - run it, and fix what it reports: update vulnerable packages, create missing
     lock files, and tell the user about a leaked secret, which only they can
     replace. For what cannot be fixed now, add an exception for that one finding,
     with a reason and an end date, and name it in the final answer;
   - for a Maven project, or a Gradle one without lock files, check what it builds
     with `--artifact` and accept its project file with `--unlocked-ok <path>`;
   - for software that is delivered as a file or an image, run it after the build
     with `--artifact <path or docker:image> --sbom <file>` and ship that SBOM.

   It scans the commit and its history for secrets, writes a CycloneDX SBOM and
   fails on known vulnerabilities from severity 7. It downloads pinned scanners and
   the vulnerability list, and sends nothing about the project; `--online` is faster
   but sends package names, so use it only when the user agrees. It runs on Linux
   and macOS. It does not analyze the project's own code: add the ecosystem's
   scanner for that when the risk calls for it.
3. In a pipeline with its own tools, cover the same: use redacted secret scans of the current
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
4. Prefer the user's chosen local or hosted CI. A versioned per-repository
   pre-push hook may run the full local gate when authorized, without the check of
   all packages for vulnerabilities (step 2); preserve any
   existing hook configuration and never change global Git configuration.
   Prefer impact-based pre-commit checks and one full pre-push gate with a
   single owner. Avoid an identical full run immediately beforehand when the
   required gate will run on equivalent inputs; preserve all mandatory checks,
   broader pre-commit requirements and existing gate rules.
   Ensure the gate checks the content actually being pushed, reports blocked
   prerequisites and documents recovery and any deliberate bypass.
5. Verify the final workflow with project-native commands and independent
   evidence. Follow global [AGENTS.md](../../AGENTS.md) for risk-based
   implementation review, evidence reuse, commit-snapshot guards, pre- and
   post-commit QA, and authorized
   push/PR/MR safeguards. An implemented gate must fail or stop when a required
   check cannot pass; a full workflow pass requires every applicable required
   check to succeed. The optional [EVIDENCE.md](EVIDENCE.md) is a form for
   recording the evidence, not a gate or proof.
6. Did you set up the project or its pipeline here, and the library has no starter
   for this language or toolchain? Save the setup as one, so that the next project
   begins with it: `script-library` skill, Save a starter for new projects.
7. Report exact checks and outcomes, remaining risks, resource and network
   effects, changed paths, and local setup still needed. Tests, scans, model
   reviews and completed automation are evidence, not proof of correctness or
   security.
