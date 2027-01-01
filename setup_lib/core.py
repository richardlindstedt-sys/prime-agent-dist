"""Install an explicit payload under one selected Linux Prime Agent directory.

Operations use directory descriptors and never intentionally follow symlinks.
This is not isolation from another process that can rename directories or race
file replacements as the same user; run it without concurrent configuration edits.
"""

import hashlib
import json
import os
import stat

from . import version

PAYLOAD_FILES = (
    "AGENTS.md",
    "ENGINEERING.md",
    "prompts/scripts.md",
    "prompts/sources.md",
    "prompts/takeover.md",
    "skills/script-library/SKILL.md",
    "skills/script-library/library.py",
    "skills/script-library/test_library.py",
    "skills/project-docs/SKILL.md",
    "skills/project-docs/docs_sources.py",
    "skills/project-docs/test_docs_sources.py",
    "skills/project-docs/docs_search.py",
    "skills/project-docs/test_docs_search.py",
    "skills/project-docs/project_sources.py",
    "skills/project-docs/test_project_sources.py",
    "skills/project-docs/source_items.py",
    "skills/project-docs/test_source_items.py",
    "skills/project-docs/registry.py",
    "skills/project-docs/test_registry.py",
    "skills/project-docs/components.py",
    "skills/project-docs/test_components.py",
    "skills/project-docs/file_fates.py",
    "skills/project-docs/test_file_fates.py",
    "skills/project-docs/update_runs.py",
    "skills/project-docs/test_update_runs.py",
    "skills/project-docs/source_versions.py",
    "skills/project-docs/source_updates.py",
    "skills/project-docs/update_command.py",
    "skills/project-docs/test_update_command.py",
    "skills/agentic-code-qa/SKILL.md",
    "skills/agentic-code-qa/contract.py",
    "skills/agentic-code-qa/test_contract.py",
    "skills/agentic-code-qa/next_step.py",
    "skills/agentic-code-qa/test_next_step.py",
    "skills/agentic-code-qa/repo_scan.py",
    "skills/agentic-code-qa/project_drift.py",
    "skills/agentic-code-qa/test_project_drift.py",
    "skills/agentic-code-qa/test_repo_scan.py",
    "skills/agentic-code-qa/references/risk-areas.md",
    "skills/agentic-code-qa/references/sources.md",
    "skills/agentic-code-qa/references/tool-catalog.md",
    "skills/agentic-code-qa/references/testing-playbook.md",
    "skills/version-control-workflows/SKILL.md",
    "skills/version-control-workflows/commit_guard.py",
    "skills/version-control-workflows/test_commit_guard.py",
    "skills/version-control-workflows/hosted_ci.py",
    "skills/version-control-workflows/test_hosted_ci.py",
    "skills/delivery-pipeline/SKILL.md",
    "skills/delivery-pipeline/supply_chain.py",
    "skills/delivery-pipeline/test_supply_chain.py",
    "skills/delivery-pipeline/pipeline.py",
    "skills/delivery-pipeline/test_pipeline.py",
    "skills/delivery-pipeline/EVIDENCE.md",
    "skills/answer-first/SKILL.md",
    "skills/answer-first/pyproject.toml",
    "skills/answer-first/src/answer_first/__init__.py",
    "skills/answer-first/src/answer_first/gate.py",
    "skills/answer-first/src/answer_first/test_gate.py",
    "skills/answer-first/src/answer_first/repeats.py",
    "skills/answer-first/src/answer_first/test_repeats.py",
    "skills/code-navigation/SKILL.md",
    "skills/code-navigation/start_serena.py",
    "skills/code-navigation/test_start_serena.py",
    "skills/ui-testing/SKILL.md",
    "skills/ui-testing/terminal.py",
    "skills/ui-testing/test_terminal.py",
    "skills/ui-testing/browser.py",
    "skills/ui-testing/test_browser.py",
)
MAX_FILE = 16 * 1024 * 1024
MAX_TOTAL = 64 * 1024 * 1024
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOATIME


class SetupError(Exception):
    """A safe refusal or recoverable setup failure."""


def _where(fd, name=None):
    """Full path of an open folder, or of a name in it, for a message."""
    try:
        folder = os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        folder = "?"
    return folder if name is None else os.path.join(folder, name)


def _process_gone(pid):
    """Tell whether no process has this number; when in doubt, one has it."""
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        pass
    return False


def _check_not_repo(fd):
    try:
        os.stat(".git", dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise SetupError(
        "target is inside a Git worktree; repository-level installation is blocked"
    )


def _writable_by_others(fd, info):
    if version.writable_by_others(info.st_mode, info.st_gid):
        return True
    # With an ACL, the group bits show the most that any named user may do.
    return bool(info.st_mode & 0o020) and "system.posix_acl_access" in os.listxattr(fd)


def _check_ancestor(fd):
    info = os.fstat(fd)
    if info.st_uid not in (0, os.geteuid()):
        raise SetupError(f"{_where(fd)}: untrusted owner on target ancestor")
    if _writable_by_others(fd, info) and not info.st_mode & stat.S_ISVTX:
        raise SetupError(f"{_where(fd)}: unsafe writable target ancestor")


def _check_attributes(fd):
    try:
        attrs = version.attributes(fd)
    except OSError as exc:
        raise SetupError("cannot inspect extended attributes") from exc
    if attrs:
        raise SetupError("extended attributes or ACLs are not supported")


def _mount_id(fd):
    """Read the Linux mount ID for an open descriptor, or fail closed."""
    try:
        with open(f"/proc/self/fdinfo/{fd}", "rb") as info:
            data = info.read(65537)
        if len(data) > 65536:
            raise ValueError("oversized fdinfo")
        entries = [
            line.split(b":", 1)[1].strip()
            for line in data.splitlines()
            if line.startswith(b"mnt_id:")
        ]
        if len(entries) != 1 or not entries[0].isdigit():
            raise ValueError("missing or invalid mount ID")
        mount_id = int(entries[0])
        if mount_id <= 0:
            raise ValueError("invalid mount ID")
        return mount_id
    except (OSError, ValueError) as exc:
        raise SetupError("cannot determine filesystem mount ID") from exc


def _check_mount(parent, child):
    if _mount_id(parent) != _mount_id(child):
        raise SetupError("filesystem mount boundary in checked path")


def _dir(parent, name, *, protected=True, reject_repo=False):
    return _open_dir(
        parent, name, protected=protected, reject_repo=reject_repo, check_mount=True
    )


def _check_dir(parent, name, expected_fd=None):
    fd = _dir(parent, name, reject_repo=True)
    try:
        if expected_fd is not None:
            expected = os.fstat(expected_fd)
            actual = os.fstat(fd)
            if (expected.st_dev, expected.st_ino) != (actual.st_dev, actual.st_ino):
                raise SetupError("directory changed while checking")
            _check_mount(expected_fd, fd)
    finally:
        os.close(fd)


def _open_dir(parent, name, *, protected, reject_repo, check_mount):
    try:
        fd = os.open(name, DIR_FLAGS, dir_fd=parent)
    except NotADirectoryError as exc:
        raise SetupError(
            f"{_where(parent, name)}: expected a folder, not a link or a file; "
            "put the folder itself there"
        ) from exc
    try:
        if check_mount:
            _check_mount(parent, fd)
        info = os.fstat(fd)
        if protected and (info.st_uid != os.geteuid() or _writable_by_others(fd, info)):
            raise SetupError("unsafe ownership or writable permissions on directory")
        if reject_repo:
            _check_not_repo(fd)
            _check_attributes(fd)
        return fd
    except SetupError as exc:
        os.close(fd)
        raise SetupError(f"{_where(parent, name)}: {exc}") from exc
    except BaseException:
        os.close(fd)
        raise


def _open_home(home, reject_repo=False):
    text = os.fspath(home)
    if not os.path.isabs(text) or any(p in (".", "..") for p in text.split("/")):
        raise SetupError("home must be an absolute path with no . or .. components")
    fd = os.open("/", DIR_FLAGS)
    try:
        if reject_repo:
            _check_ancestor(fd)
            _check_not_repo(fd)
            _check_attributes(fd)
        parts = [p for p in text.split("/") if p]
        for index, part in enumerate(parts):
            new = _open_dir(
                fd,
                part,
                protected=index == len(parts) - 1,
                reject_repo=reject_repo,
                check_mount=False,
            )
            os.close(fd)
            fd = new
            if reject_repo:
                _check_ancestor(fd)
        if not parts:
            raise SetupError("filesystem root is not a supported home")
        _mount_id(fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


def _config(home, create=False):
    h = _open_home(home, reject_repo=True)
    try:
        prime = _dir(h, ".prime", reject_repo=True)
        try:
            try:
                return _dir(prime, "agent", reject_repo=True), False
            except FileNotFoundError:
                if not create:
                    return None, False
                _check_home(home, h)
                _check_dir(h, ".prime", prime)
                _mount_id(prime)
                os.mkdir("agent", 0o700, dir_fd=prime)
                os.fsync(prime)
                _check_home(home, h)
                _check_dir(h, ".prime", prime)
                return _dir(prime, "agent", reject_repo=True), True
        finally:
            os.close(prime)
    finally:
        os.close(h)


def _check_home(home, expected_fd):
    actual_fd = _open_home(home, reject_repo=True)
    try:
        expected = os.fstat(expected_fd)
        actual = os.fstat(actual_fd)
        if (expected.st_dev, expected.st_ino) != (actual.st_dev, actual.st_ino):
            raise SetupError("selected home changed while checking")
        _check_mount(expected_fd, actual_fd)
    finally:
        os.close(actual_fd)


def _check_config(home, expected_fd):
    """Reopen the selected path and check that the held agent fd still matches."""
    actual_fd, _ = _config(home)
    if actual_fd is None:
        raise SetupError("selected agent directory changed while checking")
    try:
        expected = os.fstat(expected_fd)
        actual = os.fstat(actual_fd)
        if (expected.st_dev, expected.st_ino) != (actual.st_dev, actual.st_ino):
            raise SetupError("selected agent directory changed while checking")
        _check_mount(expected_fd, actual_fd)
    finally:
        os.close(actual_fd)


def _parent(root, relative, create=False):
    parts = relative.split("/")
    if any(not p or p in (".", "..") for p in parts):
        raise SetupError("invalid relative path")
    fd = os.dup(root)
    try:
        _mount_id(fd)
        for part in parts[:-1]:
            try:
                new = _dir(fd, part, reject_repo=True)
            except FileNotFoundError:
                if not create:
                    os.close(fd)
                    return None, parts[-1]
                _mount_id(fd)
                os.mkdir(part, 0o700, dir_fd=fd)
                os.fsync(fd)
                new = _dir(fd, part, reject_repo=True)
            os.close(fd)
            fd = new
        return fd, parts[-1]
    except BaseException:
        os.close(fd)
        raise


def _check_parent(root, relative, expected_fd):
    actual_fd, _ = _parent(root, relative)
    if actual_fd is None:
        raise SetupError("target parent changed while checking")
    try:
        expected = os.fstat(expected_fd)
        actual = os.fstat(actual_fd)
        if (expected.st_dev, expected.st_ino) != (actual.st_dev, actual.st_ino):
            raise SetupError("target parent changed while checking")
        _check_mount(expected_fd, actual_fd)
    finally:
        os.close(actual_fd)


def _listdir(fd):
    try:
        listing_fd = os.open(".", DIR_FLAGS | os.O_NOATIME, dir_fd=fd)
    except OSError as exc:
        raise SetupError("cannot list directory without updating atime") from exc
    try:
        _check_mount(fd, listing_fd)
        return os.listdir(listing_fd)
    finally:
        os.close(listing_fd)


def _read_fd(fd):
    info = os.fstat(fd)
    mount_id = _mount_id(fd)
    _check_file(info)
    _check_attributes(fd)
    if info.st_size > MAX_FILE:
        raise SetupError("file exceeds size limit")
    chunks = []
    remaining = MAX_FILE + 1
    while remaining:
        chunk = os.read(fd, min(65536, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    data = b"".join(chunks)
    if len(data) > MAX_FILE:
        raise SetupError("file exceeds size limit")
    after = os.fstat(fd)
    _check_file(after)
    _check_attributes(fd)
    # No atime: O_NOATIME keeps these reads from changing it, any other reader may.
    fields = (
        "st_mode",
        "st_uid",
        "st_gid",
        "st_nlink",
        "st_size",
        "st_mtime_ns",
        "st_ctime_ns",
        "st_dev",
        "st_ino",
    )
    if (
        any(getattr(info, field) != getattr(after, field) for field in fields)
        or len(data) != after.st_size
        or _mount_id(fd) != mount_id
    ):
        raise SetupError("file changed while reading")
    return (
        data,
        stat.S_IMODE(info.st_mode),
        info.st_gid,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_dev,
        info.st_ino,
        mount_id,
        info.st_uid,
        info.st_nlink,
        info.st_size,
        stat.S_IFMT(info.st_mode),
    )


def _check_file(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SetupError(
            "expected a regular file, not a link, a hard link or a folder; "
            "put the file itself there"
        )
    if info.st_uid != os.geteuid():
        raise SetupError("expected a file owned by the current user")
    if info.st_mode & 0o7000:
        raise SetupError("special file permission bits are not supported")


def _read(root, relative):
    parent, name = _parent(root, relative)
    if parent is None:
        return None
    try:
        try:
            before = os.stat(name, dir_fd=parent, follow_symlinks=False)
            _check_file(before)
            fd = os.open(name, FILE_FLAGS, dir_fd=parent)
        except FileNotFoundError:
            return None
        try:
            after = os.fstat(fd)
            if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
                raise SetupError("file changed while opening")
            _check_mount(parent, fd)
            return _read_fd(fd)
        finally:
            os.close(fd)
    except (SetupError, OSError) as exc:
        raise SetupError(f"{_where(parent, name)}: {exc}") from exc
    finally:
        os.close(parent)


def _read_target(root, relative):
    item = _read(root, relative)
    if item is not None and version.writable_by_others(item[1], item[2]):
        raise SetupError(
            f"{_where(root, relative)}: "
            "selected target file is writable by group or others"
        )
    return item


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _json(data):
    def reject_constant(_):
        raise ValueError("invalid constant")

    return json.loads(
        data, object_pairs_hook=_unique_pairs, parse_constant=reject_constant
    )


def _validate_harness(root):
    """Check the known 0.10.10 state shapes without printing or changing data."""
    if "RLM_GLOBAL_HARNESS_STATE_DIR" in os.environ:
        raise SetupError(
            "redirected harness state is outside target scope; validation blocked"
        )
    item = _read(root, "harness/harness_state.json") if root is not None else None
    if item is None:
        return "state not present; harness installation blocked"
    try:
        state = _json(item[0])
        if type(state) is not dict:
            raise ValueError()
        if set(state) - {"schema", "entries", "refinements"}:
            raise ValueError()
        if "schema" in state and (
            type(state["schema"]) is not int or state["schema"] != 1
        ):
            raise ValueError()
        entries = state.get("entries", {})
        if type(entries) is not dict or any(
            k not in ("prompt", "memory", "skill", "subagent", "factory")
            for k in entries
        ):
            raise ValueError()
        for kind, entry_map in entries.items():
            if type(entry_map) is not dict:
                raise ValueError()
            for key, entry in entry_map.items():
                if type(key) is not str or type(entry) is not dict:
                    raise ValueError()
                if (
                    type(entry.get("title")) is not str
                    or type(entry.get("content")) is not str
                ):
                    raise ValueError()
                allowed = {
                    "id",
                    "kind",
                    "title",
                    "content",
                    "path",
                    "scope",
                    "reference",
                    "arguments",
                    "metadata",
                    "source",
                    "created_at",
                    "updated_at",
                    "version",
                }
                if set(entry) - allowed:
                    raise ValueError()
                if "id" in entry and (
                    type(entry["id"]) is not str or entry["id"] != key
                ):
                    raise ValueError()
                if "kind" in entry and entry["kind"] != kind:
                    raise ValueError()
                if any(
                    k in entry and type(entry[k]) is not str
                    for k in ("path", "scope", "source", "created_at", "updated_at")
                ):
                    raise ValueError()
                if "scope" in entry and entry["scope"] not in ("local", "global"):
                    raise ValueError()
                if "version" in entry and (
                    type(entry["version"]) is not int or entry["version"] < 1
                ):
                    raise ValueError()
                if any(
                    k in entry and type(entry[k]) is not dict
                    for k in ("reference", "arguments", "metadata")
                ):
                    raise ValueError()
        refinements = state.get("refinements", [])
        if type(refinements) is not list:
            raise ValueError()
        for entry in refinements:
            if (
                type(entry) is not dict
                or type(entry.get("id")) is not str
                or type(entry.get("trigger")) is not str
                or type(entry.get("changes")) is not list
                or any(type(change) is not str for change in entry["changes"])
                or set(entry)
                - {"id", "trigger", "changes", "evidence", "outcome", "created_at"}
                or any(
                    k in entry and type(entry[k]) is not str
                    for k in ("evidence", "outcome", "created_at")
                )
            ):
                raise ValueError()
        return "existing state shape validated; harness installation blocked"
    except (ValueError, TypeError, KeyError) as exc:
        raise SetupError(
            "~/.prime/agent/harness/harness_state.json is damaged, or a newer version "
            "wrote it; nothing was installed. Move it away, or start Prime Agent once to "
            "see whether it can read it, then run setup again"
        ) from exc


def _load_payload(payload):
    try:
        return _load_payload_files(payload)
    except SetupError as exc:
        raise SetupError(f"payload validation failed: {exc}") from exc


def _open_payload_package(payload):
    """Open the source package only after both descendant mount checks."""
    payload = os.path.abspath(os.fspath(payload))
    if os.path.basename(payload) != "files":
        raise SetupError("payload must be the manifest's files directory")
    package_path = os.path.dirname(payload)
    package_name = os.path.basename(package_path)
    if not package_name:
        raise SetupError("payload package must be below a trusted source directory")
    source = _open_home(os.path.dirname(package_path))
    try:
        package = _dir(source, package_name)
        try:
            files = _dir(package, "files")
            os.close(files)
            return package
        except BaseException:
            os.close(package)
            raise
    finally:
        os.close(source)


def _load_payload_files(payload):
    package = _open_payload_package(payload)
    try:
        manifest_item = _read(package, "manifest.json")
        if manifest_item is None:
            raise SetupError("payload manifest missing")
        try:
            manifest = _json(manifest_item[0])
            if (
                type(manifest) is not dict
                or manifest.get("format") != "portable-payload-manifest-v1"
                or manifest.get("digest") != "sha256"
                or type(manifest.get("source_files")) is not list
            ):
                raise ValueError()
            expected = {}
            for entry in manifest["source_files"]:
                if (
                    type(entry) is not dict
                    or type(entry.get("path")) is not str
                    or entry.get("role") != "source"
                ):
                    raise ValueError()
                path = entry["path"]
                digest = entry.get("sha256")
                if (
                    path in expected
                    or type(digest) is not str
                    or len(digest) != 64
                    or any(c not in "0123456789abcdef" for c in digest)
                ):
                    raise ValueError()
                expected[path] = digest
            if set(expected) != {"files/" + path for path in PAYLOAD_FILES}:
                raise ValueError()
        except (ValueError, TypeError) as exc:
            raise SetupError("invalid payload manifest") from exc
        root = _dir(package, "files")
        try:
            result = {}
            for path in PAYLOAD_FILES:
                item = _read(root, path)
                if item is None:
                    raise SetupError(f"missing payload file: {path}")
                if _digest(item[0]) != expected["files/" + path]:
                    raise SetupError(f"payload digest mismatch: {path}")
                result[path] = item[0]
            if sum(map(len, result.values())) > MAX_TOTAL:
                raise SetupError("payload exceeds total size limit")
            return result
        finally:
            os.close(root)
    finally:
        os.close(package)


def _missing_dirs(root, paths):
    candidates = sorted(
        {
            "/".join(p.split("/")[:i])
            for p in paths
            for i in range(1, len(p.split("/")))
        },
        key=lambda p: (p.count("/"), p),
    )
    result = []
    for path in candidates:
        parent, name = _parent(root, path)
        if parent is None:
            result.append(path)
            continue
        try:
            try:
                child = _dir(parent, name, reject_repo=True)
            except FileNotFoundError:
                result.append(path)
            else:
                os.close(child)
        finally:
            os.close(parent)
    return result


def _write_file(parent, name, data, mode=0o600):
    _mount_id(parent)
    fd = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        mode,
        dir_fd=parent,
    )
    try:
        _check_mount(parent, fd)
        _check_file(os.fstat(fd))
        _check_attributes(fd)
        view = memoryview(data)
        while view:
            count = os.write(fd, view)
            if not count:
                raise SetupError("short write")
            view = view[count:]
        os.fchmod(fd, mode)
        _check_mount(parent, fd)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.fsync(parent)
