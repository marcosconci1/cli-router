"""AGY participates fully in managed ai-memory attempts and handoffs."""
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch, call

import pytest

import sys
from contextlib import ExitStack
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import task_manager as tm


AGY = {"cli": "agy", "provider": "antigravity", "model": "gemini-3.8-flash-low", "effort": "low"}
CODEX = {"cli": "codex", "provider": "openai-codex", "model": "gpt-6-luna", "effort": "low"}
KIMI = {"cli": "kimi", "provider": "kimi", "model": "kimi-for-coding", "effort": None}
TASK_ID = "a" * 32


def test_agy_candidate_memory_mode():
    agy = dict(AGY)
    with patch.object(tm.shutil, "which", return_value="/usr/bin/bwrap"):
        assert agy in tm._worker_capable([agy])
    assert tm._candidate_memory_mode(agy, "managed") == "managed"
    assert tm._candidate_memory_mode(CODEX, "managed") == "managed"
    assert tm._candidate_memory_mode(agy, "standalone") == "standalone"


def test_agy_success_is_recorded_with_managed_memory(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    checks = {"checks": {"diff": {"ok": True}}, "changed_files": ["change.py"],
              "head_unchanged": False}
    with patch.object(tm, "_root", return_value=tmp_path / "state"), \
         patch.object(tm, "_lock_path", return_value=tmp_path / "repo.lock"), \
         patch.object(tm, "_candidate_has_quota", return_value=True), \
         patch.object(tm, "_git_readonly", return_value=SimpleNamespace(stdout="head")), \
         patch.object(tm, "_git_changed_paths", return_value=[]), \
         patch.object(tm, "_path_digests", return_value={}), \
         patch.object(tm, "_independent_checks", return_value=checks), \
         patch.object(tm, "_acceptance", return_value={"passed": True}), \
         patch.object(tm, "_independent_review_enabled", return_value=False), \
         patch.object(tm.ai_memory_bridge, "verify_runtime"), \
         patch.object(tm.ai_memory_bridge, "verify_attempt", return_value=1), \
         patch.object(tm, "_run_candidate", return_value={
             "outcome": "needs_verification", "summary": "done",
             "ai_memory": {"workstream_id": "stream", "sequence": 1},
         }) as run:
        tm._write(TASK_ID, {"task_id": TASK_ID, "state": "queued", "ai_memory": {"mode": "managed"}})
        tm._worker(TASK_ID, repo, "inspect and fix", "change", [], [AGY], None)
        result = tm._read(TASK_ID)
    assert result["state"] == "completed"
    assert run.call_args.kwargs["memory_mode"] == "managed"
    attempt = result["attempts"][0]
    assert attempt["outcome"] == "verified"
    assert attempt["memory_policy"] == "managed"
    assert attempt["ai_memory"] == {"workstream_id": "stream", "sequence": 1}
    assert result["ai_memory"]["last_attempt_marker"] == f"Code task {TASK_ID} attempt 1"


def test_agy_worker_failure_hands_off_to_subsequent_candidate(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    checks = {"checks": {"diff": {"ok": True}}, "changed_files": ["change.py"],
              "head_unchanged": False}
    with patch.object(tm, "_root", return_value=tmp_path / "state"), \
         patch.object(tm, "_lock_path", return_value=tmp_path / "repo.lock"), \
         patch.object(tm, "_candidate_has_quota", return_value=True), \
         patch.object(tm, "_git_readonly", return_value=SimpleNamespace(stdout="head")), \
         patch.object(tm, "_git_changed_paths", return_value=[]), \
         patch.object(tm, "_path_digests", return_value={}), \
         patch.object(tm, "_independent_checks", return_value=checks), \
         patch.object(tm, "_acceptance", return_value={"passed": True}), \
         patch.object(tm, "_independent_review_enabled", return_value=False), \
         patch.object(tm.ai_memory_bridge, "verify_runtime"), \
         patch.object(tm.ai_memory_bridge, "verify_attempt", return_value=1), \
         patch.object(tm.ai_memory_bridge, "read_context_with_wait",
                      return_value=(f"Code task {TASK_ID} attempt 1", 1)) as read_context, \
         patch.object(tm, "_jev_handoff", return_value=True) as handoff, \
         patch.object(tm, "_run_candidate", side_effect=[
             {"outcome": "quota_limited", "ai_memory": {"workstream_id": "stream", "sequence": 1}},
             {"outcome": "needs_verification", "summary": "done",
              "ai_memory": {"workstream_id": "stream", "sequence": 2}},
         ]) as run:
        tm._write(TASK_ID, {"task_id": TASK_ID, "state": "queued", "ai_memory": {"mode": "managed"}})
        tm._worker(TASK_ID, repo, "inspect and fix", "change", [], [AGY, CODEX], None)
        result = tm._read(TASK_ID)

    assert result["state"] == "completed"
    assert run.call_count == 2
    assert [call.args[0]["cli"] for call in run.call_args_list] == ["agy", "codex"]
    read_context.assert_called_with(
        repo, "stream", required_marker=f"Code task {TASK_ID} attempt 1")
    handoff.assert_called_once()


def test_agy_review_failure_rotates_to_next_reviewer(tmp_path):
    routes = [AGY, CODEX, KIMI]
    task_id = "b" * 32
    with patch.object(tm, "_candidate_has_quota", return_value=True), \
         patch.object(tm, "_jev_choose", side_effect=lambda _task, candidates, **_kwargs: candidates), \
         patch.object(tm, "_run_candidate", side_effect=[
             {"outcome": "quota_limited", "ai_memory": {"workstream_id": "stream"}},
             {"outcome": "needs_verification", "summary": "VERDICT: PASS",
              "ai_memory": {"workstream_id": "stream"}},
             {"outcome": "needs_verification", "summary": "VERDICT: PASS",
              "ai_memory": {"workstream_id": "stream"}},
         ]) as run, \
         patch.object(tm.ai_memory_bridge, "read_context_with_wait",
                      return_value=(f"Code task {task_id} attempt 1", 1)) as read_context:
        review = tm._external_verification(task_id, tmp_path, "review", [], routes, CODEX, None, 1,
                                           memory_mode="managed")
    assert run.call_count == 3
    assert [call.args[0]["cli"] for call in run.call_args_list] == ["agy", "codex", "kimi"]
    assert review["passed"] is True
    assert review["complete"] is True
    read_context.assert_called_once_with(
        tmp_path, "stream", required_marker=f"Code task {task_id} attempt 1")


def test_agy_fail_verdict_triggers_repair_worker(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    checks = {"checks": {"diff": {"ok": True}}, "changed_files": ["change.py"],
              "head_unchanged": False}
    routes = [CODEX, AGY, KIMI]
    with patch.object(tm, "_root", return_value=tmp_path / "state"), \
         patch.object(tm, "_lock_path", return_value=tmp_path / "repo.lock"), \
         patch.object(tm, "_candidate_has_quota", return_value=True), \
         patch.object(tm, "_git_readonly", return_value=SimpleNamespace(stdout="head")), \
         patch.object(tm, "_git_changed_paths", return_value=[]), \
         patch.object(tm, "_path_digests", return_value={}), \
         patch.object(tm, "_independent_checks", return_value=checks), \
         patch.object(tm, "_acceptance", return_value={"passed": True}), \
         patch.object(tm.ai_memory_bridge, "verify_runtime"), \
         patch.object(tm.ai_memory_bridge, "verify_attempt", return_value=1), \
         patch.object(tm, "_external_verification", return_value={
             "passed": False, "failed": True, "summary": "VERDICT: FAIL", "reviews": [],
         }), \
         patch.object(tm.ai_memory_bridge, "read_context_with_wait",
                      return_value=(f"Code task {TASK_ID} attempt 1", 1)), \
         patch.object(tm, "_jev_handoff", return_value=True), \
         patch.object(tm, "_run_candidate", side_effect=[
             {"outcome": "needs_verification", "summary": "attempt 1 implemented",
              "ai_memory": {"workstream_id": "stream", "sequence": 1}},
             {"outcome": "needs_verification", "summary": "attempt 2 fixed",
              "ai_memory": {"workstream_id": "stream", "sequence": 2}},
         ]) as run:
        # Second run should verify without external review
        with patch.object(tm, "_independent_review_enabled", side_effect=[True, False]):
            tm._write(TASK_ID, {"task_id": TASK_ID, "state": "queued", "ai_memory": {"mode": "managed"}})
            tm._worker(TASK_ID, repo, "inspect and fix", "change", [], routes, None)
            result = tm._read(TASK_ID)

    assert run.call_count == 2
    assert len(result["attempts"]) == 2
    assert result["attempts"][0]["outcome"] == "failed_verification"
    assert result["attempts"][1]["outcome"] == "verified"
    assert result["state"] == "completed"


@pytest.mark.parametrize("returncode", [0, 1])
@pytest.mark.parametrize("carbon_available", [False, True])
def test_model_discovery_lists_agy_models(returncode, carbon_available):
    listing = (
        "Fetching available models...\n"
        "gemini-3.8-flash-low\tFast\n"
        "gemini-4-argon-high\tDeep\n"
        "gemini-4-neon-xhigh\tNeon\n"
        "gemini-4-hydrogen-medium\tHydrogen\n"
        "gemini-4-neon-high-preview\tUnsupported variant\n"
        "gemini-4-carbon-high-preview\tUnsupported variant\n"
        "claude-opus-5-5-high\tClaude\n"
        "gemini-pro-orchestrator-neon\tOrchestrator\n"
    )
    if carbon_available:
        listing += "gemini-4-carbon-high\tCarbon\n"
    with patch.object(tm.shutil, "which", side_effect=lambda name, *a, **k: "/usr/bin/agy" if name == "agy" else None), \
         patch.object(tm, "_installed_cli", return_value=None), \
         patch.object(tm.subprocess, "run", return_value=SimpleNamespace(stdout=listing, returncode=returncode)):
        models = tm._installed_models()
    expected = {"gemini-3.8-flash-low": ["low"], "gemini-4-argon-high": ["high"],
                "gemini-4-neon-xhigh": ["xhigh"], "gemini-4-hydrogen-medium": ["medium"]}
    if carbon_available:
        expected["gemini-4-carbon-high"] = ["high"]
    assert models["agy"] == (expected if returncode == 0 else {})


def test_agy_shared_quota_offers_all_discovered_variants_to_jev(tmp_path, monkeypatch):
    config = tmp_path / "cli-router.yaml"
    config.write_text("cli-router:\n  jev: true\n  quota-reserve: 20\n")
    monkeypatch.setenv("CLI_ROUTER_CONFIG", str(config))
    new_models = {f"gemini-4-{family}-{effort}": [effort]
                  for family in ("neon", "hydrogen", "carbon") for effort in ("low", "medium", "high", "xhigh")}
    installed = {"agy": {"gemini-4-argon-high": ["high"], "gemini-3.8-flash-low": ["low"], **new_models}}
    window = {"used_percent": 10}
    accounts = [{"label": label, "shared_pool_id": "shared", "windows": [window]}
                for label in ("primary", "alias")]
    quota = {"fresh": True, "cache": {"providers": {"antigravity": {"accounts": accounts}}}}
    candidates = tm._subscriptions(quota, installed)
    assert len(candidates) == len(installed["agy"])
    assert all(candidate["account"] == "primary" for candidate in candidates)

    service = Mock()
    service.run.return_value = {"ok": True, "answers": {"route": {"choice": "stop"}}}
    connection = {"backend": "openrouter", "model": "typesafe/jev-1.14"}
    index = tm.route_benchmark.openrouter_index([
        {"id": f"google/gemini-4-{family}",
         "benchmarks": {"artificial_analysis": {"coding_index": score}},
         "pricing": {"prompt": "0.000001", "completion": "0.000001"}}
        for family, score in (("neon", 100), ("hydrogen", 80), ("carbon", 60))
    ])
    with patch.object(tm.hermes_adapter, "jev_service", return_value=service), \
         patch.object(tm.hermes_adapter, "get_config", return_value=connection), \
         patch.object(tm, "_benchmark_index", return_value=index):
        tm._jev_choose("Choose a route", candidates)
        offered = service.run.call_args.args[0]["state"]["ordered_candidates"]
        assert {candidate["model"]: [candidate["effort"]] for candidate in offered} == installed["agy"]
        by_model = {candidate["model"]: candidate["profile"] for candidate in offered}
        assert by_model["gemini-4-argon-high"]["composite_basis"] == ["akita_engineering_breadth_90pct"]
        for family, score in (("neon", 100), ("hydrogen", 80), ("carbon", 60)):
            profile = by_model[f"gemini-4-{family}-xhigh"]
            assert profile["composite_basis"] == ["aa_coding"]
            assert profile["openrouter"]["coding_index"] == score
        assert tm._fallback_rank(candidates, index)[0]["model"].startswith("gemini-4-neon-")

        excluded = "gemini-4-neon-xhigh"
        with config.open("a") as settings:
            settings.write(f"  providers:\n    agy:\n      excluded_models: [{excluded}]\n")
        active = tm._filter_candidates_by_toggle(candidates)
        assert all(candidate["model"] != excluded for candidate in active)
        tm._jev_choose("Choose a reviewer", candidates, purpose="review")
        offered = service.run.call_args.args[0]["state"]["ordered_candidates"]
        assert {candidate["model"] for candidate in offered} == installed["agy"].keys() - {excluded}

    window["used_percent"] = 80
    assert tm._subscriptions(quota, installed) == []


def test_status_view_keeps_long_summaries():
    long_summary = "x" * 2500 + "\nVERDICT: PASS"
    view = tm._status_view({"task_id": TASK_ID, "state": "succeeded", "summary": long_summary,
                            "events": []}, include_history=True)
    assert view["summary"].endswith("VERDICT: PASS")


def test_verified_agy_hook_supplies_handoff_context_across_worker_failover(tmp_path):
    """End-to-end: AGY hook-only attempt carries its verified association from launch to failover context read."""
    repo = tmp_path / "repo"
    repo.mkdir()
    stream_id = "11111111-1111-1111-1111-111111111111"
    session_id = "7c4c2d96-6d6d-440f-b686-5f353fc88cf9"
    marker1 = f"Code task {TASK_ID} attempt 1"
    marker2 = f"Code task {TASK_ID} attempt 2"
    hook_page = f"# Session\n\n## Prompts\n\n1. {marker1}. Inspect and fix.\n\n## Raw observations\n"
    ledger_rows = []
    read_page_calls = []

    def fake_memory_cmd(args, _cwd, timeout=20):
        if args[0] == "workstream-search":
            if args[-1].startswith('"'):
                needle = args[-1].strip('"')
                return tm.json.dumps([r for r in ledger_rows if needle in r["content"]])
            return tm.json.dumps(ledger_rows)
        if args[0] == "read-page":
            read_page_calls.append(args)
            if args == ["read-page", "--path", f"sessions/{session_id}.md"]:
                return hook_page
            raise tm.ai_memory_bridge.AiMemoryError("unexpected page")
        raise AssertionError(args)

    class FakeProc:
        def __init__(self, returncode, stdout, stderr, on_finish=None):
            self.returncode = returncode
            self._stdout = stdout
            self._stderr = stderr
            self._on_finish = on_finish

        def communicate(self, input=None, timeout=None):
            if self._on_finish:
                self._on_finish()
            return self._stdout, self._stderr

    procs = iter([
        # Attempt 1: AGY hits quota limit, persists prompt only via hook session
        FakeProc(1, "", f"429 quota exceeded\nfinalized the antigravity-cli session {session_id}\n"),
        # Attempt 2: Codex succeeds and writes attempt 2 to ledger
        FakeProc(0, "fixed", "", on_finish=lambda: ledger_rows.append(
            {"sequence": 1, "agent": "codex", "kind": "message", "role": "user",
             "content": f"{marker2}. Inspect and fix."})),
    ])

    class FakeLease:
        fd = -1
        fds = ()
        def close(self):
            pass

    checks = {"checks": {"diff": {"ok": True}}, "changed_files": ["change.py"], "head_unchanged": False}
    read_context_calls = []
    real_read_with_wait = tm.ai_memory_bridge.read_context_with_wait

    def spy_read_with_wait(*args, **kwargs):
        read_context_calls.append((args, kwargs))
        return real_read_with_wait(*args, **kwargs)

    patches = [
        patch.dict("os.environ", {"AI_MEMORY_AUTH_TOKEN": "mock-token"}),
        patch.object(tm, "_root", return_value=tmp_path / "state"),
        patch.object(tm, "_lock_path", return_value=tmp_path / "repo.lock"),
        patch.object(tm, "_candidate_has_quota", return_value=True),
        patch.object(tm, "_git_readonly", return_value=SimpleNamespace(stdout="head")),
        patch.object(tm, "_git_changed_paths", return_value=[]),
        patch.object(tm, "_path_digests", return_value={}),
        patch.object(tm, "_independent_checks", return_value=checks),
        patch.object(tm, "_acceptance", return_value={"passed": True}),
        patch.object(tm, "_independent_review_enabled", return_value=False),
        patch.object(tm, "_record_quota_cooldown"),
        patch.object(tm, "_sandbox_launcher", side_effect=lambda cli, exe, *_a, **_k: (None, exe)),
        patch.object(tm, "_installed_cli", side_effect=lambda cli: f"/usr/bin/{cli}"),
        patch.object(tm.worker_resources, "scope_command", side_effect=lambda cmd, *_a, **_k: cmd),
        patch.object(tm.worker_resources, "acquire", return_value=FakeLease()),
        patch.object(tm.subprocess, "Popen", side_effect=lambda *_a, **_k: next(procs)),
        patch.object(tm.ai_memory_bridge, "_cli", return_value="/usr/bin/ai-memory"),
        patch.object(tm.ai_memory_bridge, "verify_runtime"),
        patch.object(tm.ai_memory_bridge, "find_workstream", return_value=stream_id),
        patch.object(tm.ai_memory_bridge, "_command", side_effect=fake_memory_cmd),
        patch.object(tm.ai_memory_bridge.time, "sleep"),
        patch.object(tm.ai_memory_bridge, "read_context_with_wait", side_effect=spy_read_with_wait),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        handoff = stack.enter_context(patch.object(tm, "_jev_handoff", return_value=True))
        tm._write(TASK_ID, {"task_id": TASK_ID, "state": "queued", "ai_memory": {"mode": "managed"}})
        tm._worker(TASK_ID, repo, "inspect and fix", "change", [], [AGY, CODEX], None)
        result = tm._read(TASK_ID)

    assert result["state"] == "completed"
    assert len(result["attempts"]) == 2
    assert result["attempts"][0]["ai_memory"]["hook_session"] == {
        "session_id": session_id,
        "workstream_id": stream_id,
        "attempt_marker": marker1,
    }
    # Both handoff assessment and next-attempt context read received the exact verified hook session
    assert len(read_context_calls) == 2
    for _args, kwargs in read_context_calls:
        assert kwargs == {"required_marker": marker1, "hook_session_id": session_id}
    handoff.assert_called_once()
    assert marker1 in handoff.call_args.args[4]
    assert tm.ai_memory_bridge.context_is_safe(handoff.call_args.args[4])
    # Only the single verified session page was ever read
    assert all(call == ["read-page", "--path", f"sessions/{session_id}.md"] for call in read_page_calls)
    # Subsequent ledger-backed attempt cleared the stale hook_session
    assert "hook_session" not in result["ai_memory"]


def test_verified_agy_hook_supplies_handoff_context_across_chained_review(tmp_path):
    """End-to-end: AGY hook-only reviewer carries its verified association across chained review rotation."""
    task_id = "b" * 32
    stream_id = "22222222-2222-2222-2222-222222222222"
    session_id = "7c4c2d96-6d6d-440f-b686-5f353fc88cf9"
    marker1 = f"Code task {task_id} attempt 1"
    marker2 = f"Code task {task_id} attempt 2"
    marker3 = f"Code task {task_id} attempt 3"
    marker4 = f"Code task {task_id} attempt 4"
    # Prior-attempt-only ledger rows (attempt 1 implementer only)
    ledger_rows = [{"sequence": 1, "agent": "codex", "kind": "message", "role": "user",
                    "content": f"{marker1}. Implement feature."}]
    hook_page = f"# Session\n\n## Prompts\n\n1. {marker2}. Independently verify.\n\n## Raw observations\n"

    def fake_memory_cmd(args, _cwd, timeout=20):
        if args[0] == "workstream-search":
            if args[-1].startswith('"'):
                needle = args[-1].strip('"')
                return tm.json.dumps([r for r in ledger_rows if needle in r["content"]])
            return tm.json.dumps(ledger_rows)
        if args[0] == "read-page":
            if args == ["read-page", "--path", f"sessions/{session_id}.md"]:
                return hook_page
            raise tm.ai_memory_bridge.AiMemoryError("unexpected page")
        raise AssertionError(args)

    class FakeProc:
        def __init__(self, returncode, stdout, stderr, on_finish=None):
            self.returncode = returncode
            self._stdout = stdout
            self._stderr = stderr
            self._on_finish = on_finish

        def communicate(self, input=None, timeout=None):
            if self._on_finish:
                self._on_finish()
            return self._stdout, self._stderr

    procs = iter([
        # Reviewer 1 (AGY, attempt 2): quota_limited, hook-only prompt (no attempt 2 ledger row)
        FakeProc(1, "", f"429 quota exceeded\nfinalized the antigravity-cli session {session_id}\n"),
        # Reviewer 2 (Codex, attempt 3): passes
        FakeProc(0, "VERDICT: PASS", "", on_finish=lambda: ledger_rows.append(
            {"sequence": 2, "agent": "codex", "kind": "message", "role": "user",
             "content": f"{marker3}. Verify."})),
        # Reviewer 3 (Kimi, attempt 4): passes
        FakeProc(0, "VERDICT: PASS", "", on_finish=lambda: ledger_rows.append(
            {"sequence": 3, "agent": "kimi", "kind": "message", "role": "user",
             "content": f"{marker4}. Verify."})),
    ])

    class FakeLease:
        fd = -1
        fds = ()
        def close(self):
            pass

    read_context_calls = []
    real_read_with_wait = tm.ai_memory_bridge.read_context_with_wait

    def spy_read_with_wait(*args, **kwargs):
        read_context_calls.append((args, kwargs))
        return real_read_with_wait(*args, **kwargs)

    routes = [AGY, CODEX, KIMI]
    patches = [
        patch.dict("os.environ", {"AI_MEMORY_AUTH_TOKEN": "mock-token"}),
        patch.object(tm, "_candidate_has_quota", return_value=True),
        patch.object(tm, "_jev_choose", side_effect=lambda _task, candidates, **_kwargs: candidates),
        patch.object(tm, "_record_quota_cooldown"),
        patch.object(tm, "_sandbox_launcher", side_effect=lambda cli, exe, *_a, **_k: (None, exe)),
        patch.object(tm, "_installed_cli", side_effect=lambda cli: f"/usr/bin/{cli}"),
        patch.object(tm.worker_resources, "scope_command", side_effect=lambda cmd, *_a, **_k: cmd),
        patch.object(tm.worker_resources, "acquire", return_value=FakeLease()),
        patch.object(tm.subprocess, "Popen", side_effect=lambda *_a, **_k: next(procs)),
        patch.object(tm.ai_memory_bridge, "_cli", return_value="/usr/bin/ai-memory"),
        patch.object(tm.ai_memory_bridge, "verify_runtime"),
        patch.object(tm.ai_memory_bridge, "find_workstream", return_value=stream_id),
        patch.object(tm.ai_memory_bridge, "_command", side_effect=fake_memory_cmd),
        patch.object(tm.ai_memory_bridge.time, "sleep"),
        patch.object(tm.ai_memory_bridge, "read_context_with_wait", side_effect=spy_read_with_wait),
    ]
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        review = tm._external_verification(
            task_id, tmp_path, "review", [], routes, CODEX, None, 2, memory_mode="managed")

    assert review["passed"] is True
    assert review["complete"] is True
    assert len(review["reviews"]) == 3
    assert review["reviews"][0]["ai_memory"]["hook_session"] == {
        "session_id": session_id,
        "workstream_id": stream_id,
        "attempt_marker": marker2,
    }
    assert len(read_context_calls) == 1
    assert read_context_calls[0][1] == {"required_marker": marker2, "hook_session_id": session_id}


def test_verified_agy_hook_supplies_handoff_context_fails_closed_on_missing_or_stale_hook_ref(tmp_path):
    task_id = "c" * 32
    stream_id = "33333333-3333-3333-3333-333333333333"
    session_id = "7c4c2d96-6d6d-440f-b686-5f353fc88cf9"
    marker1 = f"Code task {task_id} attempt 1"
    marker2 = f"Code task {task_id} attempt 2"

    # Mismatched workstream_id or attempt_marker is rejected by router metadata check
    assert tm._verified_hook_session_id(
        {"hook_session": {"session_id": session_id, "workstream_id": "other", "attempt_marker": marker1}},
        stream_id, marker1) is None
    assert tm._verified_hook_session_id(
        {"hook_session": {"session_id": session_id, "workstream_id": stream_id, "attempt_marker": marker1}},
        stream_id, marker2) is None
    assert tm._verified_hook_session_id({}, stream_id, marker1) is None

    # Chained review fails closed when hook_session is stale for attempt 2 and ledger is empty
    stale_mem = {
        "workstream_id": stream_id,
        "hook_session": {"session_id": session_id, "workstream_id": stream_id, "attempt_marker": marker1},
    }
    with patch.object(tm, "_candidate_has_quota", return_value=True), \
         patch.object(tm, "_jev_choose", side_effect=lambda _task, candidates, **_kwargs: candidates), \
         patch.object(tm, "_run_candidate", return_value={"outcome": "quota_limited", "ai_memory": stale_mem}), \
         patch.object(tm.ai_memory_bridge, "_command", return_value="[]"), \
         patch.object(tm.ai_memory_bridge, "CONTEXT_WAIT_BUDGET_SECONDS", 0):
        review = tm._external_verification(
            task_id, tmp_path, "review", [], [AGY, CODEX, KIMI], CODEX, None, 2, memory_mode="managed")
    assert review["passed"] is False
    assert review["worker_outcome"] == "memory_blocked"
