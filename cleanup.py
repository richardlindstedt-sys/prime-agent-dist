#!/usr/bin/env -S python3 -I -B
"""Remove saved Prime Agent 0.10.10 sessions whose project folder was deleted.

A session goes together with its subagent transcripts, artifacts, usage records
and caches. Other leftovers go too: subagent folders whose session was deleted,
documentation copies and Serena's data of deleted projects, temporary folders of
interrupted runs and superseded tool versions.
Sessions stay when their folder exists or may only be unmounted, and when they
hold saved improvements, unfinished work or data this version does not know.
With --yes, Prime Agent must be stopped. When all its sessions are idle, or were
left open by a restart, the cleaner names them and offers to close them.
"""

import argparse
import ast
import contextlib
import datetime
import fcntl
import functools
import glob
import grp
import hashlib
import json
import os
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
import uuid
import warnings


VERSION = b"0.10.10"
MAX_TRANSCRIPT = 256 * 1024 * 1024
MAX_RECORDS = 1_000_000
MAX_HEADER = 1024 * 1024
MAX_SHELL_STATE = 1024 * 1024
UUID7 = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z"
)
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
CACHES = (".info-cache.json", ".window-cache.json")
RECORD_TYPES = {
    "message",
    "tool_started",
    "tool_progress",
    "thinking_level_change",
    "service_tier_change",
    "model_change",
    "compaction",
    "branch_summary",
    "custom",
    "custom_message",
    "child_usage_attributed",
    "label",
    "session_info",
    "session_state",
    "git_state",
}
MESSAGE_ROLES = {
    "user",
    "assistant",
    "toolResult",
    "bashExecution",
    "custom",
    "branchSummary",
    "compactionSummary",
}
# Files that Prime Agent itself writes below session-artifacts/<session>.
ARTIFACT_DIR = re.compile(
    r"session-artifacts|sub-[0-9a-f]+|harness|factory-runs|checkpoints"
    r"|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
)
ARTIFACT_FILE = re.compile(
    r"inbox\.jsonl|semantic-edges\.jsonl|kernel-stderr\.log(?:\.old)?|kernel-state\.json"
    r"|kernel-state\.dill(?:\.\w+\.tmp)?|swarm-board\.json(?:\.flock)?"
    r"|rlm-subagent\.json|factory-outputs\.json|retired\.jsonl|[0-9a-f]{32}\.json"
    r"|scheduled-jobs\.json|harness_state\.json"
    r"|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    r"(?:\.jsonl|\.info-cache\.json|\.window-cache\.json)"
)
WORKER_LEFTOVER = re.compile(
    r"supervisor-config|[\w-]+\.orphans\.jsonl|[\w-]+\.tmp-[0-9]+"
)
# A drive or share below one of these can disappear together with its mount point.
REMOVABLE = ("/mnt", "/media", "/run", "/net", "/misc")
# WSL mounts Windows here. Other letters can belong to changing USB drives.
WINDOWS_DRIVE = "/mnt/c"
WINDOWS_TYPES = ("9p", "drvfs", "virtiofs")
# A transcript that changed this long after its last record was copied here.
COPY_SLACK = 300

PRESENT = "project folder still exists"
IN_REPO = "its Git repository still exists, maybe on another branch"
COPIED = "was copied or restored from another place"
UNMOUNTED = "project folder may be on a drive that is not mounted"
DELETED = "project folder was deleted"
ELSEWHERE = "project folder may be on another computer that shares this home folder"
IMPROVED = "holds saved improvements"
UNFINISHED = "holds unfinished work"
IN_USE = "still open in Prime Agent"
SHELL = "has a saved background shell"
CHANGED = "changed during the cleaning"
UNKNOWN = "holds data this cleaner does not recognize"

RUNNING = (
    "Prime Agent is still running. Finish your work, stop it with "
    '"prime-agent shutdown", then try again'
)
NO_ANSWER = (
    "Prime Agent may still run, here, in a container or on a computer that shares "
    "this home folder, but does not answer. If it runs nowhere, close it with "
    '"prime-agent shutdown --force", then try again'
)
ANOTHER = (
    "another Prime Agent may still run, for example with a different TMPDIR, in a "
    "container or on another computer. Stop it there, then try again"
)
LEFT_ELSEWHERE = (
    "a Prime Agent with another TMPDIR ended without closing its sessions. Close them "
    "with: PRIME_AGENT_DAEMON_SOCKET={} prime-agent shutdown --force"
)
LEFT_OPEN = (
    "Prime Agent ended without closing its sessions. Close them with "
    '"prime-agent shutdown --force", then try again'
)
INTERRUPTED = (
    "Prime Agent ended in the middle of work. Start it to continue, or give that "
    'work up with "prime-agent shutdown --force", then try again'
)
NO_STATUS = 'could not check whether Prime Agent is running; try "prime-agent status"'
DECLINED = "its sessions were left open, so nothing was deleted"
NOT_STOPPED = 'Prime Agent did not stop; look at "prime-agent status"'
# What `prime-agent sessions` reports for a session that nobody uses and that has
# nothing left to do. A missing or different value counts as active.
IDLE = {
    "lifecycle": "live",
    "activity": "idle",
    "isSessionActive": False,
    "hasRegisteredCronJob": False,
    "isStreaming": False,
    "isCompacting": False,
    "isQuotaParked": False,
    "isBashRunning": False,
    "isRunningTools": False,
    "hasRunningSubagents": False,
    "hasBackgroundWakeWork": False,
    "attachedClients": 0,
    "unfinishedActionCount": 0,
    "pendingBackgroundCompletions": 0,
}


# Another computer may use a home on any other file system, such as nfs4 or lustre.
# Its processes and its local project folders are not visible here.
LOCAL = {"bcachefs", "btrfs", "ecryptfs", "ext2", "ext3", "ext4", "f2fs", "jfs"}
LOCAL |= {"overlay", "reiserfs", "tmpfs", "xfs", "zfs"}


DAY = 86400
SUBAGENT_DIR = re.compile(r"sub-[0-9a-f]+")
# The agent keeps a copy of each Git documentation source, see project-docs.
DOCS_COPY = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
DOCS_SHARED = "source is in the list for all projects"
DOCS_USED = "a project that used it may still exist"
DOCS_NEW = "does not name its project, but is newer than 90 days"
# What Python's tempfile makes for setup.sh, the programs in scripts and the skills.
TEMPORARY = re.compile(
    r"(?:prime-(?:agent-setup|agent-serena|agent-uv|agent-npm|agent-web"
    r"|agent-verify-powershell|check(?:-fixtures)?|ci|contract|kernel|library|mirror"
    r"|next|offline-python|pipeline|qa-bootstrap|supply-chain|tree|trial|ui)"
    r"-[a-z0-9_]{8}"
    r"|prime-release[.-][A-Za-z0-9_]{8}"  # tempfile and mktemp -d
    r"|\.prime-(?:qa|security)-stage-[a-z0-9_]{8})"
)
# A folder gets this name right before the cleaner deletes it.
DELETING = ".prime-deleting-"
PROGRESS = None  # the file of --progress
# What a killed offline kernel step left, with its process number.
KERNEL_TEMPORARY = re.compile(
    r"kernel-venv\.(?:candidate|old)-setup-([0-9]{1,7})"
    r"|\.cpython-[0-9.]+-linux-\w+-gnu\.([0-9]{1,7})\.(?:new|old)"
)
LOCKED = "a running program uses it"
# Folders that programs use directly, whatever TMPDIR says.
SYSTEM_TEMPORARY = ("/tmp", "/var/tmp")  # noqa: S108 - only owned folders in them are touched
TOOLS = (
    (
        re.compile(r"(cpython-\d+\.\d+)-ruff-.+"),
        ".prime-qa-managed",
        b"prime-qa-v1\n",
    ),
    (
        re.compile(r"(security)-go.+"),
        ".prime-security-managed",
        b"prime-security-source-build-v1\n",
    ),
)
CI_TOOL = re.compile(r"(?:node|powershell)-.+")
CI_RECORD = ".prime-agent-ci-tools.json"
SUPPLY_TOOL = re.compile(r"([a-z][a-z0-9_-]*)-(\d+(?:\.\d+)+)")
OLD_INSTALL = re.compile(r"prime-agent\.old\.\d+")
GENERATIONS = ".prime-agent-install-generations"
STAGE_DIR = re.compile(r"\.prime-setup-stage-[0-9a-f]{32}")
STAGE_FILE = re.compile(r"\.prime-setup-[0-9a-f]{32}\.tmp")
DOCKER_LABEL = "com.docker.compose.project"
DOCKER_PREFIX = "prime-pipeline-"
DOCKER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")
# The record goes last: without it, the others could not be recognized.
SHELL_FILES = ("rc", "out", "json")
SERENA_LOGS = re.compile(r"\d{4}-\d\d-\d\d")  # a folder for each day
SERENA_FILES = {"project.yml", "project.local.yml", "left-out.json", "trusted", "own"}


class Unsafe(Exception):
    """An input or filesystem state cannot be safely handled."""


class NotStopped(Unsafe):
    """Prime Agent is, or may be, still needed."""


INPUT_ERRORS = (Unsafe, OSError, ValueError, AttributeError, TypeError, RecursionError)


def canonical(path):
    return (
        isinstance(path, str)
        and path.startswith("/")
        and "\x00" not in path
        and (
            path == "/"
            or all(part not in ("", ".", "..") for part in path[1:].split("/"))
        )
    )


@functools.cache
def private_group(gid):
    """Tell whether only this user is in a group, as with Ubuntu's own groups."""
    try:
        user, group = pwd.getpwuid(os.geteuid()), grp.getgrgid(gid)
    except KeyError:
        return False
    return (
        group.gr_name == user.pw_name
        and set(group.gr_mem) <= {user.pw_name}
        and all(
            item.pw_uid == user.pw_uid for item in pwd.getpwall() if item.pw_gid == gid
        )
    )


def exposed(info, fd=None):
    """Tell whether another user may write to this file or directory."""
    if info.st_mode & 0o002:
        return True
    if not info.st_mode & 0o020:
        return False
    # With an ACL, the group bits show the most that any named user may do.
    return not private_group(info.st_gid) or (
        fd is not None and "system.posix_acl_access" in os.listxattr(fd)
    )


def normalize_root(path):
    if not isinstance(path, str) or not path.startswith("/") or "\x00" in path:
        raise Unsafe("path must be absolute")
    parts = [part for part in path.split("/") if part]
    if any(part in (".", "..") for part in parts):
        raise Unsafe("dot path components are unsupported")
    return "/" + "/".join(parts)


def open_absolute(path, *, final_directory=True):
    """Open an absolute path without following symlinks, validating ancestors."""
    if not canonical(path) or path == "/":
        raise Unsafe("path must be a normalized absolute non-root path")
    fd = os.open("/", DIR_FLAGS)
    try:
        parts = path[1:].split("/")
        protected_tail = 3 if final_directory and path.endswith("/.prime/agent") else 1
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            flags = DIR_FLAGS if not last or final_directory else FILE_FLAGS
            child = os.open(part, flags, dir_fd=fd)
            try:
                info = os.fstat(child)
                if info.st_uid not in (0, os.geteuid()):
                    raise Unsafe("untrusted path owner")
                if stat.S_ISDIR(info.st_mode):
                    protected = final_directory and index >= len(parts) - protected_tail
                    if protected and info.st_uid != os.geteuid():
                        raise Unsafe("unowned target directory")
                    if exposed(info, child) and not (
                        not protected
                        and info.st_mode & stat.S_ISVTX
                        and (
                            final_directory
                            or (part == "tmp" and index == 0 and info.st_uid == 0)
                        )
                    ):
                        raise Unsafe("writable path directory")
                elif not last or final_directory:
                    raise Unsafe("path component is not a directory")
            except BaseException:
                os.close(child)
                raise
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def owned_dir(parent, name):
    """Open a private owned child directory, or return None when absent."""
    try:
        fd = os.open(name, DIR_FLAGS | os.O_NOATIME, dir_fd=parent)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or exposed(info, fd):
            raise Unsafe("unsafe state directory")
        return fd
    except BaseException:
        os.close(fd)
        raise


def owned_file(parent, name, limit):
    fd = os.open(name, FILE_FLAGS | os.O_NOATIME, dir_fd=parent)
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.geteuid()
            or before.st_nlink != 1
            or exposed(before)
        ):
            raise Unsafe("unsafe state file")
        if before.st_size > limit:
            raise Unsafe("state file exceeds limit")
        chunks = []
        remaining = limit + 1
        while remaining:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        after = os.fstat(fd)
        if len(data) > limit or identity(before) != identity(after):
            raise Unsafe("state file changed while reading")
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if identity(after) != identity(named):
            raise Unsafe("state file changed while reading")
        return data, after
    finally:
        os.close(fd)


def identity(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def mounts():
    """Map each mount ID to its mount point and filesystem type."""
    with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as f:
        rows = [line.split() for line in f]
    return {
        int(row[0]): (unescape(row[4]), row[row.index("-") + 1])
        for row in rows
        if "-" in row
    }


def is_shared(fd):
    """Tell whether another computer may use this agent directory too."""
    return mounts().get(mount_id(fd), ("", ""))[1] not in LOCAL


def configured_mounts():
    """Map mount points in fstab to whether the same drive is always there."""
    try:
        with open("/etc/fstab", encoding="utf-8", errors="surrogateescape") as f:
            rows = [line.split() for line in f if not line.lstrip().startswith("#")]
    except FileNotFoundError:
        return {}
    return {
        unescape(row[1]).rstrip("/") or "/": {"noauto", "user", "users"}.isdisjoint(
            row[3].split(",") if len(row) > 3 else ()
        )
        for row in rows
        if len(row) > 1 and row[1][0] == "/"
    }


def unescape(field):
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), field)


def inside(path, directory):
    return path == directory or path.startswith(directory.rstrip("/") + "/")


def is_repository(fd):
    try:
        os.stat(".git", dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError:
        pass  # cannot tell, so keep the history
    return True


def folder_state(path, since, shared_mount=None):
    """Say whether a project folder is present, deleted, or maybe just unmounted.

    Deleting, moving or renaming a folder updates its parent's modification time.
    An absent mount does not: it only uncovers the older directory below it.
    With a shared home, only folders on the same share are the same everywhere.
    """
    if not canonical(path) or path == "/":
        return PRESENT
    # A home folder kept in Git says nothing about the projects in it.
    home = os.environ.get("HOME", "").rstrip("/")
    reached, in_repo = "", False
    fd = os.open("/", DIR_FLAGS)
    try:
        for index, part in enumerate(path[1:].split("/")):
            try:
                child = os.open(
                    part, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd
                )
            except FileNotFoundError:
                break
            except OSError:
                return PRESENT
            os.close(fd)
            fd = child
            reached += "/" + part
            if not stat.S_ISDIR(os.fstat(fd).st_mode):
                return PRESENT
            if not inside(home, reached) and is_repository(fd):
                in_repo = True
        else:
            return PRESENT
        if in_repo:
            return IN_REPO
        table = mounts()
        point, kind = table.get(mount_id(fd), ("/", "autofs"))
        mounted = {item[0] for item in table.values()}
        configured = configured_mounts()
        # Only a drive that belongs at this place shows that the folder is gone.
        # Another drive, the area itself or the system drive says nothing about it.
        fixed = any(point != area and inside(point, area) for area in REMOVABLE) and (
            configured.get(point, False)
            or (point == WINDOWS_DRIVE and kind in WINDOWS_TYPES)
        )
        if (
            kind == "autofs"
            or index == 0  # a missing top-level folder is usually a mount point
            or (any(inside(path, area) for area in REMOVABLE) and not fixed)
            or any(inside(path, item) and item not in mounted for item in configured)
            or os.fstat(fd).st_mtime < since
        ):
            return UNMOUNTED
        if shared_mount is not None and mount_id(fd) != shared_mount:
            return ELSEWHERE
        return DELETED
    finally:
        os.close(fd)


def json_object(raw):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("duplicate key")
            obj[key] = value
        return obj

    value = json.loads(
        raw,
        object_pairs_hook=unique,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError("non-finite value")),
    )
    if not isinstance(value, dict):
        raise ValueError("expected object")
    return value


def session_header(line, session_id):
    """Return the header of a supported top-level session, otherwise None."""
    try:
        header = json_object(line.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        return None
    if (
        header.get("type") != "session"
        or type(header.get("version")) is not int
        or header["version"] != 3
        or header.get("id") != session_id
        or timestamp(header.get("timestamp")) is None
        or not canonical(header.get("cwd"))
        or (header.get("rlmDepth") is not None and not uint(header["rlmDepth"]))
    ):
        return None
    return header


def transcript_block(data):
    """Return why a transcript must be kept, or None when it may be deleted."""
    if not data.endswith(b"\n"):
        return UNKNOWN
    lines = data.splitlines()
    if len(lines) > MAX_RECORDS:
        return UNKNOWN
    seen = set()
    goal = None
    improved = False
    try:
        for line in lines[1:]:
            record = json_object(line.decode("utf-8"))
            record_id, parent = record.get("id"), record.get("parentId")
            if (
                record.get("type") not in RECORD_TYPES
                or not isinstance(record_id, str)
                or not record_id
                or record_id in seen
                or (parent is not None and parent not in seen)
                or timestamp(record.get("timestamp")) is None
            ):
                return UNKNOWN
            seen.add(record_id)
            custom = record.get("customType")
            if record["type"] == "message":
                message = record.get("message")
                if (
                    not isinstance(message, dict)
                    or message.get("role") not in MESSAGE_ROLES
                    or not uint(message.get("timestamp"))
                ):
                    return UNKNOWN
                improved = improved or has_improvement_call(message)
            elif record["type"] in ("custom", "custom_message"):
                if not isinstance(custom, str):
                    return UNKNOWN
                if custom == "thread_goal_state":
                    state = record.get("data")
                    if not isinstance(state, dict):
                        return UNKNOWN
                    goal = state.get("status")
                elif custom == "prime-agent.refinement":
                    improved = True
                elif custom.startswith("refinement_"):
                    details = record.get("details")
                    improved = improved or (
                        details is None
                        # Global edits are in the shared harness, which stays.
                        or (bool(details["edits"]) and details.get("scope") != "global")
                    )
    except (UnicodeError, ValueError, KeyError, TypeError, RecursionError):
        return UNKNOWN
    if improved:
        return IMPROVED
    if goal in (None, "idle", "complete"):
        return None
    return UNFINISHED


def was_copied(data, info):
    """Tell whether the file is newer here than its last record.

    On another computer, or after a restore, the projects may just not be back.
    """
    last = timestamp(json_object(data.splitlines()[-1].decode("utf-8"))["timestamp"])
    return info.st_ctime > last + COPY_SLACK


def timestamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def uint(value):
    return type(value) is int and 0 <= value <= 2**64 - 1


IMPROVEMENT_CALL = re.compile(
    r"\b(?:refine\s*\.\s*run|rlm\s*\.\s*harness\s*\.\s*(?:(?:create|update|delete)_[A-Za-z_]+|record_refinement))\b"
)


LOOKUP = re.compile(r"help|inspect\.(?:signature|getsource|getsourcefile|getdoc)")


def improves_session(code):
    """Tell whether code may save an improvement that only this session holds.

    Calls with `global_=True` write to the shared harness, which stays. Lookups,
    strings and comments only mention calls. Whatever code in strings saved for
    this session is found in its harness_state.json.
    """
    if not IMPROVEMENT_CALL.search(code):
        return False
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(code)
        for node in ast.walk(tree):
            if type(node) is ast.Constant and isinstance(node.value, (str, bytes)):
                node.value = type(node.value)()
        found = len(IMPROVEMENT_CALL.findall(ast.unparse(tree)))
        calls = [node for node in ast.walk(tree) if type(node) is ast.Call]
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return True
    harmless = sum(
        IMPROVEMENT_CALL.fullmatch(ast.unparse(call.func)) is not None
        and any(
            item.arg == "global_"
            and isinstance(item.value, ast.Constant)
            and item.value.value is True
            for item in call.keywords
        )
        for call in calls
    ) + sum(
        IMPROVEMENT_CALL.fullmatch(ast.unparse(item)) is not None
        for call in calls
        if LOOKUP.fullmatch(ast.unparse(call.func))
        for item in call.args
    )
    return found > harmless


def has_improvement_call(message):
    """Find tool calls that can change saved improvements; ignore plain text."""

    def search(value):
        if isinstance(value, str):
            try:
                nested = json.loads(value)
            except (ValueError, RecursionError):
                nested = None
            if isinstance(nested, (dict, list)):
                return search(nested)
            return improves_session(value)
        if isinstance(value, dict):
            return any(search(key) or search(item) for key, item in value.items())
        return isinstance(value, list) and any(search(item) for item in value)

    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(block, dict)
        and block.get("type") == "toolCall"
        and (
            search(block.get("arguments")) or search(str(block.get("name", "")) + "()")
        )
        for block in content
    )


def process_alive(record):
    """Tell whether the process that wrote a record may still run.

    In a container it has another ID here, but the same start time. From inside a
    container, only a restart of the computer shows that it is gone.
    """
    started = record["processStartId"].removeprefix("proc:")
    created = timestamp(record["createdAt"])
    if not started.isdecimal() or created is None:
        raise ValueError("unrecognized process")
    for name in os.listdir("/proc"):
        try:
            if name.isdecimal() and process_start(name) == started.encode():
                return True
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue  # it ended, or it belongs to somebody else
    return not sees_all_processes() and created >= boot_time()


def process_start(pid):
    with open(f"/proc/{pid}/stat", "rb") as stream:
        return stream.read().rpartition(b")")[2].split()[19]


def sees_all_processes():
    # The kernel gives the first PID namespace this fixed number.
    return os.readlink("/proc/self/ns/pid") == "pid:[4026531836]"


def boot_time():
    with open("/proc/stat", encoding="ascii") as stream:
        return next(int(line.split()[1]) for line in stream if line.startswith("btime"))


def leases_clear(root, session_path):
    """Allow only a lease whose owner is gone, as after a crash or restart."""
    fd = owned_dir(root, "session-leases")
    if fd is None:
        return True
    try:
        key = hashlib.sha256(session_path.encode("utf-8")).hexdigest() + ".lock"
        names = os.listdir(fd)
        if any(name.startswith(key + ".") for name in names):
            return False
        if key not in names:
            return True
        if is_shared(root):
            return False
        lease = owned_dir(fd, key)
        if lease is None:
            return False
        try:
            owner, _ = owned_file(lease, "owner.json", MAX_HEADER)
            return os.listdir(lease) == ["owner.json"] and not process_alive(
                json_object(owner.decode("utf-8"))
            )
        finally:
            os.close(lease)
    finally:
        os.close(fd)


def recovery_clear(root):
    """Allow only leftovers that hold no queued work. Never read them."""
    fd = owned_dir(root, "daemon-workers")
    if fd is None:
        return True
    try:
        expected_mount = mount_id(root)
        if mount_id(fd) != expected_mount:
            return False
        for name in os.listdir(fd):
            if not re.fullmatch(r"[0-9a-f]{12}", name):
                return False
            child = owned_dir(fd, name)
            if child is None:
                return False
            try:
                if mount_id(child) != expected_mount:
                    return False
                for entry in os.listdir(child):
                    item = os.open(
                        entry, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=child
                    )
                    try:
                        info = os.fstat(item)
                        if (
                            not plain_file(info)
                            or mount_id(item) != expected_mount
                            or not (
                                WORKER_LEFTOVER.fullmatch(entry)
                                or (entry.endswith(".writer-lock") and not info.st_size)
                            )
                        ):
                            return False
                    finally:
                        os.close(item)
            finally:
                os.close(child)
        return True
    finally:
        os.close(fd)


def plain_file(info):
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and info.st_nlink == 1
        and not exposed(info)
    )


def mount_id(fd):
    with open(f"/proc/self/fdinfo/{fd}", "rb") as stream:
        data = stream.read(65537)
    if len(data) > 65536:
        raise Unsafe("cannot identify mount")
    fields = [
        line.split(b":", 1)[1].strip()
        for line in data.splitlines()
        if line.startswith(b"mnt_id:")
    ]
    if len(fields) != 1 or not fields[0].isdigit() or int(fields[0]) == 0:
        raise Unsafe("cannot identify mount")
    return int(fields[0])


def pending_inbox(data):
    """Tell whether an inbox still holds a message that nobody read."""
    if not data.endswith(b"\n"):
        raise ValueError("incomplete inbox")
    pending = set()
    for line in data.splitlines():
        record = json_object(line.decode("utf-8"))
        if record.get("kind") == "message" and isinstance(record.get("id"), str):
            pending.add(record["id"])
        elif record.get("kind") == "removed" and isinstance(record.get("ids"), list):
            pending.difference_update(record["ids"])
        elif record.get("kind") != "counter" or not uint(record.get("nextId")):
            raise ValueError("unrecognized inbox")
    return bool(pending)


def saved_state(data):
    """Tell whether session-local harness state holds any improvement."""
    state = json_object(data.decode("utf-8"))
    entries = state.get("entries", {})
    return bool(state.get("refinements")) or any(entries.values())


def artifact_tree(parent, name, prefix, expected_mount, found, depth=0):
    """List one artifact directory; raise Unsafe for anything unexpected."""
    if depth > 12:
        raise Unsafe("artifact directory is too deep")
    fd = owned_dir(parent, name)
    if fd is None:
        return
    try:
        if mount_id(fd) != expected_mount:
            raise Unsafe("artifact directory is on another mount")
        for entry in sorted(os.listdir(fd)):
            info = os.stat(entry, dir_fd=fd, follow_symlinks=False)
            path = prefix + (entry,)
            if stat.S_ISDIR(info.st_mode):
                if not ARTIFACT_DIR.fullmatch(entry):
                    raise Unsafe("unrecognized artifact directory")
                artifact_tree(fd, entry, path, expected_mount, found, depth + 1)
            elif not plain_file(info) or not ARTIFACT_FILE.fullmatch(entry):
                raise Unsafe("unrecognized artifact file")
            else:
                found.append((path, identity(info)))
        found.append((prefix, identity(os.fstat(fd))))
    finally:
        os.close(fd)


def transcripts(found):
    """Return the paths of the subagent transcripts among the listed artifacts."""
    return [
        path
        for path, _ in found
        if path[-1].endswith(".jsonl") and UUID7.fullmatch(path[-1][:-6])
    ]


def artifact_family(root, session_id):
    """List a session's artifacts and those of its subagents, children first."""
    parent = owned_dir(root, "session-artifacts")
    if parent is None:
        return [], {session_id}, None
    try:
        expected_mount = mount_id(root)
        if mount_id(parent) != expected_mount:
            raise Unsafe("artifact directory is on another mount")
        found, members, queue, block = [], {session_id}, [session_id], None
        while queue:
            current = queue.pop()
            artifact_tree(parent, current, (current,), expected_mount, found)
            for path, _ in found:
                child = path[-1].removesuffix(".jsonl")
                if (
                    path[-1].endswith(".jsonl")
                    and UUID7.fullmatch(child)
                    and child not in members
                ):
                    members.add(child)
                    queue.append(child)
        for path, _ in found:
            if path[-1] == "scheduled-jobs.json":
                block = block or UNFINISHED
            elif path[-1] == "harness_state.json" or path == (
                session_id,
                "inbox.jsonl",
            ):
                fd = open_below(parent, path[:-1])
                try:
                    data, _ = owned_file(fd, path[-1], MAX_TRANSCRIPT)
                finally:
                    os.close(fd)
                if path[-1] == "inbox.jsonl":
                    if pending_inbox(data):
                        block = block or UNFINISHED
                elif saved_state(data):
                    block = IMPROVED
        return found, members, block
    finally:
        os.close(parent)


def open_below(parent, parts):
    fd = os.dup(parent)
    for part in parts:
        try:
            child = owned_dir(fd, part)
        finally:
            os.close(fd)
        if child is None:
            raise Unsafe("artifact directory disappeared")
        fd = child
    return fd


def remove_artifacts(root, found, counts):
    """Remove exactly the listed entries; stop at the first difference."""
    parent = owned_dir(root, "session-artifacts")
    if parent is None:
        if found:
            raise Unsafe("artifact directory disappeared")
        return
    try:
        for path, expected in found:
            fd = open_below(parent, path[:-1])
            try:
                info = os.stat(path[-1], dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    # Its own entries are gone by now; rmdir refuses new ones.
                    if identity(info)[:2] != expected[:2]:
                        raise Unsafe("artifact changed during cleanup")
                    os.rmdir(path[-1], dir_fd=fd)
                    counts["artifacts"] += len(path) == 1
                else:
                    if identity(info) != expected:
                        raise Unsafe("artifact changed during cleanup")
                    os.unlink(path[-1], dir_fd=fd)
                    counts["bytes"] += info.st_size
            finally:
                os.close(fd)
    finally:
        os.close(parent)


def shell_ended(root, state, names):
    """Tell whether a saved shell ended, also by a restart, and left no process."""
    before_restart = timestamp(state["startedAt"]) < boot_time()
    if state["id"] + ".rc" not in names and not before_restart:
        return False
    if is_shared(root) or not (sees_all_processes() or before_restart):
        return False
    try:
        os.killpg(state["pid"], 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


def shell_sessions(root):
    """Return the sessions of saved shells, and the ended shells by session."""
    # Shell metadata can contain secrets; its command is never shown.
    fd = owned_dir(root, "persistent-shells")
    if fd is None:
        return set(), {}
    try:
        names = set(os.listdir(fd))
        states = {name[:-5] for name in names if name.endswith(".json")}
        ids, ended = set(), {}
        for name in names:
            suffix = next(
                (part for part in (".json", ".out", ".rc") if name.endswith(part)), None
            )
            if suffix is None:
                raise Unsafe("unrecognized shell state")
            stem = name[: -len(suffix)]
            if not re.fullmatch(r"[0-9a-f]{32}", stem) or stem not in states:
                raise Unsafe("unrecognized shell state")
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_nlink != 1
                or exposed(info)
            ):
                raise Unsafe("unsafe shell state")
            if suffix == ".json":
                raw, _ = owned_file(fd, name, MAX_SHELL_STATE)
                state = json_object(raw.decode("utf-8"))
                session_id = state.get("sessionId")
                if (
                    set(state)
                    != {"id", "pid", "startId", "command", "startedAt", "sessionId"}
                    or state.get("id") != stem
                    or not uint(state.get("pid"))
                    or state["pid"] == 0
                    or not all(
                        isinstance(state.get(key), str) and state[key]
                        for key in ("startId", "command", "sessionId")
                    )
                    or timestamp(state.get("startedAt")) is None
                    or stem + ".out" not in names
                ):
                    raise Unsafe("unrecognized shell session")
                try:
                    session_id = str(uuid.UUID(session_id))
                except ValueError:
                    pass
                if shell_ended(root, state, names):
                    ended.setdefault(session_id, []).append(stem)
                else:
                    ids.add(session_id)
        return ids, ended
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise Unsafe("unrecognized shell state") from exc
    finally:
        os.close(fd)


def options_environment(root):
    home = normalize_root(os.environ.get("HOME", ""))
    if home == "/":
        raise Unsafe("HOME must be an absolute normalized non-root path")
    default = home + "/.prime/agent"
    tmp = normalize_root(os.environ.get("TMPDIR") or "/tmp")  # noqa: S108 - runtime default, not a created file
    socket = (
        "" if tmp == "/" else tmp
    ) + f"/prime-agent-rust-{os.getuid()}/daemon.sock"
    if "RLM_GLOBAL_HARNESS_STATE_DIR" in os.environ or "PI_PACKAGE_DIR" in os.environ:
        raise Unsafe("unsupported redirected runtime layout")
    if os.environ.get("RLM_HARNESS_STATE_DIR") or os.environ.get("RLM_SESSION_DIR"):
        raise Unsafe("unsupported redirected runtime layout")
    for key, expected in (
        ("PRIME_AGENT_CODING_AGENT_DIR", default),
        ("PRIME_AGENT_DAEMON_SOCKET", socket),
    ):
        value = os.environ.get(key, "")
        if value and normalize_root(value) != expected:
            raise Unsafe("unsupported redirected runtime layout")
    root = normalize_root(root)
    if root == "/":
        raise Unsafe("agent directory must be absolute and normalized")
    return root, home, default, tmp, socket


def attributes(fd):
    """Extended attributes, without the label that SELinux puts on every file."""
    return [name for name in os.listxattr(fd) if name != "security.selinux"]


def native_executable(path):
    path = normalize_root(path)
    if path == "/":
        raise Unsafe("prime-agent must be an absolute executable")
    fd = open_absolute(path, final_directory=False)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_mode & 0o7000
            or exposed(info)
            or not info.st_mode & 0o111
            or attributes(fd)
        ):
            raise Unsafe("unsafe prime-agent executable")
        prefix = os.read(fd, 16)
    finally:
        os.close(fd)
    if prefix.startswith(b"\x7fELF"):
        return path
    if prefix.startswith((b"#!/bin/sh\n", b"#!/bin/sh\r\n")):
        parent = os.path.dirname(os.path.dirname(path))
        native = parent + "/share/prime-agent/prime-agent"
        fd = open_absolute(native, final_directory=False)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_mode & 0o7000
                or exposed(info)
                or not info.st_mode & 0o111
                or attributes(fd)
                or not os.read(fd, 4) == b"\x7fELF"
            ):
                raise Unsafe("unsafe native prime-agent executable")
        finally:
            os.close(fd)
        return native
    raise Unsafe("unsupported prime-agent executable")


def shown(path):
    return path if path.isprintable() else ascii(path)


def idle_sessions(service, sessions):
    """Return (session ID, folder, last use) of each; refuse if any is active."""
    if (
        service["status"] != "current"
        or service["sessionCount"] != len(sessions)
        or any(
            session["sessionActions"]["queuedCount"] != 0
            or any(session[key] != value for key, value in IDLE.items())
            for session in sessions
        )
    ):
        raise NotStopped(RUNNING)
    return [
        (item["sessionId"], item["cwd"], item["lastActivityAt"]) for item in sessions
    ]


def workers_key(socket):
    return hashlib.sha256(socket.encode()).hexdigest()[:12]


def another_runs(agent, socket):
    """Tell whether a process of another service, or of none, holds a session.

    `prime-agent status` knows only the service of the current TMPDIR.
    """
    own, others, shared = other_records(agent, socket)
    return any(
        state["processStartId"] not in own and (shared or process_alive(state))
        for state in others
    )


def left_elsewhere(agent, socket):
    """Say how to close what the crash of a Prime Agent with another TMPDIR left."""
    for state in other_records(agent, socket)[1]:
        # Not its TMPDIR: with that, shutdown finds no service and leaves the files.
        place = state.get("supervisorSocketPath")
        if isinstance(place, str) and canonical(place):
            return LEFT_ELSEWHERE.format(shlex.quote(shown(place)))
    return None


def other_records(agent, socket):
    """Return this service's processes, the records of others, and is_shared."""
    own, others = set(), []
    root = open_absolute(agent)
    try:
        shared = is_shared(root)
        for top, record in (
            ("daemon-workers", r"[^/]+\.json"),
            ("session-leases", r"owner\.json"),
        ):
            parent = owned_dir(root, top)
            if parent is None:
                continue
            try:
                for name in os.listdir(parent):
                    fd = owned_dir(parent, name)
                    if fd is None:
                        continue
                    try:
                        for entry in filter(
                            re.compile(record).fullmatch, os.listdir(fd)
                        ):
                            data, _ = owned_file(fd, entry, MAX_HEADER)
                            state = json_object(data.decode("utf-8"))
                            if name == workers_key(socket):
                                own.add(state["processStartId"])
                            else:
                                others.append(state)
                    finally:
                        os.close(fd)
            finally:
                os.close(parent)
    finally:
        os.close(root)
    return own, others, shared


def abandoned_sessions(agent, socket):
    """Do the same for sessions that a crash or restart left open."""
    key = workers_key(socket)
    try:
        fd = open_absolute(f"{agent}/daemon-workers/{key}")
    except FileNotFoundError:
        return []
    try:
        names = os.listdir(fd)
        workers = {name[:-5] for name in names if name.endswith(".json")}
        if workers != {
            name[:-15] for name in names if name.endswith(".recovery.jsonl")
        }:
            raise NotStopped(INTERRUPTED)
        found = []
        for worker in sorted(workers):
            data, _ = owned_file(fd, worker + ".json", MAX_HEADER)
            state = json_object(data.decode("utf-8"))
            if process_alive(state) or is_shared(fd):
                raise NotStopped(NO_ANSWER)
            data, _ = owned_file(fd, worker + ".recovery.jsonl", MAX_TRANSCRIPT)
            last = last_use(data, state["sessionFile"])
            session_id = state["rootSessionId"]
            if not UUID7.fullmatch(session_id):
                raise ValueError("unrecognized session")
            # Only a running Prime Agent starts scheduled prompts.
            if os.path.lexists(
                f"{agent}/session-artifacts/{session_id}/scheduled-jobs.json"
            ):
                raise NotStopped(INTERRUPTED)
            found.append((session_id, state["createCommand"]["cwd"], last))
        return found
    finally:
        os.close(fd)


def last_use(journal, transcript):
    """Return when a session was last used; refuse if it still had work to do."""
    last = queue = None
    for line in journal.splitlines():
        record = json_object(line.decode("utf-8"))
        if record.get("type") == "queue_snapshot":
            queue = record
        else:
            last = record
    goal, answered = ending(transcript)
    if (
        last is None
        or goal == "active"
        # A session counts as busy from its opening until its next message.
        or (
            last["busy"] is not False
            and not (last["operation"] == "create" and answered)
        )
        or (queue and (queue["steering"] or queue["follow_up"] or queue["suspended"]))
    ):
        raise NotStopped(INTERRUPTED)
    return last["recordedAt"]


def ending(transcript):
    """Return the goal's state, and whether the last message is a finished answer."""
    folder, name = os.path.split(transcript)
    fd = open_absolute(folder)
    try:
        data, _ = owned_file(fd, name, MAX_TRANSCRIPT)
    except FileNotFoundError:
        return None, True
    finally:
        os.close(fd)
    goal = last = None
    for line in data.splitlines()[1:]:
        record = json_object(line.decode("utf-8"))
        if record.get("type") == "message":
            last = record["message"]
        elif record.get("customType") == "thread_goal_state":
            goal = record["data"]["status"]
    return goal, last is None or (
        last["role"] == "assistant" and last["stopReason"] in ("stop", "aborted")
    )


def by_folder(preview):
    """Count the histories to delete per folder, once Prime Agent is stopped."""
    folders = dict(preview["folders"])
    for folder in preview["open"].values():
        folders[folder] = folders.get(folder, 0) + 1
    return sorted(folders.items())


def confirm_close(sessions, preview, *, dead):
    """Say what will be closed and deleted, and ask whether that is all right."""
    lines = [
        "Prime Agent was not shut down, for example because of a restart."
        if dead
        else "Prime Agent is still running in the background, but nobody is using it."
    ]
    for _, folder, last in sessions:
        used = time.strftime("%Y-%m-%d %H:%M", time.localtime(timestamp(last)))
        lines.append(f"  Idle session in {shown(folder)}, last used {used}")
    if sessions and not dead:
        lines.append("Stopping it ends their Python sessions, with all values in them.")
    lines.append("These histories are then deleted, because their folder is gone:")
    lines += [f"  {count} from {shown(name)}" for name, count in by_folder(preview)]
    question = "Close what it left open" if dead else "Stop Prime Agent"
    lines.append(f"{question} and delete them? [y/N] ")
    print(*lines, sep="\n", end="", file=sys.stderr, flush=True)
    return sys.stdin.readline().strip().lower() in ("y", "yes")


def require_stopped(executable, home, tmp, socket):
    """Make sure Prime Agent is stopped; offer to stop it when it is idle.

    Return the preview if there is nothing to stop it for, or else None, and the
    sessions that the question covered, or None if there was no question.
    """
    agent = home + "/.prime/agent"
    env = {
        "HOME": home,
        "TMPDIR": tmp,
        "PATH": "/usr/bin:/bin",
        "LANG": "C",
        "PRIME_AGENT_CODING_AGENT_DIR": agent,
        "PRIME_AGENT_DAEMON_SOCKET": socket,
    }

    def run(*arguments, timeout=15):
        result = subprocess.run(  # noqa: S603 - verified executable
            [executable, *arguments],
            env=env,
            cwd="/",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        if result.returncode or len(result.stdout) > 1024 * 1024:
            raise Unsafe(NO_STATUS)
        return result.stdout

    def services():
        value = json.loads(run("status", "--json"))
        if not isinstance(value, list):
            raise Unsafe(NO_STATUS)
        return value

    def idle(running):
        """Return whether Prime Agent is dead, and its sessions, all of them idle."""
        dead = False
        try:
            [service] = running
            dead = service["status"] == "unreachable"
            if service["socketPath"] != socket:
                raise NotStopped(RUNNING)
            if dead:
                sessions = abandoned_sessions(agent, socket)
            else:
                roster = json.loads(run("sessions", "--json"))["sessions"]
                sessions = idle_sessions(service, roster)
            if not all(
                isinstance(session_id, str) and canonical(folder) and timestamp(last)
                for session_id, folder, last in sessions
            ):
                raise ValueError("unrecognized session")
            if another_runs(agent, socket):
                raise NotStopped(ANOTHER)
            if left := left_elsewhere(agent, socket):
                raise NotStopped(left)
            return dead, sorted(sessions)
        except NotStopped:
            raise
        except (*INPUT_ERRORS, LookupError, subprocess.TimeoutExpired) as exc:
            raise NotStopped(INTERRUPTED if dead else RUNNING) from exc

    try:
        if run("--version").strip() not in (VERSION, b"prime-agent " + VERSION):
            raise Unsafe("unsupported Prime Agent version")
        running = services()
        if not running:
            return None, None
        preview = cleanup(agent)
        if not by_folder(preview):
            return preview, None
        named = preview["found"] | set(preview["open"])
        dead, sessions = before = idle(running)
        for session_id, folder, _ in sessions:
            old = preview["open"].get(session_id, folder)
            if old != folder and os.path.lexists(folder):
                raise NotStopped(
                    f"an open session moved to {shown(folder)}, but its history still "
                    f"names {shown(old)}, which is gone. To keep it, make a link there "
                    "to the new folder. To delete it, close Prime Agent with "
                    '"prime-agent shutdown --force". Then try again'
                )
        if not (os.isatty(0) and os.isatty(2)):
            raise NotStopped(LEFT_OPEN if dead else RUNNING)
        if not confirm_close(sessions, preview, dead=dead):
            raise NotStopped(DECLINED)
        # A session may have been used while the question was waiting.
        running = services()
        if not running:
            return None, named
        if idle(running) != before:
            raise NotStopped(RUNNING)
        print("Closing Prime Agent...", file=sys.stderr, flush=True)
        try:
            run("shutdown", "--force", timeout=60)
        except (Unsafe, subprocess.TimeoutExpired) as exc:
            raise Unsafe(NOT_STOPPED) from exc
        # The service can disappear from the list just after shutdown returns.
        for _ in range(5):
            if not services():
                return None, named
            time.sleep(1)
        raise Unsafe(NOT_STOPPED)
    except (OSError, subprocess.TimeoutExpired, ValueError, RecursionError) as exc:
        raise Unsafe(NO_STATUS) from exc


def docs_projects(config):
    """Map each project that read a documentation copy to its last use."""
    projects, current = {}, None
    for line in config.decode("utf-8", errors="surrogateescape").splitlines():
        if line.startswith("["):
            section = re.fullmatch(r'\[project "((?:[^"\\]|\\.)*)"\]', line)
            current = section and re.sub(r"\\(.)", r"\1", section[1])
        elif current and (used := re.fullmatch(r"\s*read = (\d{1,12})", line)):
            projects[current] = int(used[1])
    return projects


def docs_reason(copy, shared_list, shared_mount):
    """Return why a documentation copy stays, or None.

    The agent makes a copy again when a project needs it. Sources in the user's
    own list for all projects keep theirs, also when no project used it yet.
    """
    git = owned_dir(copy, ".git")
    if git is None:  # the rest of a deletion that was interrupted
        return None if os.fstat(copy).st_mtime < time.time() - 90 * DAY else DOCS_NEW
    try:
        config, info = owned_file(git, "config", MAX_SHELL_STATE)
    finally:
        os.close(git)
    projects = docs_projects(config)
    origin = re.search(rb"(?m)^\s*url = (.+)$", config)
    address = origin and origin[1].strip().removesuffix(b".git").rstrip(b"/")
    if not address or address in shared_list:
        return DOCS_SHARED
    if not projects:
        # Older versions did not note the project.
        return None if info.st_mtime < time.time() - 90 * DAY else DOCS_NEW
    for folder, used in projects.items():
        if folder_state(folder, used, shared_mount) != DELETED:
            return DOCS_USED
    return None


@contextlib.contextmanager
def opened(path):
    fd = open_absolute(path)
    try:
        yield fd
    finally:
        os.close(fd)


def working_on(what, number=0, total=0):
    """Say in the file of --progress what is cleaned now; no error there stops it."""
    if PROGRESS is None:
        return
    with contextlib.suppress(OSError), open(PROGRESS, "w", encoding="ascii") as file:
        file.write(f"{what} {number} of {total}\n" if total else f"{what}\n")


def note(result, label, size):
    count, total = result["gone"].get(label, (0, 0))
    result["gone"][label] = (count + 1, total + size)


def sweep(top, label, wanted, reason_to_stay, result, delete):
    """Delete the `wanted` folders in `top` that have no reason to stay.

    Each one gets another name first. Without that, the next run could not recognize
    what is left of it when this one is interrupted.
    """
    names = [
        name
        for name in sorted(os.listdir(top))
        if name.startswith(DELETING) or wanted(name)
    ]
    for number, name in enumerate(names, 1):
        begun = name.startswith(DELETING)
        # Deleting those before it can take minutes: is this one still wanted?
        if not begun and not wanted(name):
            continue
        working_on(label, number, len(names))
        try:
            folder = owned_dir(top, name)
        except INPUT_ERRORS:
            continue  # a link, or it belongs to somebody else
        if folder is None:
            continue  # gone since the line above
        try:
            reason = None if begun else reason_to_stay(folder)
            size = tree_size(folder)
            if mount_id(folder) != mount_id(top):
                reason = UNKNOWN
        except INPUT_ERRORS:
            reason = UNKNOWN
        finally:
            os.close(folder)
        if reason:
            result["kept"][label, reason] = result["kept"].get((label, reason), 0) + 1
            continue
        try:
            if delete:
                last = name if begun else DELETING + name
                os.rename(name, last, src_dir_fd=top, dst_dir_fd=top)
                shutil.rmtree(last, dir_fd=top)
            note(result, label, size)
        except OSError:
            result["errors"] += 1


def clean_docs(root, cache, result, delete):
    shared_mount = mount_id(root) if is_shared(root) else None
    try:
        shared_list, _ = owned_file(root, "docs-source.json", MAX_SHELL_STATE)
        shared_list = json.dumps(json.loads(shared_list), ensure_ascii=False).encode()
    except FileNotFoundError:
        shared_list = b""

    def reason(copy):
        return docs_reason(copy, shared_list, shared_mount)

    with opened(cache + "/prime-agent-docs") as top:
        sweep(top, "documentation copies", DOCS_COPY.fullmatch, reason, result, delete)


def older(top, name, days):
    try:
        info = os.stat(name, dir_fd=top, follow_symlinks=False)
    except FileNotFoundError:
        return False  # somebody else removed it meanwhile
    return info.st_mtime < time.time() - days * DAY


def clean_removed(root_path, result, delete):
    """Delete scripts that the user took out of the script library a month ago."""
    with opened(root_path + "/removed-scripts") as top:
        sweep(
            top,
            "removed scripts",
            lambda name: older(top, name, 30),
            lambda _: None,
            result,
            delete,
        )


def locked(folder):
    """Return why a temporary folder stays, or None.

    start_serena.py keeps `lock` in its folder locked while Serena runs, which can be
    for days without a change in the folder.
    """
    try:
        lock = os.open("lock", FILE_FLAGS, dir_fd=folder)
    except FileNotFoundError:
        return None
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return LOCKED
    finally:
        os.close(lock)
    return None


def clean_temporary(folder, result, delete, names=TEMPORARY):
    """Delete what a run left that was killed more than a day ago."""
    top = os.open(folder, DIR_FLAGS)

    def wanted(name):
        found = names.fullmatch(name)
        if not found or not older(top, name, 1):
            return False
        return not any(pid and os.path.exists(f"/proc/{pid}") for pid in found.groups())

    try:
        sweep(top, "temporary folders", wanted, locked, result, delete)
    finally:
        os.close(top)


def clean_tools(root_path, result, delete):
    """Delete a tool set once a newer one of its kind is there for a week."""
    with opened(root_path + "/qa-tools") as top:
        sets, old = {}, set()
        for name in os.listdir(top):
            for pattern, marker, content in TOOLS:
                kind = pattern.fullmatch(name)
                folder = kind and owned_dir(top, name)
                if kind is None or folder is None:
                    continue
                try:
                    data, info = owned_file(folder, marker, 64)
                    if data == content:
                        sets.setdefault(kind[1], []).append((info.st_mtime, name))
                except INPUT_ERRORS:
                    pass  # not made by this setup
                finally:
                    os.close(folder)
        for found in sets.values():
            newest, _ = max(found)
            if newest < time.time() - 7 * DAY:
                old |= {name for made, name in found if made < newest}
        sweep(
            top, "old tool versions", old.__contains__, lambda _: None, result, delete
        )


def find_docker():
    """Return the Docker program on PATH, or None."""
    return shutil.which("docker")


def docker_run(program, *arguments, timeout=30):
    """Run one Docker command; return its output, or None when it did not work."""
    try:
        result = subprocess.run(  # noqa: S603 - docker found on PATH
            [program, *arguments],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def docker_pairs(output):
    """Return (project, ID) pairs of compose objects of this setup's proofs."""
    pairs = []
    for line in output.splitlines():
        ident, sep, project = line.partition("|")
        ident, project = ident.strip(), project.strip()
        if sep and project.startswith(DOCKER_PREFIX) and DOCKER_ID.fullmatch(ident):
            pairs.append((project, ident))
    return pairs


def clean_docker(result, delete):
    """Remove objects of stopped prime-pipeline-* compose projects."""
    program = find_docker()
    if program is None:
        return
    if docker_run(program, "info", "--format", "{{.ServerVersion}}") is None:
        return
    fmt = '{{.ID}}|{{.Label "com.docker.compose.project"}}'
    volume_fmt = '{{.Name}}|{{.Label "com.docker.compose.project"}}'
    lists = (
        (
            "containers",
            (
                "container",
                "ls",
                "--all",
                "--filter",
                f"label={DOCKER_LABEL}",
                "--format",
                fmt,
            ),
        ),
        (
            "networks",
            (
                "network",
                "ls",
                "--filter",
                f"label={DOCKER_LABEL}",
                "--format",
                fmt,
            ),
        ),
        (
            "volumes",
            (
                "volume",
                "ls",
                "--filter",
                f"label={DOCKER_LABEL}",
                "--format",
                volume_fmt,
            ),
        ),
    )
    groups = {}
    for kind, arguments in lists:
        output = docker_run(program, *arguments)
        if output is None:
            return
        for project, ident in docker_pairs(output):
            if kind == "volumes" and not ident.startswith(project):
                continue  # a fixed name: the project itself can use it since then
            group = groups.setdefault(
                project,
                {
                    "containers": set(),
                    "networks": set(),
                    "volumes": set(),
                    "images": set(),
                },
            )
            group[kind].add(ident)
    running = docker_run(
        program,
        "container",
        "ls",
        "--filter",
        f"label={DOCKER_LABEL}",
        "--format",
        fmt,
    )
    if running is None:
        return
    running_projects = {project for project, _ in docker_pairs(running)}
    images = docker_run(
        program,
        "image",
        "ls",
        "--filter",
        f"label={DOCKER_LABEL}",
        "--quiet",
    )
    if images is None:
        return
    image_ids = sorted({line.strip() for line in images.splitlines() if line.strip()})
    if image_ids:
        inspected = docker_run(
            program,
            "image",
            "inspect",
            "--format",
            '{{.Id}}|{{index .Config.Labels "com.docker.compose.project"}}',
            *image_ids,
        )
        if inspected is None:
            return
        for project, ident in docker_pairs(inspected):
            group = groups.setdefault(
                project,
                {
                    "containers": set(),
                    "networks": set(),
                    "volumes": set(),
                    "images": set(),
                },
            )
            group["images"].add(ident)
    label = "Docker compose leftovers"
    removals = (
        ("containers", ("container", "rm", "--force", "--volumes")),
        ("networks", ("network", "rm")),
        ("volumes", ("volume", "rm")),
        ("images", ("image", "rm")),
    )
    for project in sorted(groups):
        if project in running_projects:
            key = (label, "a container is still running")
            result["kept"][key] = result["kept"].get(key, 0) + 1
            continue
        group = groups[project]
        for kind, command in removals:
            for ident in sorted(group[kind]):
                if delete and docker_run(program, *command, ident) is None:
                    continue
                note(result, label, 0)


def ci_current_folders(base):
    """Return the CI tool folders that links in its bin folder point to."""
    bin_path = base + "/prime-agent-setup-ci/home/.local/bin"
    opt_path = base + "/prime-agent-setup-ci/home/.local/opt"
    current = set()
    try:
        with opened(bin_path) as top:
            for name in os.listdir(top):
                info = os.stat(name, dir_fd=top, follow_symlinks=False)
                if not stat.S_ISLNK(info.st_mode):
                    continue
                target = os.readlink(name, dir_fd=top)
                if not target.startswith("/"):
                    target = bin_path + "/" + target
                target = os.path.normpath(target)
                if inside(target, opt_path):
                    folder = target[len(opt_path) :].lstrip("/").split("/", 1)[0]
                    if folder:
                        current.add(folder)
    except (FileNotFoundError, Unsafe, OSError):
        pass
    return current


def clean_dangling_links(base, opt_path, removed):
    """Remove owned bin links that point into a tool folder just removed."""
    bin_path = base + "/prime-agent-setup-ci/home/.local/bin"
    try:
        with opened(bin_path) as top:
            for name in os.listdir(top):
                try:
                    info = os.stat(name, dir_fd=top, follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISLNK(info.st_mode) or info.st_uid != os.geteuid():
                    continue
                target = os.readlink(name, dir_fd=top)
                if not target.startswith("/"):
                    target = bin_path + "/" + target
                target = os.path.normpath(target)
                if not inside(target, opt_path):
                    continue
                folder = target[len(opt_path) :].lstrip("/").split("/", 1)[0]
                if folder in removed and not os.path.lexists(opt_path + "/" + folder):
                    with contextlib.suppress(OSError):
                        os.unlink(name, dir_fd=top)
    except (FileNotFoundError, Unsafe, OSError):
        pass


def clean_ci_tools(base, result, delete):
    """Delete old pinned CI tool folders a week after the newest one."""
    top_path = base + "/prime-agent-setup-ci/home/.local/opt"
    with opened(top_path) as top:
        top_mount = mount_id(top)
        current = ci_current_folders(base)
        groups = {}
        for name in os.listdir(top):
            if not CI_TOOL.fullmatch(name):
                continue
            try:
                folder = owned_dir(top, name)
            except INPUT_ERRORS:
                continue
            if folder is None:
                continue
            try:
                if mount_id(folder) != top_mount:
                    continue
                data, info = owned_file(folder, CI_RECORD, MAX_SHELL_STATE)
            except INPUT_ERRORS:
                continue
            finally:
                os.close(folder)
            try:
                record = json_object(data.decode("utf-8"))
            except (UnicodeError, ValueError, RecursionError):
                continue
            if not all(
                isinstance(record.get(key), str) and record[key]
                for key in ("url", "sha256", "tree")
            ):
                continue
            kind = name.split("-", 1)[0]
            groups.setdefault(kind, []).append((info.st_mtime, name))
        wanted = set()
        cutoff = time.time() - 7 * DAY
        for found in groups.values():
            newest = max(mtime for mtime, _ in found)
            if newest >= cutoff:
                continue
            for mtime, name in found:
                if mtime < newest and name not in current:
                    wanted.add(name)
        sweep(
            top,
            "old CI tool versions",
            wanted.__contains__,
            lambda _: None,
            result,
            delete,
        )
        if delete and wanted:
            clean_dangling_links(base, top_path, wanted)


def clean_supply_chain(base, result, delete):
    """Delete old cached supply-chain tool versions after the newest is a week old."""
    top_path = base + "/supply-chain"
    with opened(top_path) as top:
        top_mount = mount_id(top)
        groups = {}
        for name in os.listdir(top):
            match = SUPPLY_TOOL.fullmatch(name)
            if match is None:
                continue
            tool, version = match[1], match[2]
            try:
                parts = tuple(int(part) for part in version.split("."))
            except ValueError:
                continue
            try:
                folder = owned_dir(top, name)
            except INPUT_ERRORS:
                continue
            if folder is None:
                continue
            try:
                if mount_id(folder) != top_mount:
                    continue
                info = os.stat(tool, dir_fd=folder, follow_symlinks=False)
                if not plain_file(info):
                    continue
            except INPUT_ERRORS:
                continue
            finally:
                os.close(folder)
            groups.setdefault(tool, []).append((parts, info.st_mtime, name))
        wanted = set()
        cutoff = time.time() - 7 * DAY
        for found in groups.values():
            newest = max(found, key=lambda item: (item[0], item[1]))
            if newest[1] >= cutoff:
                continue
            for parts, _, name in found:
                if parts < newest[0]:
                    wanted.add(name)
        sweep(
            top,
            "old supply-chain tool versions",
            wanted.__contains__,
            lambda _: None,
            result,
            delete,
        )


def clean_install_copies(home, result, delete):
    """Remove old install copies and their record once the current install exists.

    The generations file lists superseded paths, one per line. It is removed
    only when every path it names is an old copy directly in the share folder
    that this run removes or that is already gone. A path outside the share or
    another path keeps the file for a later version.
    """
    share_path = home + "/.local/share"
    try:
        share = open_absolute(share_path)
    except (FileNotFoundError, Unsafe):
        return
    try:
        try:
            current = owned_dir(share, "prime-agent")
        except INPUT_ERRORS:
            return
        if current is None:
            return
        try:
            if mount_id(current) != mount_id(share):
                return
        finally:
            os.close(current)
        old = {name for name in os.listdir(share) if OLD_INSTALL.fullmatch(name)}
        eligible = set()
        for name in old:
            try:
                folder = owned_dir(share, name)
            except INPUT_ERRORS:
                continue
            if folder is None:
                continue
            try:
                if mount_id(folder) == mount_id(share):
                    eligible.add(name)
            except INPUT_ERRORS:
                pass
            finally:
                os.close(folder)
        if eligible:
            sweep(
                share,
                "old install copies",
                eligible.__contains__,
                lambda _: None,
                result,
                delete,
            )
        try:
            data, info = owned_file(share, GENERATIONS, MAX_SHELL_STATE)
        except (FileNotFoundError, *INPUT_ERRORS):
            return
        keep = False
        try:
            lines = data.decode("utf-8").splitlines()
        except UnicodeError:
            lines = None
            keep = True
        if lines is not None:
            for line in lines:
                listed = line.strip()
                if not listed:
                    continue
                if "\x00" in listed or not canonical(listed):
                    keep = True
                    break
                path = os.path.normpath(listed)
                name = os.path.basename(path)
                if os.path.dirname(path) != share_path or not OLD_INSTALL.fullmatch(
                    name
                ):
                    keep = True
                    break
                if delete:
                    try:
                        os.stat(name, dir_fd=share, follow_symlinks=False)
                        keep = True
                        break
                    except FileNotFoundError:
                        pass
                elif name in old and name not in eligible:
                    keep = True
                    break
        if keep:
            return
        if delete:
            try:
                now = os.stat(GENERATIONS, dir_fd=share, follow_symlinks=False)
                if not plain_file(now) or identity(now) != identity(info):
                    return
                os.unlink(GENERATIONS, dir_fd=share)
            except OSError:
                result["errors"] += 1
                return
        note(result, "old install generations", info.st_size)
    finally:
        os.close(share)


def clean_staging_files(top, result, delete, label, depth=0):
    """Remove owned setup temp files below one opened directory."""
    if depth > 32:
        return
    try:
        top_mount = mount_id(top)
        names = sorted(os.listdir(top))
    except INPUT_ERRORS:
        return
    cutoff = time.time() - DAY
    for name in names:
        try:
            info = os.stat(name, dir_fd=top, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode):
            try:
                child = owned_dir(top, name)
            except INPUT_ERRORS:
                continue
            if child is None:
                continue
            try:
                if mount_id(child) == top_mount:
                    clean_staging_files(child, result, delete, label, depth + 1)
            except INPUT_ERRORS:
                pass
            finally:
                os.close(child)
            continue
        if not STAGE_FILE.fullmatch(name) or not plain_file(info):
            continue
        if info.st_mtime >= cutoff:
            continue
        try:
            item = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=top)
        except OSError:
            continue
        try:
            opened_info = os.fstat(item)
            if identity(opened_info) != identity(info):
                continue
            if mount_id(item) != top_mount:
                continue
            if delete:
                try:
                    now = os.stat(name, dir_fd=top, follow_symlinks=False)
                    if identity(now) != identity(info):
                        continue
                    os.unlink(name, dir_fd=top)
                except OSError:
                    result["errors"] += 1
                    continue
            note(result, label, info.st_size)
        except INPUT_ERRORS:
            continue
        finally:
            os.close(item)


def clean_staging(root_path, home, result, delete):
    """Remove owned setup staging folders and temp files older than a day."""
    label = "setup staging leftovers"
    for path in (home + "/.local/bin", home + "/.local/share"):
        try:
            with opened(path) as top:
                sweep(
                    top,
                    label,
                    lambda name, top=top: (
                        STAGE_DIR.fullmatch(name) and older(top, name, 1)
                    ),
                    lambda _: None,
                    result,
                    delete,
                )
        except (FileNotFoundError, Unsafe):
            pass
    for path in (root_path, home + "/.local/bin", home + "/.local/share"):
        try:
            with opened(path) as top:
                clean_staging_files(top, result, delete, label)
        except (FileNotFoundError, Unsafe):
            pass


def clean_serena(root, home, result, delete):
    """Delete what Serena stored for deleted projects, except its notes."""
    shared_mount = mount_id(root) if is_shared(root) else None
    emptied, notes = set(), set()
    with opened(home + "/.local/share/prime-agent-serena/home/projects") as top:
        # A project's data lies below the project's whole path, children come first.
        for path, folders, files, fd in os.fwalk(".", topdown=False, dir_fd=top):
            if files and "/memories" in path:
                notes.add(path.partition("/memories")[0])
            for name in folders:
                if os.path.join(path, name) in emptied:
                    with contextlib.suppress(OSError):  # it holds another project
                        os.rmdir(name, dir_fd=fd)
                        emptied.add(path)
            own = SERENA_FILES & set(files)
            used = [os.stat(x, dir_fd=fd, follow_symlinks=False).st_mtime for x in own]
            if (
                not used
                or path in notes
                or folder_state(path[1:], max(used), shared_mount) != DELETED
            ):
                continue
            size = sum(os.stat(x, dir_fd=fd).st_size for x in own)
            cache = owned_dir(fd, "cache")
            if cache is not None:
                size += tree_size(cache)
                os.close(cache)
            if delete:
                if cache is not None:
                    shutil.rmtree("cache", dir_fd=fd)
                # .gitignore is the first: it does not show that Serena made the rest.
                for name in sorted(own | ({".gitignore"} & set(files))):
                    os.unlink(name, dir_fd=fd)
                with contextlib.suppress(OSError):
                    os.rmdir("memories", dir_fd=fd)
                emptied.add(path)
            note(result, "Serena data folders", size)


def clean_serena_logs(home, result, delete):
    """Delete Serena's logs of a month ago, in the folder that only setup's uses."""
    with opened(home + "/.local/share/prime-agent-serena/home/logs") as top:
        sweep(
            top,
            "Serena log folders",
            lambda name: SERENA_LOGS.fullmatch(name) and older(top, name, 30),
            lambda _: None,
            result,
            delete,
        )


def dead_family(root, root_path, name):
    """Return the exact data of subagents whose session was deleted, or None.

    Prime Agent deletes a session with its own folder and its subagents, but
    leaves the folders of their subagents. One such folder is `name`.
    """
    found, members, block = artifact_family(root, name)
    places = [path[:-1] for path in transcripts(found)]
    if (
        block
        or len(set(places)) != len(places)  # somebody continued a subagent
        or any(
            path[0] == name
            and len(path) == 2
            and path[1] != "session-artifacts"
            and not SUBAGENT_DIR.fullmatch(path[1])
            for path, _ in found
        )
    ):
        return None
    parents = set()
    parent = owned_dir(root, "session-artifacts")
    try:
        for path in transcripts(found):
            if path[0] != name or len(path) != 3:
                continue
            fd = open_below(parent, path[:-1])
            try:
                data, info = owned_file(fd, path[-1], MAX_TRANSCRIPT)
            finally:
                os.close(fd)
            header = session_header(data.partition(b"\n")[0], path[-1][:-6])
            if header is None or was_copied(data, info):
                return None
            parents.add((header.get("parentSession"), header.get("rlmDepth") == 1))
    finally:
        os.close(parent)
    if len(parents) != 1:
        return None
    session, first = parents.pop()
    if session is None:
        gone = first  # started without saving, so it ended with Prime Agent
    else:
        # With another session folder, the session is elsewhere and may be alive.
        area = re.escape(root_path) + r"/session-artifacts/[0-9a-f-]{36}/sub-[0-9a-f]+/"
        gone = re.fullmatch(area + re.escape(name) + r"\.jsonl", session)
        gone = gone and not os.path.lexists(os.path.dirname(session))
    if not gone or open_reason(root, root_path, name + ".jsonl", found, members):
        return None
    return found


def clean_families(root, root_path, result, delete):
    places = ("sessions/*.jsonl", "session-artifacts/*/*/*.jsonl")
    known = {
        os.path.basename(path)[:-6]
        for place in places
        for path in glob.iglob(place, root_dir=root_path)
    }
    for name in sorted(os.listdir(root_path + "/session-artifacts")):
        if name in known or not UUID7.fullmatch(name):
            continue
        try:
            found = dead_family(root, root_path, name)
            if found is None or (
                delete and dead_family(root, root_path, name) != found
            ):
                continue
        except INPUT_ERRORS:
            continue
        counts = {"bytes": 0, "artifacts": 0}
        if delete:
            # The transcripts show whose data this is. So they go after the other
            # files, and the first ones last: an interrupted run can be repeated.
            proof = transcripts(found)[::-1]
            order = sorted(
                found,
                key=lambda item: (
                    stat.S_ISDIR(item[1][2]),
                    proof.index(item[0]) + 1 if item[0] in proof else 0,
                ),
            )
            try:
                remove_records(root, name, found, counts)
                remove_artifacts(root, order, counts)
            except INPUT_ERRORS:
                result["errors"] += 1
        else:
            files = [info for _, info in found if stat.S_ISREG(info[2])]
            counts["bytes"] = sum(info[5] for info in files)
        note(result, "subagent folders without a session", counts["bytes"])


def clean_leftovers(root_path, home, tmp, *, delete=False, stopped=True):
    """Clean everything besides the sessions; say what was done."""
    result = {"gone": {}, "kept": {}, "errors": 0}
    base = os.environ.get("XDG_CACHE_HOME", "")
    base = base if canonical(base) else home + "/.cache"
    root = open_absolute(root_path)
    steps = {
        "documentation copies": lambda: clean_docs(root, base, result, delete),
        "Serena data folders": lambda: clean_serena(root, home, result, delete),
        "Serena log folders": lambda: clean_serena_logs(home, result, delete),
        "old tool versions": lambda: clean_tools(root_path, result, delete),
        "old CI tool versions": lambda: clean_ci_tools(base, result, delete),
        "old supply-chain tool versions": lambda: clean_supply_chain(
            base, result, delete
        ),
        "old install copies": lambda: clean_install_copies(home, result, delete),
        "setup staging leftovers": lambda: clean_staging(
            root_path, home, result, delete
        ),
        "Docker compose leftovers": lambda: clean_docker(result, delete),
        "removed scripts": lambda: clean_removed(root_path, result, delete),
        "temporary folders": lambda: clean_temporary(tmp, result, delete),
        "unfinished tool folders": lambda: clean_temporary(
            root_path + "/qa-tools", result, delete
        ),
        "unfinished kernel folders": lambda: clean_temporary(
            root_path, result, delete, KERNEL_TEMPORARY
        ),
        "unfinished kernel Python": lambda: clean_temporary(
            root_path + "/kernel-python", result, delete, KERNEL_TEMPORARY
        ),
    }
    for folder in SYSTEM_TEMPORARY:
        if folder != tmp:
            steps[f"temporary folders in {folder}"] = lambda where=folder: (
                clean_temporary(where, result, delete)
            )
    if stopped:
        steps["subagent folders without a session"] = lambda: clean_families(
            root, root_path, result, delete
        )
    try:
        for label, step in steps.items():
            working_on(label)
            try:
                step()
            except FileNotFoundError:
                pass  # nothing of this kind here
            except INPUT_ERRORS:
                print(f"Not checked because of an unexpected folder: {label}.")
    finally:
        os.close(root)
    verb = "Deleted" if delete else "Would delete"
    for label, (count, size) in result["gone"].items():
        print(f"{verb} {label}: {count}, {size / 1e6:.1f} MB")
    for (label, reason), count in sorted(result["kept"].items()):
        print(f"Kept {label}: {count}, {reason}.")
    if not stopped:
        print(
            "Prime Agent is running, so leftovers of deleted sessions were not checked."
        )
    return result["errors"]


def tree_size(fd):
    return sum(
        os.stat(name, dir_fd=folder, follow_symlinks=False).st_size
        for _, _, names, folder in os.fwalk(".", dir_fd=fd)
        for name in names
    )


def validate_root(root_path):
    fd = open_absolute(root_path)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or exposed(info):
            raise Unsafe("agent directory must be private and owned")
    finally:
        os.close(fd)


def first_line(parent, name):
    fd = os.open(name, FILE_FLAGS | os.O_NOATIME, dir_fd=parent)
    try:
        if not plain_file(os.fstat(fd)):
            raise Unsafe("unsafe state file")
        return os.read(fd, MAX_HEADER).partition(b"\n")[0]
    finally:
        os.close(fd)


def open_reason(root, root_path, name, found, members):
    """Return why something still running may need a session, or None."""
    try:
        if not members.isdisjoint(shell_sessions(root)[0]):
            return SHELL
    except (*INPUT_ERRORS, LookupError):
        return SHELL
    try:
        paths = [root_path + "/sessions/" + name]
        paths += [
            "/".join((root_path, "session-artifacts", *path))
            for path, _ in found
            if path[-1].endswith(".jsonl")
        ]
        if recovery_clear(root) and all(leases_clear(root, path) for path in paths):
            return None
    except (*INPUT_ERRORS, LookupError):
        pass
    return IN_USE


def inspect(root, root_path, sessions, name):
    """Return (reason to keep, its folder), or (None, exact data to delete).

    The data is the transcript's identity, the artifacts and the project folder.
    """
    session_id = name[:-6]
    if not UUID7.fullmatch(session_id):
        return UNKNOWN, None
    header = session_header(first_line(sessions, name), session_id)
    if header is None:
        return UNKNOWN, None
    shared_mount = mount_id(root) if is_shared(root) else None
    folder = (header["cwd"], timestamp(header["timestamp"]), shared_mount)
    state = folder_state(*folder)
    if state != DELETED:
        return state, None
    data, info = owned_file(sessions, name, MAX_TRANSCRIPT)
    found, members, block = artifact_family(root, session_id)
    block = transcript_block(data) or block
    if block is None and was_copied(data, info):
        block = COPIED
    if block is None:
        block = open_reason(root, root_path, name, found, members)
    # Reading a long history takes time; look at the folder once more.
    state = folder_state(*folder)
    if state != DELETED:
        block = state
    if block:
        return block, header["cwd"]
    return None, (identity(info), found, header["cwd"])


def remove_cache(sessions, name, counts):
    """Remove a derived cache; Prime Agent can rebuild it from a transcript."""
    try:
        info = os.stat(name, dir_fd=sessions, follow_symlinks=False)
    except FileNotFoundError:
        return
    if plain_file(info):
        os.unlink(name, dir_fd=sessions)
        counts["caches"] += 1
        counts["bytes"] += info.st_size


def remove_records(root, session_id, found, counts):
    """Remove the usage records and ended shells of a session and its subagents."""
    members = {session_id} | {path[-1][:-6] for path in transcripts(found)}
    shells = shell_sessions(root)[1]
    stems = [stem for member in members for stem in shells.get(member, ())]
    for folder, names in (
        ("usage-ledger", [f"{member}.jsonl" for member in sorted(members)]),
        ("persistent-shells", [f"{x}.{end}" for x in stems for end in SHELL_FILES]),
    ):
        fd = owned_dir(root, folder)
        if fd is None:
            continue
        try:
            for name in names:
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if plain_file(info):
                    os.unlink(name, dir_fd=fd)
                    counts["bytes"] += info.st_size
        finally:
            os.close(fd)


def remove_session(root, sessions, name, candidate, counts):
    """Remove artifacts first, so an interrupted run can be repeated."""
    transcript, found, folder = candidate
    remove_records(root, name[:-6], found, counts)
    remove_artifacts(root, found, counts)
    info = os.stat(name, dir_fd=sessions, follow_symlinks=False)
    if identity(info) != transcript:
        raise Unsafe("transcript changed during cleanup")
    os.unlink(name, dir_fd=sessions)
    counts["deleted"] += 1
    counts["bytes"] += info.st_size
    counts["folders"][folder] = counts["folders"].get(folder, 0) + 1
    for kind in CACHES:
        remove_cache(sessions, name[:-6] + kind, counts)


def cleanup(root_path, *, delete=False, only=None):
    """Find the sessions to delete and delete them, or `only` those of the given."""
    counts = {
        "scanned": 0,
        "eligible": 0,
        "deleted": 0,
        "caches": 0,
        "artifacts": 0,
        "bytes": 0,
        "preserved": 0,
        "errors": 0,
        "kept": {},
        "folders": {},
        "open": {},
        "found": set(),
    }
    root = open_absolute(root_path)
    try:
        info = os.fstat(root)
        if info.st_uid != os.geteuid() or exposed(info):
            raise Unsafe("agent directory must be private and owned")
        sessions = owned_dir(root, "sessions")
        if sessions is None:
            return counts
        try:
            names = sorted(os.listdir(sessions))
            saved = [name for name in names if name.endswith(".jsonl")]
            for name in saved:
                counts["scanned"] += 1
                working_on("sessions", counts["scanned"], len(saved))
                try:
                    reason, candidate = inspect(root, root_path, sessions, name)
                    if reason is None:
                        counts["eligible"] += 1
                        counts["found"].add(name[:-6])
                        if delete and (
                            (only is not None and name[:-6] not in only)
                            or inspect(root, root_path, sessions, name)
                            != (None, candidate)
                        ):
                            reason = CHANGED
                except INPUT_ERRORS:
                    reason = UNKNOWN
                if reason is not None:
                    counts["preserved"] += 1
                    counts["kept"][reason] = counts["kept"].get(reason, 0) + 1
                    if reason == IN_USE:
                        counts["open"][name[:-6]] = candidate
                elif delete:
                    before = counts["deleted"]
                    try:
                        remove_session(root, sessions, name, candidate, counts)
                    except INPUT_ERRORS:
                        counts["errors"] += 1
                        counts["preserved"] += counts["deleted"] == before
                else:
                    folder = candidate[2]
                    counts["folders"][folder] = counts["folders"].get(folder, 0) + 1
            if delete:
                for name in names:
                    kind = next((k for k in CACHES if name.endswith(k)), None)
                    if (
                        kind
                        and UUID7.fullmatch(name.removesuffix(kind))
                        and name.removesuffix(kind) + ".jsonl" not in names
                    ):
                        try:
                            remove_cache(sessions, name, counts)
                        except OSError:
                            counts["errors"] += 1
        finally:
            os.close(sessions)
        return counts
    finally:
        os.close(root)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", help="preview only (default)")
    modes.add_argument("--yes", action="store_true", help="delete eligible transcripts")
    parser.add_argument(
        "--agent-dir",
        default=os.path.join(os.environ.get("HOME", ""), ".prime", "agent"),
    )
    parser.add_argument(
        "--prime-agent", help="absolute path to the selected Prime Agent executable"
    )
    parser.add_argument(
        "--progress", help="file that always says what is cleaned now, for setup.sh"
    )
    args = parser.parse_args(argv)
    global PROGRESS
    PROGRESS = args.progress
    stopped = True
    try:
        if args.prime_agent is not None and normalize_root(args.prime_agent) == "/":
            raise Unsafe("prime-agent must be an absolute executable")
        root, home, default, tmp, socket = options_environment(args.agent_dir)
        validate_root(root)
        if args.yes:
            if root != default:
                raise Unsafe("deletion requires the default agent directory for HOME")
            selected = (
                args.prime_agent
                if args.prime_agent is not None
                else shutil.which("prime-agent")
            )
            executable = native_executable(selected)
            left = None
            result, named = require_stopped(executable, home, tmp, socket)
            stopped = result is None
            if result is None:
                result = cleanup(root, delete=True, only=named)
                if result["open"]:
                    left = left_elsewhere(root, socket)
        else:
            result = cleanup(root)
    except KeyboardInterrupt:
        print('\ninterrupted; look at "prime-agent status"', file=sys.stderr)
        return 130
    except (Unsafe, OSError) as exc:
        reason = exc if isinstance(exc, Unsafe) else exc.strerror
        print(f"cleanup could not proceed: {reason}", file=sys.stderr)
        return 1
    print(
        f"Scanned: {result['scanned']}; eligible: {result['eligible']}; "
        f"deleted: {result['deleted']}; freed: {result['bytes'] / 1e6:.1f} MB; "
        f"caches deleted: {result['caches']}; "
        f"artifact directories deleted: {result['artifacts']}; "
        f"preserved: {result['preserved']}; errors: {result['errors']}."
    )
    verb = "Deleted" if args.yes else "Would delete"
    for folder, count in sorted(result["folders"].items()):
        print(f"{verb} {count} from missing folder {shown(folder)}")
    for reason, count in sorted(result["kept"].items()):
        print(f"Kept {count}: {reason}.")
    try:
        result["errors"] += clean_leftovers(
            root, home, tmp, delete=args.yes, stopped=stopped
        )
    except KeyboardInterrupt:
        print("\ninterrupted; run it again to delete the rest", file=sys.stderr)
        return 130
    if not args.yes:
        print("Dry run; nothing deleted.")
        if result["open"]:
            print("If Prime Agent is idle, --yes offers to close it and delete those.")
    elif result["open"] and left:
        print(f"Not released: {left}, then try again.")
    elif result["open"]:
        print(
            "Prime Agent did not release those. Start it, close it with "
            '"prime-agent shutdown", then try again.'
        )
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
