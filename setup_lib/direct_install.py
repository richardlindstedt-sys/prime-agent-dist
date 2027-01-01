"""Preview and directly install the selected portable setup.

This is not a transaction: a failure can leave some selected targets updated.
Other Prime Agent processes and configuration writers should be stopped.
"""

import codecs
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any
from uuid import uuid4
from pathlib import Path

from . import core, harness_install as harness, retired, settings_apply, version


# Only what differs from the defaults of Prime Agent 0.10.10. A value that is already
# there stays, except for the two that keep data on this computer.
SETTINGS = (
    ("factory.enabled", True),
    ("telemetry.enabled", False),
    ("agentTraces.enabled", False),
    # Wait out provider trouble instead of ending the task: ten retries that
    # double from 2 s last about 34 minutes, and usage limits pause until reset.
    ("retry.maxRetries", 10),
    ("retry.provider.maxRetryDelayMs", 600000),
    # Wait for a command of up to two minutes instead of 30 seconds. The Python
    # cell needs the longer limit, or it goes to the background first.
    ("bashAwaitTimeoutMs", 120000),
    ("pythonCellTimeoutMs", 150000),
    ("rlmMaxDepth", 4),
    ("defaultSubagentEffort", "medium"),
)
PRIVATE = ("telemetry.enabled", "agentTraces.enabled")
# Up to version 0.7.0, setup also wrote these, which Prime Agent does not use, and wrote
# back all its values in each run. So they mark an installation that gets the values
# above once more.
UNUSED = {
    "maxContinuations": (10, 25),
    "maxTurns": (50, "unlimited"),
    "maxTokens": (500000, "unlimited"),
    "timeoutMs": (7200000, 28800000),
}
# The shell fills in the home folder, so the entry is the same for every user.
# The first start can take a while, because Serena downloads language servers.
# Prime Agent passes on only HOME, PATH and TMPDIR, so other variables go into the
# shell command. The web servers trust the CA certificates of the system, a
# company's own included, instead of only those that come with their packages.
# Getting past a bot filter can take a minute.
SYSTEM_CAS = (
    "for f in /etc/ssl/certs/ca-certificates.crt /etc/pki/tls/certs/ca-bundle.crt"
    ' /etc/ssl/ca-bundle.pem; do [ -r "$f" ] && export SSL_CERT_FILE="$f" && break;'
    " done; "
)
SERVERS: dict[str, dict[str, Any]] = {
    "serena": {
        "type": "stdio",
        "command": "/bin/sh",
        "args": [
            "-c",
            'exec python3 -I -B "$HOME/.prime/agent/skills/code-navigation/start_serena.py"',
        ],
        "startupTimeoutMs": 60000,
        "callTimeoutMs": 300000,
    },
    "duckduckgo": {
        "type": "stdio",
        "command": "/bin/sh",
        "args": [
            "-c",
            SYSTEM_CAS
            + 'exec "$HOME/.local/share/prime-agent-web/venv/bin/duckduckgo-mcp-server"'
            " --parse-mode markdown",
        ],
        "startupTimeoutMs": 30000,
        "callTimeoutMs": 60000,
    },
    "scrapling": {
        "type": "stdio",
        "command": "/bin/sh",
        "args": [
            "-c",
            'export PLAYWRIGHT_BROWSERS_PATH="$HOME/.local/share/prime-agent-web/browsers"'
            ' SCRAPLING_STATE_DIR="$HOME/.local/share/prime-agent-web/state"; '
            + SYSTEM_CAS
            + 'exec "$HOME/.local/share/prime-agent-web/venv/bin/scrapling-mcp"',
        ],
        "startupTimeoutMs": 30000,
        "callTimeoutMs": 120000,
    },
}
STATE = "harness/harness_state.json"
CLEANUP_TARGET = ".local/bin/prime-agent-clean"
RULES = "AGENTS.md"
RULES_START = b"# Global Prime Agent context"  # of every released version
RULES_HEADING = re.compile(rb"^%b[ \t\r]*$" % RULES_START, re.M)
OWN_RULES = "APPEND_SYSTEM.md"  # Prime Agent reads it in addition to AGENTS.md
ENTRY_FIELDS = (
    "id",
    "kind",
    "title",
    "content",
    "path",
    "metadata",
    "reference",
    "arguments",
    "scope",
    "source",
)


@dataclass
class _Plan:
    """Validated content to write, and one status row for each target."""

    files: dict
    specs: list
    settings_data: bytes
    file_changes: list
    settings_changes: list
    harness_changes: list
    cleanup_data: bytes
    cleanup_status: str
    retired_files: list
    retired_entries: list
    own_rules: bytes | None

    @property
    def files_to_write(self):
        return [row["path"] for row in self.file_changes if _changed([row])]

    @property
    def files_to_remove(self):
        return [r["path"] for r in self.retired_files if r["status"] == "remove"]

    @property
    def entries_to_remove(self):
        return [
            [row["kind"], row["id"]]
            for row in self.retired_entries
            if row["status"] == "remove"
        ]

    @property
    def harness_changed(self):
        return _changed(self.harness_changes) or bool(self.entries_to_remove)


def _changed(rows):
    return any(row["status"] != "unchanged" for row in rows)


def _retired(root, entries):
    """Find leftovers of older versions; keep every copy that was changed."""
    files = []
    for path, digests in retired.FILES.items():
        item = core._read_target(root, path) if root is not None else None
        if item is not None:
            status = "remove" if core._digest(item[0]) in digests else "changed, kept"
            files.append({"path": path, "status": status})
    rows = []
    for (kind, entry_id), digest in retired.ENTRIES.items():
        entry = entries.get(kind, {}).get(entry_id)
        if entry is None or "setup_provenance" not in (entry.get("metadata") or {}):
            continue
        content = entry.get("content")
        same = type(content) is str and core._digest(content.encode()) == digest
        rows.append(
            {
                "kind": kind,
                "id": entry_id,
                "status": "remove" if same else "changed, kept",
            }
        )
    return files, rows


def _own_rules(root):
    """New content of OWN_RULES when AGENTS.md has text of the user, else None: all of
    it, or what stands above our rules."""
    rules = core._read_target(root, RULES) if root is not None else None
    if rules is None:
        return None
    own = RULES_HEADING.split(rules[0].removeprefix(codecs.BOM_UTF8), 1)[0].strip()
    item = core._read_target(root, OWN_RULES)
    kept = item[0].rstrip() if item else b""
    # Only as whole paragraphs: inside a sentence, the same words can say another thing.
    if not own or b"\n\n%b\n\n" % own in b"\n\n%b\n\n" % kept:
        return None
    return (kept + b"\n\n" if kept else b"") + own + b"\n"


def _settings(document):
    """Set the selected leaves without exposing old settings in the report."""
    changes = []
    limits = document.get("autonomous")
    limits = limits if type(limits) is dict else {}
    unused = [name for name, values in UNUSED.items() if limits.get(name) in values]
    # Since setup adds these servers, it writes no limits: then they are the user's.
    servers = document.get("mcpServers", {})
    if type(servers) is dict and {"duckduckgo", "scrapling"} <= servers.keys():
        unused = []
    for name in unused:
        del limits[name]
        changes.append(
            {"path": f"autonomous.{name}", "value": None, "status": "remove"}
        )
    if unused and not limits:
        del document["autonomous"]
    for path, value in SETTINGS:
        parts = path.split(".")
        node = document
        status = "absent"
        for part in parts[:-1]:
            if part not in node:
                node[part] = {}
            elif type(node[part]) is not dict:
                node[part] = {}
                status = "conflict"
            node = node[part]
        leaf = parts[-1]
        if leaf in node:
            old = node[leaf]
            own = not unused and path not in PRIVATE
            if type(old) is type(value) and (own or old == value):
                shown = value if old == value else "your own"
                changes.append({"path": path, "value": shown, "status": "unchanged"})
                continue
            status = "conflict"
        changes.append({"path": path, "value": value, "status": status})
        node[leaf] = value
    # Add a server, but keep an entry of that name: it is the user's own or was
    # changed by the user, for example to switch the server off.
    servers = document.get("mcpServers", {})
    if type(servers) is dict:
        for name, value in SERVERS.items():
            status = "unchanged" if name in servers else "absent"
            servers.setdefault(name, value)
            path = f"mcpServers.{name}"
            changes.append({"path": path, "value": value, "status": status})
        document["mcpServers"] = servers
    return changes


def _entry_matches(entry, spec):
    return type(entry) is dict and all(
        k in entry and harness._strict_equal(entry[k], spec[k]) for k in ENTRY_FIELDS
    )


def _check_harness_size(state, specs, changes):
    if not any(row["status"] != "unchanged" for row in changes):
        return
    if state is None:
        state = {
            "schema": 1,
            "entries": {
                kind: {}
                for kind in ("prompt", "memory", "skill", "subagent", "factory")
            },
            "refinements": [],
        }
    # The runtime pretty-prints each whole state after an upsert. Bound every
    # intermediate state by retaining all existing entries plus all additions.
    encoded = json.dumps(state, indent=2, ensure_ascii=False).encode("utf-8")
    size = len(encoded)
    for spec, change in zip(specs, changes):
        if change["status"] != "unchanged":
            entry = json.dumps(spec, indent=2, ensure_ascii=False).encode("utf-8")
            size += len(entry) + 8 * entry.count(b"\n") + 512
    if size > harness.MAX_HARNESS_BYTES:
        raise core.SetupError(
            "updated harness state may exceed the 16 MiB safety limit; no changes made"
        )


def _inspect(home, payload):
    files = core._load_payload(payload)
    specs = harness._specs(payload)
    source = Path(os.path.abspath(payload)).parent.parent / "cleanup.py"
    cleanup_data = version.trusted_read(source, allow_root_sticky=True)
    home_root = core._open_home(home, reject_repo=True)
    try:
        cleanup_item = core._read_target(home_root, CLEANUP_TARGET)
        cleanup_status = (
            "absent"
            if cleanup_item is None
            else (
                "conflict"
                if cleanup_item[0] != cleanup_data
                else (
                    "unchanged" if cleanup_item[1] & 0o500 == 0o500 else "mode change"
                )
            )
        )
    finally:
        os.close(home_root)
    root, _ = core._config(home)
    try:
        settings_item = (
            core._read_target(root, "settings.json") if root is not None else None
        )
        if root is not None:
            try:
                os.stat("settings.json.lock", dir_fd=root, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise core.SetupError(
                    f"{core._where(root, 'settings.json.lock')}: a program may be "
                    "writing the settings; stop Prime Agent, and delete this lock if "
                    "it stays, then run setup again"
                )
        document = settings_apply._document(settings_item[0] if settings_item else None)
        settings_changes = _settings(document)
        # Validate serialization before changing any target.
        try:
            settings_data = (settings_apply._encode(document) + "\n").encode("utf-8")
        except RecursionError as exc:
            raise core.SetupError(
                "settings are too deeply nested; no changes made"
            ) from exc
        if (
            any(row["status"] != "unchanged" for row in settings_changes)
            and len(settings_data) > settings_apply.MAX_SETTINGS_BYTES
        ):
            raise core.SetupError(
                "updated settings exceeds the 4 MiB safety limit; no changes made"
            )

        file_changes = []
        for path, data in files.items():
            old = core._read_target(root, path) if root is not None else None
            file_changes.append(
                {
                    "path": path,
                    "status": "absent"
                    if old is None
                    else ("unchanged" if old[0] == data else "conflict"),
                }
            )
        core._validate_harness(root)
        if root is not None:
            harness._runtime_artifacts(root)
            state_item = core._read_target(root, STATE)
        else:
            state_item = None
        if state_item is not None and len(state_item[0]) > harness.MAX_HARNESS_BYTES:
            raise core.SetupError("harness state exceeds size limit")
        # The runtime's loader must represent the whole existing state without
        # discarding unrelated entries, before any selected entry is changed.
        harness._run_kernel(home, [], "combined-inspect")
        state = core._json(state_item[0]) if state_item else None
        entries = {} if state is None else state.get("entries", {})
        harness_changes = []
        for spec in specs:
            old = entries.get(spec["kind"], {}).get(spec["id"]) if state else None
            harness_changes.append(
                {
                    "kind": spec["kind"],
                    "id": spec["id"],
                    "status": "absent"
                    if old is None
                    else ("unchanged" if _entry_matches(old, spec) else "conflict"),
                }
            )
        _check_harness_size(state, specs, harness_changes)
        return _Plan(
            files,
            specs,
            settings_data,
            file_changes,
            settings_changes,
            harness_changes,
            cleanup_data,
            cleanup_status,
            *_retired(root, entries),
            _own_rules(root),
        )
    finally:
        if root is not None:
            os.close(root)


def preview(home, payload):
    plan = _inspect(home, payload)
    cleanup_status = plan.cleanup_status
    prefix = Path(home) / ".prime" / "agent"
    writes = [str(prefix / path) for path in plan.files_to_write]
    if plan.own_rules is not None:
        writes.append(str(prefix / OWN_RULES))
    if _changed(plan.settings_changes):
        writes.append(str(prefix / "settings.json"))
    if plan.harness_changed:
        writes.extend(
            [
                str(prefix / STATE),
                str(prefix / "harness/harness_state.json.lock") + "/",
                str(prefix / "harness/harness_state.json.lock/owner"),
                str(prefix / "harness/harness_state.json.<pid>.<uuid>.tmp"),
            ]
        )
    if writes:
        paths = list(plan.files_to_write)
        if _changed(plan.settings_changes):
            paths.append("settings.json")
        if plan.harness_changed:
            paths.append(STATE)
        root, _ = core._config(home)
        try:
            if root is None:
                writes.append(str(prefix) + "/")
                dirs = {
                    "/".join(path.split("/")[:i])
                    for path in paths
                    for i in range(1, len(path.split("/")))
                }
            else:
                dirs = set(core._missing_dirs(root, paths))
            writes.extend(str(prefix / directory) + "/" for directory in sorted(dirs))
        finally:
            if root is not None:
                os.close(root)
        writes.extend(
            sorted(
                {
                    str((prefix / path).parent / ".prime-setup-<uuid>.tmp")
                    for path in paths
                    if path != STATE
                }
            )
        )
    cleanup_path = Path(home) / CLEANUP_TARGET
    if cleanup_status != "unchanged":
        writes.append(str(cleanup_path))
        home_root = core._open_home(home, reject_repo=True)
        try:
            writes.extend(
                str(Path(home) / directory) + "/"
                for directory in core._missing_dirs(home_root, [CLEANUP_TARGET])
            )
        finally:
            os.close(home_root)
        writes.append(str(cleanup_path.parent / ".prime-setup-<uuid>.tmp"))
    return {
        "status": "changes" if writes or plan.files_to_remove else "already installed",
        "target": str(prefix),
        "files": plan.file_changes,
        "settings": plan.settings_changes,
        "harness_entries": plan.harness_changes,
        "retired": plan.retired_files + plan.retired_entries,
        "cleanup_command": {"path": str(cleanup_path), "status": cleanup_status},
        "own_rules": None if plan.own_rules is None else str(prefix / OWN_RULES),
        "writes": writes,
        "removes": [str(prefix / path) for path in plan.files_to_remove],
        "note": "Direct overwrite; no backup or rollback. A failure may leave partial changes.",
        "warning": (
            f"After installation, setup.sh removes saved sessions in {prefix / 'sessions'} "
            "whose project folder was deleted, with their artifacts and caches. "
            "installer.py install does not."
        ),
    }


def _remove_target(home, root, path):
    """Remove a file that an older version installed, and nothing else."""
    core._check_config(home, root)
    parent, name = core._parent(root, path)
    if parent is None:
        return
    try:
        core._check_parent(root, path, parent)
        item = core._read_target(root, path)
        if item is None or core._digest(item[0]) not in retired.FILES[path]:
            raise core.SetupError("target changed before removal")
        os.unlink(name, dir_fd=parent)
        os.fsync(parent)
    finally:
        os.close(parent)


def _write_target(home, root, path, data, *, home_root=False, executable=False):
    check_root = core._check_home if home_root else core._check_config
    check_root(home, root)
    parent, name = core._parent(root, path, create=True)
    try:
        core._check_parent(root, path, parent)
        old = core._read_target(root, path)
        temp = ".prime-setup-" + uuid4().hex + ".tmp"
        flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_CREAT | os.O_EXCL
        fd = os.open(temp, flags, 0o600, dir_fd=parent)
        created = True
        try:
            try:
                info = os.fstat(fd)
                core._check_file(info)
                core._check_mount(parent, fd)
                core._check_attributes(fd)
                if old is not None and info.st_gid != old[2]:
                    os.fchown(fd, -1, old[2])
                mode = old[1] if old is not None else 0o600
                if executable and mode & 0o500 != 0o500:
                    mode = 0o700
                os.fchmod(fd, mode)
                view = memoryview(data)
                while view:
                    count = os.write(fd, view)
                    if not count:
                        raise core.SetupError("short write")
                    view = view[count:]
                os.fsync(fd)
            finally:
                os.close(fd)
            check_root(home, root)
            core._check_parent(root, path, parent)
            if core._read_target(root, path) != old:
                raise core.SetupError("target changed while writing")
            os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
            created = False
            os.fsync(parent)
        finally:
            if created:
                os.unlink(temp, dir_fd=parent)
    finally:
        os.close(parent)


def install(home, payload, *, confirm_stopped=False):
    # The option remains accepted for existing callers, without a new opt-in.
    plan = _inspect(home, payload)
    if not (
        plan.files_to_write
        or plan.files_to_remove
        or _changed(plan.settings_changes)
        or plan.harness_changed
        or plan.cleanup_status != "unchanged"
    ):
        return {
            "status": "already installed",
            "target": str(Path(home) / ".prime/agent"),
        }
    stage = "creating the target directory"
    root = None
    try:
        root, _ = core._config(home, create=True)
        if plan.own_rules is not None:
            stage = "writing " + OWN_RULES
            _write_target(home, root, OWN_RULES, plan.own_rules)
        for path in plan.files_to_write:
            stage = "writing " + path
            _write_target(home, root, path, plan.files[path])
        for path in plan.files_to_remove:
            stage = "removing " + path
            _remove_target(home, root, path)
        if _changed(plan.settings_changes):
            stage = "writing settings.json"
            _write_target(home, root, "settings.json", plan.settings_data)
        if plan.harness_changed:
            stage = "updating harness entries"
            core._check_config(home, root)
            parent, _ = core._parent(root, STATE, create=True)
            os.close(parent)
            # Up to ten seconds, only after a run that was killed.
            time.sleep(harness._runtime_artifacts(root))
            harness._run_kernel(home, plan.specs, "direct", plan.entries_to_remove)
        if plan.cleanup_status != "unchanged":
            stage = "writing " + CLEANUP_TARGET
            home_root = core._open_home(home, reject_repo=True)
            try:
                _write_target(
                    home,
                    home_root,
                    CLEANUP_TARGET,
                    plan.cleanup_data,
                    home_root=True,
                    executable=True,
                )
            finally:
                os.close(home_root)
        return {"status": "installed", "target": str(Path(home) / ".prime/agent")}
    except (core.SetupError, OSError) as exc:
        raise core.SetupError(
            f"failed while {stage}; installation may be partial, rerun to continue: {exc}"
        ) from exc
    finally:
        if root is not None:
            os.close(root)
