import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import task_manager as tm


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    fake_user_home = tmp_path / "user-home"
    (fake_user_home / ".codex").mkdir(parents=True)
    (fake_user_home / ".claude").mkdir(parents=True)
    (fake_user_home / ".kimi-code").mkdir(parents=True)
    (fake_user_home / ".gemini").mkdir(parents=True)
    home.mkdir(parents=True)
    monkeypatch.setattr(tm, "_root", lambda: home)
    monkeypatch.setattr(tm, "_JOURNAL_STARTED", False)
    monkeypatch.setattr(tm.Path, "home", staticmethod(lambda: fake_user_home))
    return home, fake_user_home


def test_env_builder_claude_reviewer_sets_claude_code_tmpdir_without_tmpdir_conflict(isolated_env, monkeypatch):
    home, _ = isolated_env
    review_tmp = home / "runtime" / "cli-tasks" / "review-tmp" / ("a" * 32)
    monkeypatch.setenv("TMPDIR", "/tmp/host-hermes-scratch")

    env = tm._environment("claude", review_tmp=review_tmp)
    assert env["CLAUDE_CODE_TMPDIR"] == str(review_tmp)
    assert "TMPDIR" not in env


@pytest.mark.parametrize("cli", ["codex", "kimi", "agy", "opencode"])
def test_env_builder_other_clis_set_tmpdir_for_reviewer(isolated_env, monkeypatch, cli, tmp_path):
    home, _ = isolated_env
    review_tmp = home / "runtime" / "cli-tasks" / "review-tmp" / ("b" * 32)
    monkeypatch.setenv("TMPDIR", "/tmp/host-hermes-scratch")

    kwargs = {"review_tmp": review_tmp}
    if cli == "opencode":
        kwargs["home"] = str(tmp_path / "opencode-home")
        kwargs["openrouter_key"] = "synthetic-key"
    env = tm._environment(cli, **kwargs)
    assert env["TMPDIR"] == str(review_tmp)
    assert "CLAUDE_CODE_TMPDIR" not in env


@pytest.mark.parametrize("cli", ["claude", "codex", "kimi", "agy", "opencode"])
def test_worker_env_unchanged_regression_control(isolated_env, monkeypatch, cli, tmp_path):
    monkeypatch.setenv("TMPDIR", "/tmp/host-worker-tmp")
    kwargs = {}
    if cli == "opencode":
        kwargs["home"] = str(tmp_path / "opencode-home")
        kwargs["openrouter_key"] = "synthetic-key"
    env = tm._environment(cli, **kwargs)
    assert env.get("TMPDIR") == "/tmp/host-worker-tmp"
    assert "CLAUDE_CODE_TMPDIR" not in env


@pytest.mark.parametrize("cli,expected_var", [
    ("claude", "CLAUDE_CODE_TMPDIR"),
    ("codex", "TMPDIR"),
    ("kimi", "TMPDIR"),
    ("agy", "TMPDIR"),
    ("opencode", "TMPDIR"),
])
def test_review_sandbox_command_binds_review_tmp_writable_and_cleans_up(
    isolated_env, tmp_path, cli, expected_var
):
    home, _ = isolated_env
    repo = tmp_path / "repo"
    snapshot = tmp_path / "snapshot"
    repo.mkdir()
    snapshot.mkdir()
    task_id = "c" * 32
    expected_review_tmp = home / "runtime" / "cli-tasks" / "review-tmp" / task_id
    captured = {}

    class Process:
        returncode = 0

        def communicate(self, **_kwargs):
            return "VERDICT: PASS", ""

    def start(command, **kwargs):
        launcher = command[command.index("--executable") + 1]
        captured["command"] = command
        captured["env"] = kwargs.get("env", {})
        captured["script"] = Path(launcher).read_text(encoding="utf-8")
        captured["exists_during_run"] = expected_review_tmp.is_dir()
        captured["mode_during_run"] = (
            stat.S_IMODE(expected_review_tmp.stat().st_mode)
            if expected_review_tmp.exists() else None
        )
        return Process()

    host_tmp = tmp_path / "host-tmp"
    host_tmp.mkdir()
    candidate = {"cli": cli, "model": "test-model", "effort": None, "context": 65536}
    with patch.dict(os.environ, {"AI_MEMORY_AUTH_TOKEN": "mock-token", "TMPDIR": str(host_tmp)}), \
         patch.object(tm.ai_memory_bridge, "_parent_env", return_value={"AI_MEMORY_AUTH_TOKEN": "mock-token"}), \
         patch.object(tm.subprocess, "Popen", side_effect=start), \
         patch.object(tm.shutil, "which", side_effect=lambda name, **_: f"/usr/bin/{name}"), \
         patch.object(tm, "_installed_cli", side_effect=lambda name: f"/usr/bin/{name}"), \
         patch.object(tm, "_opencode_environment_safe", return_value=True), \
         patch.object(tm.ai_memory_bridge, "verify_runtime"), \
         patch.object(tm.ai_memory_bridge, "find_workstream", return_value="a" * 36), \
         patch.object(tm.ai_memory_bridge, "verify_attempt", return_value=2):
        result = tm._run_candidate(
            candidate, "verify", snapshot, "change", task_id, [],
            openrouter_key="synthetic-key" if cli == "opencode" else None,
            role="verify", memory_repo=repo, new_workstream=False,
        )

    assert result["outcome"] == "needs_verification"
    assert captured["exists_during_run"] is True
    assert captured["mode_during_run"] == 0o700
    assert f"--bind {expected_review_tmp} {expected_review_tmp}" in captured["script"]
    assert f"--ro-bind {expected_review_tmp} {expected_review_tmp}" not in captured["script"]
    assert f"--setenv {expected_var} {expected_review_tmp}" in captured["script"]
    assert captured["env"].get(expected_var) == str(expected_review_tmp)
    if cli == "claude":
        assert "TMPDIR" not in captured["env"]
        assert "--setenv TMPDIR" not in captured["script"]
    assert not expected_review_tmp.exists()


def test_worker_sandbox_keeps_default_tmp_behavior(isolated_env, tmp_path):
    home, _ = isolated_env
    repo = tmp_path / "repo"
    repo.mkdir()
    task_id = "d" * 32
    review_tmp = home / "runtime" / "cli-tasks" / "review-tmp" / task_id
    captured = {}

    class Process:
        returncode = 0

        def communicate(self, **_kwargs):
            return "done", ""

    def start(command, **kwargs):
        launcher = command[command.index("--executable") + 1]
        captured["script"] = Path(launcher).read_text(encoding="utf-8")
        captured["env"] = kwargs.get("env", {})
        captured["review_tmp_exists"] = review_tmp.exists()
        return Process()

    host_tmp = tmp_path / "host-tmp"
    host_tmp.mkdir()
    candidate = {"cli": "claude", "model": "claude-sonnet-5-5", "effort": "medium"}
    with patch.dict(os.environ, {"AI_MEMORY_AUTH_TOKEN": "mock-token", "TMPDIR": str(host_tmp)}), \
         patch.object(tm.ai_memory_bridge, "_parent_env", return_value={"AI_MEMORY_AUTH_TOKEN": "mock-token"}), \
         patch.object(tm.subprocess, "Popen", side_effect=start), \
         patch.object(tm.shutil, "which", side_effect=lambda name, **_: f"/usr/bin/{name}"), \
         patch.object(tm.ai_memory_bridge, "verify_runtime"), \
         patch.object(tm.ai_memory_bridge, "find_workstream", return_value="a" * 36), \
         patch.object(tm.ai_memory_bridge, "verify_attempt", return_value=1):
        result = tm._run_candidate(candidate, "implement", repo, "change", task_id, [])

    assert result["outcome"] == "needs_verification"
    assert captured["review_tmp_exists"] is False
    assert "--setenv TMPDIR /tmp" in captured["script"]
    assert "CLAUDE_CODE_TMPDIR" not in captured["env"]
    assert str(review_tmp) not in captured["script"]


def test_stale_cleanup_removes_old_keeps_recent_and_active_and_journals(isolated_env):
    home, _ = isolated_env
    now = 1_800_000_000.0
    review_tmp_root = home / "runtime" / "cli-tasks" / "review-tmp"
    old_tree = review_tmp_root / ("1" * 32)
    recent_tree = review_tmp_root / ("2" * 32)
    active_tree = review_tmp_root / ("3" * 32)

    for tree in (old_tree, recent_tree, active_tree):
        tree.mkdir(parents=True)
        (tree / "scratch.txt").write_text("data", encoding="utf-8")

    old_mtime = now - (25 * 3600)
    recent_mtime = now - (2 * 3600)
    os.utime(old_tree, (old_mtime, old_mtime))
    os.utime(recent_tree, (recent_mtime, recent_mtime))
    os.utime(active_tree, (old_mtime, old_mtime))
    tm._write("3" * 32, {"task_id": "3" * 32, "state": "running"})

    removed = tm._cleanup_stale_review_tmp(now=now)
    assert removed == 1
    assert not old_tree.exists()
    assert recent_tree.exists()
    assert active_tree.exists()

    journal_file = home / "runtime" / "cli-tasks" / "events.log.jsonl"
    events = [json.loads(line) for line in journal_file.read_text(encoding="utf-8").splitlines()]
    cleanup_events = [e for e in events if e.get("kind") == "review_tmp_cleanup"]
    assert len(cleanup_events) == 1
    assert cleanup_events[0]["removed"] == 1


def test_submit_path_invokes_stale_review_tmp_sweep(isolated_env, tmp_path):
    home, _ = isolated_env
    repo = tmp_path / "repo"
    repo.mkdir()
    review_tmp_root = home / "runtime" / "cli-tasks" / "review-tmp"
    old_tree = review_tmp_root / ("9" * 32)
    recent_tree = review_tmp_root / ("8" * 32)
    old_tree.mkdir(parents=True)
    recent_tree.mkdir(parents=True)
    (old_tree / "f").write_text("old", encoding="utf-8")
    (recent_tree / "f").write_text("new", encoding="utf-8")

    now = time.time()
    os.utime(old_tree, (now - 30 * 3600, now - 30 * 3600))
    os.utime(recent_tree, (now - 600, now - 600))

    class FakeThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    with patch.object(tm, "_repo", return_value=repo), \
         patch.object(tm.ai_memory_bridge, "verify_runtime"), \
         patch.object(tm, "_quota", return_value={"fresh": True, "cache": {}}), \
         patch.object(tm, "_subscriptions", return_value=[{"cli": "claude", "model": "claude-opus-5-5", "effort": "high"}]), \
         patch.object(tm, "_installed_models", return_value={}), \
         patch.object(tm, "_worker_capable", side_effect=lambda c: c), \
         patch.object(tm, "_free_models", return_value=[]), \
         patch.object(tm.threading, "Thread", FakeThread):
        result = tm.dispatch({
            "action": "submit",
            "repository": str(repo),
            "task": "inspect repo",
            "mode": "analysis",
            "cli": "claude",
            "acceptance_criteria": [{"type": "git_diff_clean"}],
        })

    assert result["state"] == "queued"
    assert not old_tree.exists()
    assert recent_tree.exists()
    journal_file = home / "runtime" / "cli-tasks" / "events.log.jsonl"
    events = [json.loads(line) for line in journal_file.read_text(encoding="utf-8").splitlines()]
    cleanup_events = [e for e in events if e.get("kind") == "review_tmp_cleanup"]
    assert len(cleanup_events) == 1
    assert cleanup_events[0]["removed"] == 1
