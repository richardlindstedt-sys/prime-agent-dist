"""Install selected harness entries through Prime Agent 0.10.10's REPL API.

The kernel protocol is
documented by the installed runtime, but its use by external installers is not
promised stable. All other writers must be stopped for the whole operation.
"""

import hashlib
import base64
import decimal
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import time
import tomllib

from . import core
from .version import (
    VersionError,
    _require_sigchld_default,
    _stop_group,
    _wait_group,
    check_version,
    trusted_binary,
    trusted_directory_exists,
    trusted_read,
    trusted_runtime_tree,
)


ROLES = (
    "project-planner",
    "independent-plan-reviewer",
    "scoped-implementation-worker",
    "qa-correctness-and-tests",
    "qa-security-and-supply-chain",
    "qa-ux-and-operations",
)
CALLABLE = "resolve-project-docs-sources"
REFERENCE = {
    "type": "python",
    "import": "runpy",
    "call_pattern": "runpy.run_path(str(__import__('pathlib').Path.home() / '.prime' / 'agent' / "
    "'skills' / 'project-docs' / 'docs_sources.py'))['resolve_sources'](repo_root)",
}
MAX_PROTOCOL_BYTES = 1024 * 1024
MAX_HARNESS_BYTES = core.MAX_FILE
LOCK = "harness_state.json.lock"
# The runtime clears the lock of a process that is gone, but not a newer one.
LOCK_SECONDS = 10
LOCK_OWNER = re.compile(rb"([0-9]+) \S+\n")
TEMPORARY = re.compile(r"harness_state\.json\.([0-9]+)\.[0-9a-f]{32}\.tmp")


def _strict_json(raw):
    return json.loads(
        raw,
        object_pairs_hook=core._unique_pairs,
        parse_float=decimal.Decimal,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError("invalid constant")),
    )


def _strict_equal(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, decimal.Decimal):
        return left.as_tuple() == right.as_tuple()
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _strict_equal(left[key], right[key]) for key in left
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            map(lambda pair: _strict_equal(*pair), zip(left, right))
        )
    return left == right


def _specs(payload):
    payload = Path(payload).absolute()
    source_files = core._load_payload(payload)
    source_bytes = sum(len(data) for data in source_files.values())
    harness_bytes = 0
    package = core._open_payload_package(payload)
    try:
        manifest_item = core._read(package, "manifest.json")
        manifest = core._json(manifest_item[0])
        paths = (
            *(f"harness/subagent/{name}.json" for name in ROLES),
            f"provenance/{CALLABLE}.json",
        )
        snapshots = manifest.get("harness_snapshots")
        provenance = manifest.get("provenance_only")
        if type(snapshots) is not list or type(provenance) is not list:
            raise core.SetupError("invalid harness payload manifest")
        records = snapshots + provenance
        by_path = {r.get("path"): r for r in records if type(r) is dict}
        if (
            len(records) != len(paths)
            or len(by_path) != len(paths)
            or set(by_path) != set(paths)
        ):
            raise core.SetupError("invalid harness allowlist in payload manifest")
        result = []
        for path in paths:
            item = core._read(package, path)
            record = by_path[path]
            if item is None or hashlib.sha256(item[0]).hexdigest() != record.get(
                "sha256"
            ):
                raise core.SetupError("harness payload digest mismatch")
            harness_bytes += len(item[0])
            if (
                harness_bytes > MAX_HARNESS_BYTES
                or source_bytes + harness_bytes > core.MAX_TOTAL
            ):
                raise core.SetupError("harness payload exceeds size limit")
            snapshot = core._json(item[0])
            entry = snapshot.get("entry") if type(snapshot) is dict else None
            fields_hash = record.get("source_fields_sha256")
            if (
                type(entry) is not dict
                or snapshot.get("format") != "portable-harness-entry-snapshot-v1"
                or entry.get("id") != record.get("source_id")
                or entry.get("kind") != record.get("source_kind")
                or entry.get("id") != Path(path).stem
                or type(entry.get("version")) is not int
                or entry["version"] < 1
                or entry["version"] != record.get("source_version")
                or type(entry.get("title")) is not str
                or type(entry.get("content")) is not str
                or type(entry.get("path")) is not str
                or type(entry.get("metadata")) is not dict
                or entry["metadata"].get("portable") is not True
                or type(fields_hash) is not str
                or len(fields_hash) != 64
                or any(c not in "0123456789abcdef" for c in fields_hash)
            ):
                raise core.SetupError("invalid harness payload entry")
            expected_kind = (
                "skill" if path.startswith("provenance/") else path.split("/")[1]
            )
            expected_status = (
                "provenance-only" if expected_kind == "skill" else "not-installed"
            )
            if (
                entry["kind"] != expected_kind
                or snapshot.get("status") != expected_status
                or "setup_provenance" in entry["metadata"]
            ):
                raise core.SetupError("invalid harness payload kind or metadata")
            metadata = dict(entry["metadata"])
            metadata["setup_provenance"] = {
                "source_version": entry["version"],
                "source_fields_sha256": record["source_fields_sha256"],
                "derived_reference": entry["kind"] == "skill",
            }
            spec = {
                "id": entry["id"],
                "kind": entry["kind"],
                "title": entry["title"],
                "content": entry["content"],
                "path": entry["path"],
                "metadata": metadata,
                "reference": REFERENCE if entry["kind"] == "skill" else {},
                "arguments": entry.get("arguments", {})
                if entry["kind"] == "skill"
                else {},
                "scope": "global",
                "source": "agent",
                "version": 1,
            }
            if type(spec["arguments"]) is not dict:
                raise core.SetupError("invalid callable argument description")
            result.append(spec)
        if len({(s["kind"], s["id"]) for s in result}) != len(result):
            raise core.SetupError("duplicate harness payload ID")
        return result
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise core.SetupError("invalid harness payload") from exc
    finally:
        os.close(package)


def _runtime_source():
    try:
        binary = trusted_binary()
        check_version(binary)
    except VersionError as exc:
        raise core.SetupError(str(exc)) from exc
    parent = Path(binary).absolute().parent
    candidates = (
        (
            parent.parent / "share/prime-agent/prime-agent-runtime/src",
            parent.parent / "share",
        ),
        (parent / "prime-agent-runtime/src", parent.parent),
    )
    for candidate, mount_anchor in candidates:
        try:
            exists = trusted_directory_exists(candidate, mount_anchor=mount_anchor)
        except VersionError as exc:
            raise core.SetupError("cannot inspect Prime Agent runtime path") from exc
        if not exists:
            continue
        try:
            trusted_runtime_tree(candidate / "rlm", mount_anchor=mount_anchor)
            for relative in (
                "rlm/__init__.py",
                "rlm/repl.py",
                "rlm/repl.md",
                "rlm/harness.py",
            ):
                trusted_read(
                    candidate / relative, limit=core.MAX_FILE, mount_anchor=mount_anchor
                )
            pyproject = trusted_read(
                candidate.parent / "pyproject.toml", mount_anchor=mount_anchor
            )
            if (
                tomllib.loads(pyproject.decode("utf-8"))["project"]["version"]
                != "0.1.0"
            ):
                raise ValueError()
            return candidate
        except (OSError, ValueError, KeyError, VersionError, UnicodeError) as exc:
            raise core.SetupError(
                "unsafe or unsupported Prime Agent runtime package"
            ) from exc
    raise core.SetupError("trusted Prime Agent 0.10.10 runtime package was not found")


def _dead_lock_age(parent):
    """Seconds since a process that is gone made the lock, or None if that is unsure."""
    try:
        lock = core._dir(parent, LOCK)
        try:
            age = time.time() - os.fstat(lock).st_mtime
            owner = core._read(lock, "owner")
        finally:
            os.close(lock)
    except (core.SetupError, OSError):
        return None
    if owner is None or not owner[0]:
        # Stopped before it wrote its number, for which it needs only a moment.
        return age if age > LOCK_SECONDS else None
    match = LOCK_OWNER.fullmatch(owner[0])
    return age if age >= 0 and match and core._process_gone(match[1]) else None


def _runtime_artifacts(root):
    """Refuse a lock or temporary file that a running program may still use.

    Return the seconds until the runtime clears the lock of a killed one by itself.
    """
    parent, _ = core._parent(root, "harness/harness_state.json")
    if parent is None:
        return 0
    wait = 0
    try:
        for name in sorted(core._listdir(parent)):
            if name == LOCK:
                age = _dead_lock_age(parent)
                if age is not None:
                    wait = max(0, LOCK_SECONDS + 0.1 - age)
                    continue
            elif name.startswith("harness_state.json.") and name.endswith(".tmp"):
                left = TEMPORARY.fullmatch(name)
                if left and core._process_gone(left[1]):
                    continue
            else:
                continue
            raise core.SetupError(
                f"{core._where(parent, name)}: a program may be using this lock or "
                "temporary file of the harness; stop Prime Agent, and delete it if it "
                "stays, then run setup again"
            )
    finally:
        os.close(parent)
    return wait


def _runtime_worker(home, specs, action, remove=()):
    """Apply selected entries through the public runtime after projection validation."""
    if action != "direct":
        raise RuntimeError("invalid harness operation")
    import rlm  # ty: ignore[import-not-found] -- supplied by the verified Prime runtime

    root, _ = core._config(home)
    try:
        if root is not None:
            core._validate_harness(root)
            item = core._read(root, "harness/harness_state.json")
        else:
            item = None
        directory = Path(home) / ".prime" / "agent" / "harness"
        state = rlm.get_harness_state(state_dir=directory, global_=True)
        if (
            state.scope != "global"
            or state.file_path != directory / "harness_state.json"
        ):
            raise RuntimeError("runtime resolved an unexpected state target")
        snapshot = state.snapshot()
        projected = {
            "schema": 1,
            "entries": snapshot["entries"],
            "refinements": snapshot["refinements"],
        }
        if item is not None:
            if len(item[0]) > MAX_HARNESS_BYTES:
                raise RuntimeError("harness state exceeds size limit")
            raw = _strict_json(item[0])
            serialized = json.dumps(
                projected, ensure_ascii=False, allow_nan=False
            ).encode("utf-8")
            if not _strict_equal(raw, _strict_json(serialized)):
                raise RuntimeError("runtime would change unrelated harness state")
        fields = (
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
        for spec in specs:
            entry = projected["entries"][spec["kind"]].get(spec["id"])
            if entry is not None and all(
                k in entry and _strict_equal(entry[k], spec[k]) for k in fields
            ):
                continue
            if entry is not None and entry.get("scope") != "global":
                # Public update keeps the old scope; recreate this selected ID.
                if state.delete(spec["kind"], spec["id"]) is not True:
                    raise RuntimeError("runtime did not delete the selected entry")
            result = state.upsert(
                spec["kind"],
                spec["title"],
                spec["content"],
                id=spec["id"],
                path=spec["path"],
                metadata=spec["metadata"],
                reference=spec["reference"],
                arguments=spec["arguments"],
                source=spec["source"],
            )
            if result.id != spec["id"] or result.scope != "global":
                raise RuntimeError("runtime returned an unexpected entry")
        for kind, entry_id in remove:
            if state.delete(kind, entry_id) is not True:
                raise RuntimeError("runtime did not delete a retired entry")
    finally:
        if root is not None:
            os.close(root)


def _anonymous_projection(encoded):
    """Use the version-pinned runtime loader on anonymous state, never target HOME."""
    from rlm.harness import HarnessState  # ty: ignore[import-not-found]

    state = HarnessState(in_memory=True, scope="global")
    fd = None
    try:
        if encoded is not None:
            raw = base64.b64decode(encoded, validate=True)
            if len(raw) > MAX_HARNESS_BYTES:
                raise RuntimeError("harness state exceeds size limit")
            fd = os.memfd_create("prime-setup-projection", os.MFD_CLOEXEC)
            view = memoryview(raw)
            while view:
                count = os.write(fd, view)
                if not count:
                    raise RuntimeError("anonymous state write failed")
                view = view[count:]
            os.lseek(fd, 0, os.SEEK_SET)
            state.file_path = Path(f"/proc/self/fd/{fd}")
            state.load()
        snapshot = state.snapshot()
        projected = {
            "schema": 1,
            "entries": snapshot["entries"],
            "refinements": snapshot["refinements"],
        }
        if encoded is not None:
            serialized = json.dumps(
                projected, ensure_ascii=False, allow_nan=False
            ).encode("utf-8")
            if not _strict_equal(_strict_json(raw), _strict_json(serialized)):
                raise RuntimeError("runtime would change harness state")
    finally:
        if fd is not None:
            os.close(fd)


def _protocol(command, requests, env):
    """Bound runtime output so a bad kernel cannot exhaust installer memory."""
    try:
        _require_sigchld_default()
    except VersionError as exc:
        raise core.SetupError(str(exc)) from exc
    output = bytearray()
    pending = memoryview(requests.encode("utf-8"))
    selector = selectors.DefaultSelector()
    deadline = time.monotonic() + 120
    try:
        proc = subprocess.Popen(  # noqa: S603 - trusted runtime argv; no shell
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env=env,
            start_new_session=True,
            umask=0o077,
        )
    except BaseException:
        selector.close()
        raise
    reaped = False
    try:
        stdin, stdout = proc.stdin, proc.stdout
        if stdin is None or stdout is None:
            raise core.SetupError("harness kernel pipe unavailable")
        os.set_blocking(stdin.fileno(), False)
        os.set_blocking(stdout.fileno(), False)
        selector.register(stdin, selectors.EVENT_WRITE)
        selector.register(stdout, selectors.EVENT_READ)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise core.SetupError("harness kernel timed out")
            events = selector.select(remaining)
            if not events:
                raise core.SetupError("harness kernel timed out")
            for key, _ in events:
                if key.fileobj is stdin:
                    try:
                        count = os.write(stdin.fileno(), pending[:65536])
                    except BrokenPipeError as exc:
                        raise core.SetupError("harness kernel closed input") from exc
                    pending = pending[count:]
                    if not pending:
                        selector.unregister(stdin)
                        stdin.close()
                else:
                    chunk = os.read(stdout.fileno(), 65536)
                    if not chunk:
                        selector.unregister(stdout)
                        continue
                    output.extend(chunk)
                    if len(output) > MAX_PROTOCOL_BYTES:
                        raise core.SetupError("harness kernel output limit exceeded")
        try:
            code = _wait_group(proc, deadline)
        except VersionError as exc:
            raise core.SetupError(str(exc)) from exc
        reaped = True
        return code, bytes(output)
    finally:
        selector.close()
        try:
            if not reaped:
                _stop_group(proc)
        except VersionError as exc:
            raise core.SetupError(str(exc)) from exc
        finally:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
            if proc.stdout is not None:
                proc.stdout.close()


def _run_kernel(home, specs, action, remove=()):
    runtime = _runtime_source()
    package = Path(__file__).resolve().parent
    runtime_package = runtime / "rlm"
    bootstrap = (
        "import sys,os,stat,runpy,importlib.util,importlib.machinery\n"
        "if not stat.S_ISCHR(os.lstat('/dev/null').st_mode):\n"
        "    raise RuntimeError('isolated imports require a character-device /dev/null')\n"
        "def _deny_sourceless(*args, **kwargs):\n"
        "    raise ImportError('sourceless bytecode imports are not supported')\n"
        "setattr(importlib.machinery.SourcelessFileLoader, 'get_code', _deny_sourceless)\n"
        "sys.dont_write_bytecode=True;"
        "sys.pycache_prefix='/dev/null';_runtime="
        + repr(str(runtime_package))
        + ";_spec=importlib.util.spec_from_file_location('rlm',"
        + repr(str(runtime_package / "__init__.py"))
        + ",submodule_search_locations=[_runtime]);"
        + "_module=importlib.util.module_from_spec(_spec);"
        + "sys.modules['rlm']=_module;_spec.loader.exec_module(_module);"
        + "runpy.run_module('rlm.repl',run_name='__main__')"
    )
    package_load = (
        "import sys,json,importlib.util;_package="
        + repr(str(package))
        + ";_spec=importlib.util.spec_from_file_location('setup_lib',"
        + repr(str(package / "__init__.py"))
        + ",submodule_search_locations=[_package]);"
        + "_module=importlib.util.module_from_spec(_spec);"
        + "sys.modules['setup_lib']=_module;_spec.loader.exec_module(_module);"
    )
    if action == "combined-inspect":
        root, _ = core._config(home)
        try:
            core._validate_harness(root)
            item = (
                core._read(root, "harness/harness_state.json")
                if root is not None
                else None
            )
            if item is not None and len(item[0]) > MAX_HARNESS_BYTES:
                raise core.SetupError("harness state exceeds size limit")
            encoded = (
                base64.b64encode(item[0]).decode("ascii") if item is not None else None
            )
        finally:
            if root is not None:
                os.close(root)
        cell = (
            package_load
            + "from setup_lib.harness_install import _anonymous_projection;"
            + "_anonymous_projection("
            + repr(encoded)
            + ")"
        )
        kernel_home = "/dev/null"
    else:
        cell = (
            package_load
            + "from setup_lib.harness_install import _runtime_worker;"
            + "_runtime_worker("
            + repr(os.fspath(home))
            + ",json.loads("
            + repr(json.dumps(specs, ensure_ascii=True))
            + "),"
            + repr(action)
            + ","
            + repr([list(item) for item in remove])
            + ")"
        )
        kernel_home = os.fspath(home)
    requests = (
        json.dumps({"type": "execute", "id": "installer", "code": cell})
        + "\n"
        + json.dumps({"type": "shutdown", "id": "shutdown"})
        + "\n"
    )
    env = {
        "HOME": kernel_home,
        # Not the folder of the user: with refinements switched off in its settings,
        # the runtime saves nothing. The worker names the folder of the state itself.
        "PRIME_AGENT_CODING_AGENT_DIR": "/dev/null",
        "PATH": "/usr/bin:/bin",
        "TMPDIR": "/dev/null",
        "TMP": "/dev/null",
        "TEMP": "/dev/null",
        "XDG_CONFIG_HOME": "/dev/null",
        "XDG_CACHE_HOME": "/dev/null",
        "XDG_DATA_HOME": "/dev/null",
        "XDG_STATE_HOME": "/dev/null",
        "PI_OFFLINE": "1",
        "LANG": "C",
    }
    # Ctrl+C would kill the kernel while it holds its lock. So it waits until the
    # entries are written, which takes about a second.
    held = {signal.SIGINT, signal.SIGTERM} if action == "direct" else set()
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, held)
    try:
        code, output = _protocol(
            [sys.executable, "-I", "-B", "-c", bootstrap], requests, env
        )
        frames = [json.loads(line) for line in output.splitlines() if line]
        ready = [f for f in frames if f.get("event") == "ready"]
        done = [
            f for f in frames if f.get("event") == "done" and f.get("id") == "installer"
        ]
        if (
            code != 0
            or len(ready) != 1
            or ready[0].get("protocol") != 3
            or len(done) != 1
            or done[0].get("status") != "ok"
            or any(f.get("event") in ("host_request", "error") for f in frames)
        ):
            raise core.SetupError("harness kernel failed")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise core.SetupError("harness kernel failed") from exc
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
