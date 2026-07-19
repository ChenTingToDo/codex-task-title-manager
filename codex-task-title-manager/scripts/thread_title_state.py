#!/usr/bin/env python3
"""Maintain minimal state for safe Codex task-title automation.

This script never reads Codex storage. It stores only task IDs, safe project
labels, old-title digests, sanitized new titles, and timestamps so manual edits
are protected and renames can be audited or recovered.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 2
MAX_STATE_BYTES = 2 * 1024 * 1024
MAX_REQUEST_BYTES = 64 * 1024
MAX_HISTORY_RECORDS = 5000
HISTORY_KEY = "rename_history_by_project"


def default_state_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "CodexTaskTitleManager" / "state.json"
    return Path.home() / ".local" / "share" / "codex-task-title-manager" / "state.json"


def fail(message: str, exit_code: int = 2) -> None:
    print(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
    raise SystemExit(exit_code)


def validate_text(value: Any, field: str, maximum: int) -> str:
    if not isinstance(value, str):
        fail(f"{field} must be a string")
    if any(unicodedata.category(char).startswith("C") for char in value):
        fail(f"{field} contains control or format characters")
    value = value.strip()
    if not value:
        fail(f"{field} must not be empty")
    if len(value) > maximum:
        fail(f"{field} exceeds {maximum} characters")
    return value


def validate_state_text(value: Any, field: str, maximum: int) -> str:
    normalized = validate_text(value, field, maximum)
    if normalized != value:
        fail(f"{field} contains surrounding whitespace")
    return normalized


def validate_timestamp(value: Any, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        fail(f"{field} must be an integer")
    if value < 0:
        fail(f"{field} must be non-negative")
    return value


def title_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def empty_state() -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "revision": 0, "threads": {}, HISTORY_KEY: {}}


def validate_digest(value: Any, field: str) -> str:
    if not isinstance(value, str) or len(value) != 64:
        fail(f"{field} must be a SHA-256 digest")
    try:
        int(value, 16)
    except ValueError:
        fail(f"{field} must be a SHA-256 digest")
    return value


def validate_history(data: dict[str, Any], schema_version: int) -> None:
    history = data.get(HISTORY_KEY, {})
    if not isinstance(history, dict):
        fail(f"state {HISTORY_KEY} must be an object")
    for project_label, records in history.items():
        validator = validate_text if schema_version == 1 else validate_state_text
        validator(project_label, "history project label", 128)
        if not isinstance(records, list):
            fail(f"history for project {project_label!r} must be an array")
        for record in records:
            if not isinstance(record, dict):
                fail(f"history for project {project_label!r} contains an invalid entry")
            expected_fields = {
                "thread_id", "new_title", "thread_updated_at", "renamed_at",
                "old_title" if schema_version == 1 else "old_title_sha256",
            }
            if set(record) != expected_fields:
                fail(f"history for project {project_label!r} contains unexpected fields")
            validator(record.get("thread_id"), "history thread_id", 256)
            validator(record.get("new_title"), "history new_title", 512)
            if schema_version == 1:
                validate_text(record.get("old_title"), "history old_title", 512)
            else:
                validate_digest(record.get("old_title_sha256"), "history old_title_sha256")
            for field in ("thread_updated_at", "renamed_at"):
                validate_timestamp(record.get(field), f"history {field}")


def validate_threads(data: dict[str, Any], schema_version: int) -> None:
    threads = data.get("threads")
    if not isinstance(threads, dict):
        fail("state threads must be an object")
    for thread_id, record in threads.items():
        validator = validate_text if schema_version == 1 else validate_state_text
        validator(thread_id, "state thread_id", 256)
        if not isinstance(record, dict):
            fail(f"invalid record for thread {thread_id}")
        expected_fields = {
            "last_auto_title" if schema_version == 1 else "last_auto_title_sha256",
            "last_processed_updated_at",
            "last_processed_at",
        }
        if schema_version == 1 and "previous_title" in record:
            expected_fields.add("previous_title")
        if set(record) != expected_fields:
            fail(f"record for thread {thread_id} contains unexpected fields")
        if schema_version == 1:
            validate_text(record.get("last_auto_title"), "state last_auto_title", 512)
            if "previous_title" in record:
                validate_text(record.get("previous_title"), "state previous_title", 512)
        else:
            validate_digest(record.get("last_auto_title_sha256"), "state last_auto_title_sha256")
        validate_timestamp(record.get("last_processed_updated_at"), "state last_processed_updated_at")
        validate_timestamp(record.get("last_processed_at"), "state last_processed_at")


def migrate_v1(data: dict[str, Any]) -> dict[str, Any]:
    migrated = empty_state()
    for thread_id, record in data["threads"].items():
        clean_thread_id = validate_text(thread_id, "state thread_id", 256)
        if clean_thread_id in migrated["threads"]:
            fail("legacy thread IDs collide after normalization")
        clean_auto_title = validate_text(record["last_auto_title"], "state last_auto_title", 512)
        migrated["threads"][clean_thread_id] = {
            "last_auto_title_sha256": title_digest(clean_auto_title),
            "last_processed_updated_at": record["last_processed_updated_at"],
            "last_processed_at": record["last_processed_at"],
    }
    for project_label, records in data.get(HISTORY_KEY, {}).items():
        clean_project_label = validate_text(project_label, "history project label", 128)
        if clean_project_label in migrated[HISTORY_KEY]:
            fail("legacy project labels collide after normalization")
        migrated_records = []
        for record in records:
            migrated_records.append(
                {
                    "thread_id": validate_text(record["thread_id"], "history thread_id", 256),
                    "old_title_sha256": title_digest(
                        validate_text(record["old_title"], "history old_title", 512)
                    ),
                    "new_title": validate_text(record["new_title"], "history new_title", 512),
                    "thread_updated_at": record["thread_updated_at"],
                    "renamed_at": record["renamed_at"],
                }
            )
        migrated[HISTORY_KEY][clean_project_label] = migrated_records
    return migrated


def load_state(path: Path) -> tuple[dict[str, Any], bool]:
    if not path.exists():
        return empty_state(), False
    try:
        if path.stat().st_size > MAX_STATE_BYTES:
            fail(f"state file is larger than {MAX_STATE_BYTES} bytes")
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        fail("cannot read state file")
    except (UnicodeError, json.JSONDecodeError):
        fail("state file is not valid UTF-8 JSON")
    if not isinstance(data, dict) or data.get("schema_version") not in (1, SCHEMA_VERSION):
        fail("unsupported or missing state schema_version")
    schema_version = data["schema_version"]
    expected_top_level = {"schema_version", "threads", HISTORY_KEY}
    if schema_version == SCHEMA_VERSION:
        expected_top_level.add("revision")
    if set(data) - expected_top_level or (
        schema_version == SCHEMA_VERSION and set(data) != expected_top_level
    ):
        fail("state contains unexpected top-level fields")
    if schema_version == SCHEMA_VERSION:
        validate_timestamp(data.get("revision"), "state revision")
    validate_threads(data, schema_version)
    validate_history(data, schema_version)
    if schema_version == 1:
        return migrate_v1(data), True
    return data, False


def save_state(path: Path, state: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        fail("cannot create state directory")
    history_count = sum(len(records) for records in state[HISTORY_KEY].values())
    if history_count > MAX_HISTORY_RECORDS:
        fail(f"history exceeds {MAX_HISTORY_RECORDS} records")
    expected_revision = state["revision"]
    next_state = dict(state)
    next_state["revision"] = expected_revision + 1
    payload = json.dumps(next_state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if len(payload.encode("utf-8")) > MAX_STATE_BYTES:
        fail(f"state would exceed {MAX_STATE_BYTES} bytes")
    lock_path = path.with_name(path.name + ".lock")
    lock_fd: int | None = None
    try:
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        lock_payload = json.dumps(
            {"pid": os.getpid(), "created_at": int(time.time())}, sort_keys=True
        ).encode("ascii")
        os.write(lock_fd, lock_payload)
        os.fsync(lock_fd)
        os.close(lock_fd)
        lock_fd = None
    except FileExistsError:
        fail("state is busy; do not run title maintenance concurrently")
    except OSError:
        if lock_fd is not None:
            try:
                os.close(lock_fd)
            except OSError:
                pass
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
        fail("cannot acquire state lock")
    temp_name: str | None = None
    try:
        current_revision = 0
        if path.exists():
            try:
                current_data = json.loads(path.read_text(encoding="utf-8"))
                current_revision = current_data.get("revision", 0)
            except (OSError, UnicodeError, json.JSONDecodeError, AttributeError):
                fail("cannot verify current state revision")
        if current_revision != expected_revision:
            fail("state changed concurrently; retry from a fresh read")
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            prefix="state-",
            suffix=".tmp",
            dir=path.parent,
            delete=False,
        ) as handle:
            temp_name = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        state.clear()
        state.update(next_state)
    except OSError:
        if temp_name:
            try:
                Path(temp_name).unlink(missing_ok=True)
            except OSError:
                pass
        fail("cannot write state atomically")
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def status_command(args: argparse.Namespace, state: dict[str, Any]) -> dict[str, Any]:
    thread_id = validate_text(args.thread_id, "thread_id", 256)
    current_title = validate_text(args.current_title, "current_title", 512)
    updated_at = validate_timestamp(args.updated_at, "updated_at")
    record = state["threads"].get(thread_id)
    if record is None:
        decision = "unmanaged"
        reason = "no prior automatic rename is recorded"
    elif not isinstance(record, dict) or not isinstance(record.get("last_auto_title_sha256"), str):
        fail(f"invalid record for thread {thread_id}")
    elif title_digest(current_title) != record["last_auto_title_sha256"]:
        decision = "manual-title-protected"
        reason = "current title differs from the last verified automatic title"
    elif (
        not isinstance(record.get("last_processed_updated_at"), int)
        or isinstance(record.get("last_processed_updated_at"), bool)
        or record["last_processed_updated_at"] < 0
    ):
        fail(f"invalid last_processed_updated_at for thread {thread_id}")
    elif updated_at <= record["last_processed_updated_at"]:
        decision = "unchanged-since-auto-rename"
        reason = "task activity has not advanced since the last verified rename"
    else:
        decision = "reactivated"
        reason = "task activity advanced after the last verified rename"
    return {
        "ok": True,
        "thread_id": thread_id,
        "decision": decision,
        "reason": reason,
        "record": record,
    }


def record_command(args: argparse.Namespace, state: dict[str, Any], path: Path) -> dict[str, Any]:
    thread_id = validate_text(args.thread_id, "thread_id", 256)
    project_label = validate_text(args.project_label, "project_label", 128)
    old_title = validate_text(args.old_title, "old_title", 512)
    new_title = validate_text(args.new_title, "new_title", 512)
    updated_at = validate_timestamp(args.updated_at, "updated_at")
    processed_at = validate_timestamp(
        args.processed_at if args.processed_at is not None else int(time.time()), "processed_at"
    )
    state["threads"][thread_id] = {
        "last_auto_title_sha256": title_digest(new_title),
        "last_processed_updated_at": updated_at,
        "last_processed_at": processed_at,
    }
    history_entry = {
        "thread_id": thread_id,
        "old_title_sha256": title_digest(old_title),
        "new_title": new_title,
        "thread_updated_at": updated_at,
        "renamed_at": processed_at,
    }
    project_history = state[HISTORY_KEY].setdefault(project_label, [])
    duplicate = any(
        entry.get("thread_id") == thread_id
        and entry.get("old_title_sha256") == title_digest(old_title)
        and entry.get("new_title") == new_title
        and entry.get("thread_updated_at") == updated_at
        for entry in project_history
    )
    if not duplicate:
        project_history.append(history_entry)
    save_state(path, state)
    return {
        "ok": True,
        "thread_id": thread_id,
        "project_label": project_label,
        "decision": "recorded",
        "history_appended": not duplicate,
    }


def adopt_command(args: argparse.Namespace, state: dict[str, Any], path: Path) -> dict[str, Any]:
    thread_id = validate_text(args.thread_id, "thread_id", 256)
    current_title = validate_text(args.current_title, "current_title", 512)
    updated_at = validate_timestamp(args.updated_at, "updated_at")
    processed_at = validate_timestamp(
        args.processed_at if args.processed_at is not None else int(time.time()), "processed_at"
    )
    state["threads"][thread_id] = {
        "last_auto_title_sha256": title_digest(current_title),
        "last_processed_updated_at": updated_at,
        "last_processed_at": processed_at,
    }
    save_state(path, state)
    return {"ok": True, "thread_id": thread_id, "decision": "adopted"}


def show_command(state: dict[str, Any], path: Path) -> dict[str, Any]:
    return {
        "ok": True,
        "schema_version": state["schema_version"],
        "thread_count": len(state["threads"]),
        "threads": state["threads"],
        HISTORY_KEY: state[HISTORY_KEY],
    }


def history_command(args: argparse.Namespace, state: dict[str, Any], path: Path) -> dict[str, Any]:
    history = state[HISTORY_KEY]
    if args.project_label is not None:
        project_label = validate_text(args.project_label, "project_label", 128)
        projects = {project_label: history.get(project_label, [])}
    else:
        projects = dict(sorted(history.items()))
    if args.old_title is not None:
        old_title = validate_text(args.old_title, "old_title", 512)
        digest = title_digest(old_title)
        projects = {
            project_label: [
                record for record in records if record.get("old_title_sha256") == digest
            ]
            for project_label, records in projects.items()
        }
    return {
        "ok": True,
        "project_count": sum(bool(records) for records in projects.values()),
        "rename_count": sum(len(records) for records in projects.values()),
        "projects": projects,
    }


def migrate_command(state: dict[str, Any], path: Path, needs_migration: bool) -> dict[str, Any]:
    if not needs_migration:
        return {"ok": True, "decision": "already-current", "schema_version": SCHEMA_VERSION}
    save_state(path, state)
    return {"ok": True, "decision": "migrated", "schema_version": SCHEMA_VERSION}


def read_request() -> dict[str, Any]:
    raw = sys.stdin.buffer.readline(MAX_REQUEST_BYTES + 1)
    if len(raw) > MAX_REQUEST_BYTES:
        fail(f"request exceeds {MAX_REQUEST_BYTES} bytes")
    try:
        request = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as error:
        fail(f"cannot read valid UTF-8 JSON request: {error}")
    if not isinstance(request, dict):
        fail("request must be a JSON object")
    return request


def request_command(
    state: dict[str, Any], path: Path, needs_migration: bool
) -> dict[str, Any]:
    request = read_request()
    command = request.get("command")
    allowed_fields = {
        "status": {"command", "thread_id", "current_title", "updated_at"},
        "record": {
            "command", "thread_id", "project_label", "old_title", "new_title",
            "updated_at", "processed_at",
        },
        "adopt": {"command", "thread_id", "current_title", "updated_at", "processed_at"},
        "history": {"command", "project_label", "old_title"},
        "show": {"command"},
        "migrate": {"command"},
    }
    required_fields = {
        "status": {"thread_id", "current_title", "updated_at"},
        "record": {"thread_id", "project_label", "old_title", "new_title", "updated_at"},
        "adopt": {"thread_id", "current_title", "updated_at"},
        "history": set(),
        "show": set(),
        "migrate": set(),
    }
    if not isinstance(command, str):
        fail("request command must be a string")
    if command not in allowed_fields:
        fail("request command must be status, record, adopt, history, show, or migrate")
    unexpected = set(request) - allowed_fields[command]
    if unexpected:
        fail(f"request contains unexpected fields: {', '.join(sorted(unexpected))}")
    missing = required_fields[command] - set(request)
    if missing:
        fail(f"request is missing required fields: {', '.join(sorted(missing))}")
    args = argparse.Namespace(**{key: value for key, value in request.items() if key != "command"})
    if command == "status":
        return status_command(args, state)
    if command == "record":
        if not hasattr(args, "processed_at"):
            args.processed_at = None
        return record_command(args, state, path)
    if command == "adopt":
        if not hasattr(args, "processed_at"):
            args.processed_at = None
        return adopt_command(args, state, path)
    if command == "history":
        if not hasattr(args, "project_label"):
            args.project_label = None
        if not hasattr(args, "old_title"):
            args.old_title = None
        return history_command(args, state, path)
    if command == "migrate":
        return migrate_command(state, path, needs_migration)
    return show_command(state, path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-file", type=Path, default=default_state_path())
    subparsers = parser.add_subparsers(dest="command", required=True)

    status = subparsers.add_parser("status", help="classify a task without changing state")
    status.add_argument("--thread-id", required=True)
    status.add_argument("--current-title", required=True)
    status.add_argument("--updated-at", required=True, type=int)

    record = subparsers.add_parser("record", help="record a verified automatic rename")
    record.add_argument("--thread-id", required=True)
    record.add_argument("--project-label", required=True)
    record.add_argument("--old-title", required=True)
    record.add_argument("--new-title", required=True)
    record.add_argument("--updated-at", required=True, type=int)
    record.add_argument("--processed-at", type=int)

    adopt = subparsers.add_parser("adopt", help="explicitly resume management from the current title")
    adopt.add_argument("--thread-id", required=True)
    adopt.add_argument("--current-title", required=True)
    adopt.add_argument("--updated-at", required=True, type=int)
    adopt.add_argument("--processed-at", type=int)

    subparsers.add_parser("request", help="read one UTF-8 JSON request from stdin")
    subparsers.add_parser("migrate", help="privacy-minimize a validated schema-v1 state file")
    subparsers.add_parser("show", help="show state for auditing")
    history = subparsers.add_parser("history", help="show old and new titles grouped by project")
    history.add_argument("--project-label")
    history.add_argument("--old-title", help="match a remembered old title without storing it in plaintext")
    return parser


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = build_parser().parse_args()
    try:
        state_path = args.state_file.expanduser().resolve()
    except (OSError, RuntimeError):
        fail("cannot resolve state path")
    state, needs_migration = load_state(state_path)
    if args.command == "status":
        result = status_command(args, state)
    elif args.command == "record":
        result = record_command(args, state, state_path)
    elif args.command == "adopt":
        result = adopt_command(args, state, state_path)
    elif args.command == "history":
        result = history_command(args, state, state_path)
    elif args.command == "request":
        result = request_command(state, state_path, needs_migration)
    elif args.command == "migrate":
        result = migrate_command(state, state_path, needs_migration)
    else:
        result = show_command(state, state_path)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        fail("interrupted", 130)
