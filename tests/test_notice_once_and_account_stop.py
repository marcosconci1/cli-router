"""Regression tests for notice-once concurrency and ledger-derived account_stop."""
from __future__ import annotations

import json
import sys
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import task_manager as tm


D93A0452_FINAL_ASSISTANT_EVENT = (
    "Claude Code can't use your Claude subscription, usually because a payment is past due . "
    "Pay or renew at https://claude.ai/settings/billing"
)


def _run_failed_worker(tmp_path: Path, outcome: dict, *, ledger_events: list[dict] | None = None,
                       ledger_error: Exception | None = None, memory_mode: str = "managed") -> dict:
    task_id = uuid.uuid4().hex
    repo = tmp_path / f"repo-{task_id}"
    repo.mkdir()
    candidates = [
        {"cli": "claude", "model": "claude-sonnet-5-5", "effort": "high"},
        {"cli": "codex", "model": "gpt-5.4", "effort": "high"},
    ]
    checks = {
        "checks": {"diff": {"ok": False}},
        "changed_files": [],
        "head_unchanged": True,
    }

    def fake_command(args, _cwd, timeout=20):
        if args and args[0] == "workstream-search":
            if ledger_error is not None:
                raise ledger_error
            return json.dumps(ledger_events or [])
        raise AssertionError(f"unexpected ai-memory command: {args}")

    with patch.object(tm, "_root", return_value=tmp_path / "home"), \
         patch.object(tm, "_lock_path", return_value=tmp_path / f"{task_id}.lock"), \
         patch.object(tm, "_candidate_has_quota", return_value=True), \
         patch.object(tm, "_git_readonly", return_value=SimpleNamespace(stdout="head")), \
         patch.object(tm, "_git_changed_paths", return_value=[]), \
         patch.object(tm, "_path_digests", return_value={}), \
         patch.object(tm, "_independent_checks", return_value=checks), \
         patch.object(tm.ai_memory_bridge, "verify_runtime"), \
         patch.object(tm.ai_memory_bridge, "_command", side_effect=fake_command), \
         patch.object(tm, "_run_candidate", return_value=outcome) as run_mock, \
         patch.object(tm, "_notify_error_if_needed"):
        tm._write(task_id, {"task_id": task_id, "state": "queued", "ai_memory": {"mode": memory_mode}})
        tm._worker(task_id, repo, "task", "change", [], candidates, None)
        data = tm._read(task_id)
    assert data is not None
    data["_run_call_count"] = run_mock.call_count
    return data


def test_notice_once_concurrent_observers_post_exactly_once(tmp_path):
    """Two threads entering the notification path concurrently must produce exactly one post."""
    task_id = uuid.uuid4().hex
    with patch.object(tm, "_root", return_value=tmp_path / "home"), \
         patch.object(tm, "_load_modular_config", return_value={"notify-errors": True}):
        data = {
            "task_id": task_id,
            "state": "blocked",
            "phase": "blocked",
            "message": "worker stopped for a non-retryable route or environment failure",
        }
        tm._write(task_id, data)

        posts: list[tuple[str, str | None]] = []
        posts_lock = threading.Lock()
        first_entered_post = threading.Event()
        release_post = threading.Event()

        def blocking_post_and_edit(message: str, tid: str | None = None, **kwargs):
            with posts_lock:
                posts.append((message, tid))
                if len(posts) >= 2:
                    release_post.set()
            first_entered_post.set()
            release_post.wait(timeout=2.0)
            return SimpleNamespace(message_id=f"msg-{len(posts)}")

        def first_observer():
            if not data.get("error_notified"):
                tm._notify_error_if_needed(data)

        def second_observer():
            first_entered_post.wait(timeout=2.0)
            try:
                if not data.get("error_notified"):
                    tm._notify_error_if_needed(data)
            finally:
                release_post.set()

        with patch.object(tm.hermes_adapter, "post_and_edit", side_effect=blocking_post_and_edit):
            t1 = threading.Thread(target=first_observer)
            t2 = threading.Thread(target=second_observer)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

        assert len(posts) == 1
        assert data.get("error_notified") is True
        persisted = tm._read(task_id)
        assert persisted is not None and persisted.get("error_notified") is True


def test_notice_once_keeps_flag_and_records_warning_on_post_failure(tmp_path):
    """If post_and_edit fails, error_notified stays set, a route warning is recorded, and no re-post occurs."""
    task_id = uuid.uuid4().hex
    with patch.object(tm, "_root", return_value=tmp_path / "home"), \
         patch.object(tm, "_load_modular_config", return_value={"notify-errors": True}):
        data = {
            "task_id": task_id,
            "state": "blocked",
            "phase": "blocked",
            "message": "blocked task",
        }
        tm._write(task_id, data)
        calls = []

        def failing_post(message: str, tid: str | None = None, **kwargs):
            calls.append((message, tid))
            raise RuntimeError("gateway timeout")

        with patch.object(tm.hermes_adapter, "post_and_edit", side_effect=failing_post):
            tm._notify_error_if_needed(data)
            tm._notify_error_if_needed(data)

        assert len(calls) == 1
        assert data.get("error_notified") is True
        assert "notification delivery failed (RuntimeError)" in (data.get("route_warnings") or [])


def test_account_stop_from_ledger_golden_fixture_d93a0452(tmp_path):
    """Golden fixture from task d93a0452: empty stdout/stderr + billing failure in final assistant ledger event."""
    stream_id = str(uuid.uuid4())
    ledger_events = [
        {"sequence": 1, "agent": "claude", "kind": "message", "role": "user",
         "content": "Code task d93a0452 attempt 1. Fix bug."},
        {"sequence": 2, "agent": "claude", "kind": "tool_call", "role": "assistant",
         "content": "Read file"},
        {"sequence": 3, "agent": "claude", "kind": "message", "role": "assistant",
         "content": D93A0452_FINAL_ASSISTANT_EVENT},
    ]
    outcome = {
        "outcome": "failed",
        "returncode": 1,
        "stdout": "",
        "stderr": "",
        "reason": "saved 3 new event(s)",
        "ai_memory": {
            "workstream_id": stream_id,
            "workstream_name": "code-task-d93a0452",
            "latest_sequence": 3,
        },
    }
    data = _run_failed_worker(tmp_path, outcome, ledger_events=ledger_events)
    assert data["state"] == "blocked"
    assert data["_run_call_count"] == 1
    assert data["attempts"][0]["outcome"] == "account_stop"
    assert "payment is past due" in data["attempts"][0]["reason"]
    assert "account-wide authentication or quota failure; stopped" in data["message"]
    assert "payment is past due" in data["message"]
    assert len(data["message"]) <= 300


def test_ordinary_compile_error_in_ledger_falls_through_unchanged(tmp_path):
    """Control: a failed attempt whose final assistant ledger event is an ordinary compile error never becomes account_stop."""
    stream_id = str(uuid.uuid4())
    ledger_events = [
        {"sequence": 1, "agent": "claude", "kind": "message", "role": "user",
         "content": "Code task control attempt 1."},
        {"sequence": 2, "agent": "claude", "kind": "message", "role": "assistant",
         "content": "SyntaxError: invalid syntax in module.py line 14; compilation failed with exit code 1."},
    ]
    outcome = {
        "outcome": "failed",
        "returncode": 1,
        "stdout": "",
        "stderr": "",
        "reason": "saved 2 new event(s)",
        "ai_memory": {
            "workstream_id": stream_id,
            "workstream_name": "code-task-control",
            "latest_sequence": 2,
        },
    }
    data = _run_failed_worker(tmp_path, outcome, ledger_events=ledger_events)
    assert data["state"] == "blocked"
    assert data["attempts"][0]["outcome"] == "failed"
    assert data["message"] == "worker stopped for a non-retryable route or environment failure"


def test_no_workstream_reference_falls_through_unchanged(tmp_path):
    """Failed attempt without a workstream_id reference falls through unchanged without querying the ledger."""
    outcome_without_id = {
        "outcome": "failed",
        "returncode": 1,
        "stdout": "",
        "stderr": "",
        "reason": "saved 1 new event(s)",
        "ai_memory": {"workstream_name": "code-task-no-id", "latest_sequence": 1},
    }
    data = _run_failed_worker(
        tmp_path, outcome_without_id,
        ledger_error=AssertionError("ledger should not be queried when workstream_id is absent"),
    )
    assert data["state"] == "blocked"
    assert data["attempts"][0]["outcome"] == "failed"
    assert data["message"] == "worker stopped for a non-retryable route or environment failure"
    assert not data.get("route_warnings")


def test_ledger_read_error_fails_open_and_records_route_warning(tmp_path):
    """Ledger read failure must fail-open, record a route warning, and fall through without escaping."""
    stream_id = str(uuid.uuid4())
    outcome = {
        "outcome": "failed",
        "returncode": 1,
        "stdout": "",
        "stderr": "",
        "reason": "saved 3 new event(s)",
        "ai_memory": {
            "workstream_id": stream_id,
            "workstream_name": "code-task-err",
            "latest_sequence": 3,
        },
    }
    data = _run_failed_worker(
        tmp_path, outcome,
        ledger_error=tm.ai_memory_bridge.AiMemoryError("ai-memory request failed; task baton was not confirmed"),
    )
    assert data["state"] == "blocked"
    assert data["attempts"][0]["outcome"] == "failed"
    assert data["message"] == "worker stopped for a non-retryable route or environment failure"
    assert any("AiMemoryError" in w for w in (data.get("route_warnings") or []))
