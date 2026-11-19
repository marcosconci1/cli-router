"""Bounded task lifecycle and CLI route policy for the code profile.

No prompt, provider credential, or full CLI transcript is written to disk.
"""
from __future__ import annotations

import contextvars
import fnmatch
import hashlib
import hmac
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import ast
import urllib.request
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover: Linux host with a systemd user manager
    fcntl = None

_THREADS: dict[str, threading.Thread] = {}
_PROCS: dict[str, subprocess.Popen] = {}
_LOCK_FDS: dict[str, int] = {}
_CANCEL: set[str] = set()
_NOTIFYING_TASKS: set[str] = set()
_LOCK = threading.RLock()
_STATE_CHANGED = threading.Condition(_LOCK)
_ACTIVE_STATES = {"queued", "running", "cancelling"}
MAX_TASK_SECONDS = 1800
# Fable stays excluded: headless workers cannot consent to its possible usage-credit charges.
CODEX_MODELS = ("gpt-6.2-sol", "gpt-6.2-astra", "gpt-6-luna", "gpt-5.6-terra")
CLAUDE_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")
AGY_MODEL_ID = re.compile(r"(?:gemini-4-(?:argon|neon|hydrogen|carbon)|gemini-3\.8-flash)-(low|medium|high|xhigh)")
# Login/session stores each sandboxed CLI must be able to write (token refresh, transcripts).
SANDBOX_STATE = {
    "claude": (".claude", ".claude.json", ".cache/claude", ".local/state/claude"),
    "kimi": (".kimi-code",),
    # agy's ai-memory hooks run inside the sandbox and spool/record under the data dir.
    "agy": (".gemini", ".local/share/ai-memory"),
}
# Secrets no worker needs, hidden inside bubblewrap (the host is otherwise readable).
# Writable stores for reviewers that are sandboxed only when reviewing (see _run_candidate).
REVIEW_SANDBOX_STATE = {"codex": (".codex",)}
AI_MEMORY_SECRETS = (".config/ai-memory/client.env", ".local/share/ai-memory/auth-token",
                     ".local/share/ai-memory/auth-header")
AI_MEMORY_SPOOL = ".local/share/ai-memory/hook-spool"  # entries carry the bearer in plaintext
SECRET_GLOBS = ("**/.env", "**/.env.*", "**/credentials*")
# Scan once, without following directory symlinks or descending into dependency trees.
_SECRET_SCAN_SKIP = {".git", ".venv", "venv", "node_modules", ".cache", "__pycache__"}
MAX_CATALOG_RESPONSE_BYTES = 10 * 1024 * 1024
# Hermes loads this plugin as a package (relative import); tests import it top-level.
try:
    from . import ai_memory_bridge
except ImportError:
    try:
        import ai_memory_bridge
    except ImportError:  # pragma: no cover - fail closed at dispatch
        ai_memory_bridge = None
try:
    from . import diagnostic_journal, doctor, hermes_adapter, problems, quota, route_benchmark, worker_resources
    from . import notify
except ImportError:
    import diagnostic_journal
    import doctor
    import hermes_adapter
    import problems
    import quota
    import route_benchmark
    import worker_resources
    import notify


def _root() -> Path:
    return hermes_adapter.hermes_home(Path(__file__).resolve().parent)


class ConfigurationError(ValueError):
    """A present cli-router.yaml file is invalid and must not be ignored."""


DEFAULT_QUOTA_RESERVE = 30


def _plugin_dir() -> Path:
    return Path(__file__).resolve().parent


def _config_path() -> Path | None:
    """Return the selected modular config path, preferring stable user locations."""
    override = os.environ.get("CLI_ROUTER_CONFIG")
    if override is not None:
        path = Path(override).expanduser()
        if path.is_file():
            return path
        raise ConfigurationError(f"CLI_ROUTER_CONFIG points to a missing file: {path}")
    try:
        home_config = _root() / "cli-router.yaml"
    except Exception:
        # Standalone development imports may lack Hermes' profile-home API.
        home_config = None
    for path in (home_config, _plugin_dir() / "cli-router.yaml"):
        if path is None:
            continue
        if path.is_file():
            return path
    return None


def _yaml_scalar(value: str, path: Path, line: int) -> Any:
    value = value.strip()
    if value in {"true", "false"}:
        return value == "true"
    if value in {"null", "~"}:
        return None
    if value.startswith("["):
        if not value.endswith("]"):
            raise ConfigurationError(f"{path}: line {line}: malformed inline list")
        body = value[1:-1].strip()
        if not body:
            return []
        return [_yaml_scalar(part, path, line) for part in body.split(",")]
    if value.startswith(('"', "'")):
        quote = value[0]
        if len(value) < 2 or value[-1] != quote:
            raise ConfigurationError(f"{path}: line {line}: unterminated quoted value")
        if quote == '"':
            try:
                return json.loads(value)
            except json.JSONDecodeError as exc:
                raise ConfigurationError(f"{path}: line {line}: invalid quoted value") from exc
        return value[1:-1].replace("''", "'")
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return value


def _parse_config_yaml(text: str, path: Path) -> dict[str, Any]:
    """Parse the deliberately small, safe YAML subset used by cli-router config."""
    root: dict[str, Any] = {}
    # Each frame: [opener indent, container, indent shared by its children (None until seen)].
    stack: list[list[Any]] = [[-1, root, None]]
    for line_no, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if "\t" in raw[:len(raw) - len(raw.lstrip())]:
            raise ConfigurationError(f"{path}: line {line_no}: tabs cannot indent YAML")
        indent = len(raw) - len(raw.lstrip(" "))
        content = raw[indent:].strip()
        if " #" in content:
            content = content.split(" #", 1)[0].rstrip()
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if stack[-1][2] is None:
            stack[-1][2] = indent
        elif indent != stack[-1][2]:
            raise ConfigurationError(f"{path}: line {line_no}: inconsistent indentation")
        if content.startswith("- "):
            if not isinstance(parent, list):
                raise ConfigurationError(f"{path}: line {line_no}: unexpected sequence item")
            parent.append(_yaml_scalar(content[2:], path, line_no))
            continue
        if ":" not in content or not isinstance(parent, dict):
            raise ConfigurationError(f"{path}: line {line_no}: expected a mapping entry")
        key, raw_value = content.split(":", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", key):
            raise ConfigurationError(f"{path}: line {line_no}: invalid key")
        if key in parent:
            raise ConfigurationError(f"{path}: line {line_no}: duplicate key {key!r}")
        raw_value = raw_value.strip()
        if not raw_value:
            # The following indented block may be a sequence or a mapping.
            next_nonempty = next((candidate for candidate in text.splitlines()[line_no:]
                                  if candidate.strip() and not candidate.lstrip().startswith("#")), None)
            next_indent = (len(next_nonempty) - len(next_nonempty.lstrip(" "))
                           if next_nonempty is not None else -1)
            if next_nonempty is None or next_indent <= indent:
                value: Any = None
            else:
                value = [] if next_nonempty.lstrip().startswith("- ") else {}
            parent[key] = value
            if isinstance(value, (dict, list)):
                stack.append([indent, value, None])
        else:
            parent[key] = _yaml_scalar(raw_value, path, line_no)
    return root


def _validate_modular_config(payload: Any, path: Path) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) != {"cli-router"}:
        raise ConfigurationError(f"{path}: expected only the top-level 'cli-router' mapping")
    cfg = payload["cli-router"]
    if cfg is None:
        cfg = {}
    allowed = {"providers", "jev", "ai-memory", "independent-review", "max-workers", "quota-reserve",
               "notify-errors", "progress-updates"}
    if not isinstance(cfg, dict) or set(cfg) - allowed:
        raise ConfigurationError(f"{path}: cli-router must be a mapping with supported settings")
    providers = cfg.get("providers", {})
    if providers is None:
        providers = {}
    if not isinstance(providers, dict):
        raise ConfigurationError(f"{path}: providers must be a mapping")
    for cli, settings in providers.items():
        if settings is None:
            settings = {}
            providers[cli] = settings
        if not isinstance(settings, dict) or set(settings) - {"enabled", "excluded_models"}:
            raise ConfigurationError(f"{path}: providers.{cli} must contain enabled and/or excluded_models")
        if "enabled" in settings and not isinstance(settings["enabled"], bool):
            raise ConfigurationError(f"{path}: providers.{cli}.enabled must be true or false")
        models = settings.get("excluded_models", [])
        if models is None:
            settings["excluded_models"] = []
            models = []
        if not isinstance(models, list) or any(not isinstance(model, str) or not model for model in models):
            raise ConfigurationError(f"{path}: providers.{cli}.excluded_models must be a list of model IDs")
    for key in ("jev", "independent-review"):
        if key in cfg and not isinstance(cfg[key], bool):
            raise ConfigurationError(f"{path}: {key} must be true or false")
    for key in ("notify-errors", "progress-updates"):
        if key in cfg and not isinstance(cfg[key], bool):
            raise ConfigurationError(f"{path}: {key} must be true or false")
    if "ai-memory" in cfg and (not isinstance(cfg["ai-memory"], str)
                                or cfg["ai-memory"] not in {"enabled", "disabled", "auto"}):
        raise ConfigurationError(f"{path}: ai-memory must be enabled, disabled, or auto")
    if "max-workers" in cfg:
        value = cfg["max-workers"]
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 8:
            raise ConfigurationError(f"{path}: max-workers must be an integer from 1 to 8")
    if "quota-reserve" in cfg:
        value = cfg["quota-reserve"]
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 99:
            raise ConfigurationError(f"{path}: quota-reserve must be an integer from 0 to 99")
    return cfg


def _load_modular_config() -> dict[str, Any]:
    path = _config_path()
    if path is None:
        return {}
    try:
        payload = _parse_config_yaml(path.read_text(encoding="utf-8"), path)
    except (OSError, UnicodeError) as exc:
        raise ConfigurationError(f"{path}: could not read config") from exc
    return _validate_modular_config(payload, path)


def _ai_memory_mode() -> str:
    """Return the configured ai-memory policy, defaulting to optional auto mode."""
    modular = _load_modular_config()
    if "ai-memory" in modular:
        return modular["ai-memory"]
    if not hermes_adapter.has_context():
        return "auto"
    try:
        missing = object()
        value = hermes_adapter.get_config("ai-memory", missing)
    except Exception:
        return "auto"
    if value is missing or not (isinstance(value, str) and value in {"enabled", "disabled", "auto"}):
        try:
            cfg = hermes_adapter.get_config("cli-router", {})
        except Exception:
            cfg = {}
        if isinstance(cfg, dict):
            value = cfg.get("ai-memory")
            if value is None and isinstance(cfg.get("settings"), dict):
                value = cfg["settings"].get("ai-memory")
    return value if isinstance(value, str) and value in {"enabled", "disabled", "auto"} else "auto"


def _max_workers() -> int:
    """Read the worker limit: cli-router.yaml, then Hermes settings, then default."""
    modular = _load_modular_config()
    if "max-workers" in modular:
        return modular["max-workers"]
    value = _hermes_setting("max-workers")
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 8:
        return worker_resources.DEFAULT_MAX_WORKERS
    return value


def _hermes_setting(key: str) -> Any:
    """Read a plugin-relative Hermes setting, then the legacy cli-router mapping."""
    try:
        if not hermes_adapter.has_context():
            return None
    except Exception:
        return None
    missing = object()
    try:
        value = hermes_adapter.get_config(key, missing)
    except Exception:
        value = missing
    if value is not missing and value is not None:
        return value
    try:
        cfg = hermes_adapter.get_config("cli-router", {})
    except Exception:
        return None
    if not isinstance(cfg, dict):
        return None
    value = cfg.get(key)
    if value is None and isinstance(cfg.get("settings"), dict):
        value = cfg["settings"].get(key)
    return value


def _quota_reserve() -> int:
    """Read the percentage reserve, falling back safely if configuration is unreadable."""
    try:
        modular = _load_modular_config()
    except Exception:
        return DEFAULT_QUOTA_RESERVE
    if "quota-reserve" in modular:
        value = modular["quota-reserve"]
    else:
        value = _hermes_setting("quota-reserve")
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 99:
        return DEFAULT_QUOTA_RESERVE
    return value


def _notify_setting(key: str) -> bool:
    try:
        modular = _load_modular_config()
    except Exception:
        return True
    value = modular.get(key, _hermes_setting(key))
    return value if isinstance(value, bool) else True


def _notify_error_if_needed(data: dict[str, Any]) -> None:
    task_id = str(data.get("task_id", ""))
    with _LOCK:
        if (data.get("state") not in {"blocked", "failed_verification"}
                or data.get("error_notified")
                or not _notify_setting("notify-errors")):
            return
        try:
            persisted = _read(task_id) if task_id else None
        except Exception:
            persisted = None
        if (task_id and task_id in _NOTIFYING_TASKS) or (
                isinstance(persisted, dict) and persisted.get("error_notified")):
            data["error_notified"] = True
            return
        data["error_notified"] = True
        if isinstance(persisted, dict) and persisted is not data:
            persisted["error_notified"] = True
        if task_id:
            _NOTIFYING_TASKS.add(task_id)
        try:
            _write(task_id, data)
        except Exception:
            pass
    message = _safe_text(notify.post_error(data), 500)
    try:
        if hermes_adapter.post_and_edit(message, data.get("task_id")) is None and task_id:
            try:
                latest = _read(task_id)
            except Exception:
                latest = None
            if isinstance(latest, dict):
                for key in ("route_warnings", "events"):
                    if key in latest:
                        data[key] = latest[key]
    except Exception as exc:
        _record_route_warning(data.get("task_id"), "notification", exc, data)
    finally:
        if task_id:
            with _LOCK:
                _NOTIFYING_TASKS.discard(task_id)


def _task_dir() -> Path:
    p = _root() / "runtime" / "cli-tasks"
    p.mkdir(parents=True, exist_ok=True)
    os.chmod(p, 0o700)
    return p


REVIEW_TMP_MAX_AGE_SECONDS = 24 * 60 * 60


def _review_tmp_root() -> Path:
    try:
        base = _task_dir()
    except Exception:
        base = Path(os.environ.get("TMPDIR", "/tmp")) / "runtime" / "cli-tasks"
        base.mkdir(parents=True, exist_ok=True)
        os.chmod(base, 0o700)
    p = base / "review-tmp"
    p.mkdir(parents=True, exist_ok=True)
    os.chmod(p, 0o700)
    return p


def _review_tmp_dir(task_id: str) -> Path:
    p = _review_tmp_root() / task_id
    p.mkdir(parents=True, exist_ok=True)
    os.chmod(p, 0o700)
    return p


def _cleanup_stale_review_tmp(now: float | None = None) -> int:
    """Remove review-tmp/* trees older than 24 hours and record one journal event."""
    now = time.time() if now is None else now
    cutoff = now - REVIEW_TMP_MAX_AGE_SECONDS
    removed = 0
    kept = 0
    try:
        root = _task_dir() / "review-tmp"
        entries = sorted(root.iterdir()) if root.is_dir() else []
    except Exception:
        entries = []
    for entry in entries:
        try:
            if entry.name in _THREADS:
                kept += 1
                continue
            record = _read(entry.name)
            if isinstance(record, dict) and record.get("state") in _ACTIVE_STATES:
                kept += 1
                continue
            if entry.lstat().st_mtime >= cutoff:
                kept += 1
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink(missing_ok=True)
            removed += 1
        except OSError:
            continue
    _journal("review_tmp_cleanup", {"removed": removed, "kept": kept})
    return removed


def _stamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_text(value: Any, limit: int = 1000, secrets: tuple[str, ...] = ()) -> str:
    text = str(value or "")
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[redacted]", text)
    text = re.sub(
        r'''(?ix)(["']?\b(?:[a-z0-9]+[_-])*(?:api[_-]?key|access[_-]?key|private[_-]?key|token|password|secret|credentials?|credential)\b["']?\s*[:=]\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\{[^{}]*\}|\[[^\[\]]*\]|[^\s,;\}\]]+)''',
        r"\1[redacted]", text)
    text = re.sub(r"\b(sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{20,})\b", "[redacted]", text)
    return text[:limit]


_JOURNAL_STARTED = False


def _journal(kind: str, payload: dict[str, Any], data: dict[str, Any] | None = None) -> None:
    """Best-effort diagnostic journal write; a failure never reaches task flow."""
    try:
        diagnostic_journal.append_event(_root(), kind, payload)
    except Exception as exc:
        message = f"diagnostic journal write failed ({type(exc).__name__})"
        print(f"cli-router: {message}", file=sys.stderr)
        if data is not None:
            warnings = data.get("route_warnings") if isinstance(data.get("route_warnings"), list) else []
            if message not in warnings:
                warnings.append(message)
            data["route_warnings"] = warnings


def _record_degraded(data: dict[str, Any], code: str, detail: Any, *, chosen: bool | None = None) -> None:
    """Record a chosen component's failure once per code; unchosen components stay silent."""
    component = problems.CODES[code]["component"]
    if not (problems.is_chosen(component) if chosen is None else chosen):
        return
    if problems.add(data, problems.make(code, detail)):
        _journal("degraded", {"code": code, "component": component, "task_id": data.get("task_id")}, data)


def _jev_problem(message: str, code: str) -> RuntimeError:
    error = RuntimeError(message)
    error.problem_code = code  # type: ignore[attr-defined]
    return error


def _record_jev_degraded(task_id: str | None, exc: BaseException,
                         in_memory_data: dict[str, Any] | None = None) -> None:
    try:
        data = in_memory_data if in_memory_data is not None else (_read(task_id) if task_id else None)
        if not isinstance(data, dict) or not problems.is_chosen("jev"):
            return
        code = getattr(exc, "problem_code", None)
        if code not in problems.CODES:
            text = str(exc).lower()
            code = ("JEV_PLUGIN_NOT_LOADED" if "not loaded" in text or "context is unavailable" in text
                    else "JEV_REQUEST_FAILED")
        _record_degraded(data, code, getattr(exc, "problem_detail", str(exc)), chosen=True)
        if in_memory_data is None:
            _write(data["task_id"], data)
    except Exception:
        pass


_ATTEMPT_UNCONFIRMED_CAUSES = {
    "ai-memory authentication is unavailable",
    "ai-memory did not confirm this attempt",
    "ai-memory did not confirm this attempt; failover stopped",
    "ai-memory did not persist",
    "ai-memory did not persist the current attempt; failover stopped",
    "ai-memory did not persist the current attempt and no agy hook session confirms it; failover stopped",
    "task workstream has no persisted attempt context",
    "prior attempt is absent from canonical memory; failover stopped",
    "prior review attempt is absent from canonical memory",
}


def _record_attempt_unconfirmed(data: dict[str, Any], stderr: Any, reason: Any = None) -> None:
    lines = [line.strip() for line in str(stderr or "").splitlines() if line.strip()]
    detail = "ai-memory did not confirm this attempt"
    for line in [*lines, str(reason or "").strip()]:
        if line in _ATTEMPT_UNCONFIRMED_CAUSES:
            detail = line
            break
        match = re.fullmatch(
            r"bwrap: Can't (mount|mkdir parents for) .+: (Read-only file system|Permission denied)", line)
        if match:
            detail = f"bwrap: Can't {match.group(1)} [path]: {match.group(2)}"
            break
        match = re.fullmatch(r"bwrap: Can't (mount|mkdir parents for) .+", line)
        if match:
            detail = f"bwrap: Can't {match.group(1)} [path]"
            break
    _record_degraded(data, "AIM_ATTEMPT_UNCONFIRMED", detail)


def _journal_startup() -> None:
    """Apply journal retention once per process, on the first dispatch."""
    global _JOURNAL_STARTED
    if _JOURNAL_STARTED:
        return
    _JOURNAL_STARTED = True
    try:
        diagnostic_journal.trim_journal(_root())
    except Exception as exc:
        print(f"cli-router: diagnostic journal trim failed ({type(exc).__name__})", file=sys.stderr)


def _write(task_id: str, data: dict[str, Any]) -> None:
    path = _task_dir() / f"{task_id}.json"
    tmp = path.with_name(f".{task_id}.{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _read(task_id: str) -> dict[str, Any] | None:
    if not re.fullmatch(r"[0-9a-f]{32}", task_id or ""):
        return None
    try:
        data = json.loads((_task_dir() / f"{task_id}.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


MAX_TASK_EVENTS = 100
_TERMINAL_JOURNAL_STATES = {"completed", "blocked", "cancelled", "failed_verification", "interrupted"}


def _transition(data: dict[str, Any], phase: str, event: str, message: str | None = None,
                *, attempt: int | None = None, route: dict[str, Any] | None = None,
                outcome: str | None = None, event_message: str | None = None,
                **fields: Any) -> None:
    data.update(fields)
    stamp = _stamp()
    data.update(phase=phase, updated_at=stamp)
    if message is not None:
        data["message"] = message
    entry = {"at": stamp, "event": event, "phase": phase}
    if event_message is not None:
        entry["message"] = event_message
    if attempt is not None:
        entry["attempt"] = attempt
    if route is not None:
        data["route"] = {key: route.get(key) for key in
                         ("cli", "provider", "model", "effort", "api_rank")}
        entry["route"] = {key: route.get(key) for key in ("cli", "model", "effort")}
    if outcome is not None:
        entry["outcome"] = outcome
    events = data.get("events")
    if not isinstance(events, list):
        events = []
    events.append(entry)
    data["events"] = events[-MAX_TASK_EVENTS:]
    if fields.get("finished_at") and data.get("state") in _TERMINAL_JOURNAL_STATES:
        attempts = data.get("attempts")
        _journal("task_finished", {
            "task_id": data.get("task_id"), "state": data.get("state"), "phase": phase,
            "error_class": data.get("error_class"),
            "error": _safe_text(data.get("error_detail"), 300) if data.get("error_detail") else None,
            "attempts": len(attempts) if isinstance(attempts, list) else 0}, data)
    _write(data["task_id"], data)
    with _STATE_CHANGED:
        _STATE_CHANGED.notify_all()


def _repo(path: str) -> Path:
    requested = Path(path).expanduser().resolve(strict=True)
    if not requested.is_dir():
        raise ValueError("repository must be an existing Git repository")
    result = _git_readonly(requested, "rev-parse", "--show-toplevel", timeout=5)
    if result.returncode:
        raise ValueError("repository must be an existing Git repository")
    root = Path(result.stdout.strip()).resolve(strict=True)
    if not requested.is_relative_to(root):
        raise ValueError("repository path is outside its canonical Git root")
    return requested


def _git_readonly(repo: Path, *args: str, timeout: int = 15) -> subprocess.CompletedProcess:
    """Run Git metadata checks inside a read-only, network-isolated OS sandbox."""
    return _sandbox_git(repo, *args, timeout=timeout)


def _sandbox_git(repo: Path, *args: str, timeout: int,
                 writable_git_dir: Path | None = None) -> subprocess.CompletedProcess:
    bwrap = shutil.which("bwrap")
    git = shutil.which("git", path="/usr/bin:/bin")
    if not bwrap or not git:
        raise RuntimeError("isolated Git commands require bubblewrap and Git")
    command = [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
               "--unshare-net", "--chdir", str(repo)]
    if writable_git_dir is not None:
        command += ["--bind", str(writable_git_dir), str(writable_git_dir)]
    command += ["--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/tmp",
                "--setenv", "GIT_CONFIG_NOSYSTEM", "1", "--setenv", "GIT_CONFIG_GLOBAL", "/dev/null",
                "--setenv", "GIT_OPTIONAL_LOCKS", "0", "--setenv", "GIT_TERMINAL_PROMPT", "0",
                "--", git, "-c", "core.fsmonitor=false", "-c", "core.pager=cat", "-C", str(repo), *args]
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                          env={"PATH": "/usr/bin:/bin", "HOME": "/tmp", "GIT_CONFIG_NOSYSTEM": "1",
                               "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0",
                               "GIT_TERMINAL_PROMPT": "0"})


def _git_changed_paths(repo: Path) -> list[str]:
    raw = _git_readonly(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                        timeout=15).stdout
    entries = raw.split("\0")
    paths = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        status, rel = entry[:2], entry[3:]
        paths.append(rel)
        if "R" in status or "C" in status:
            i += 1
    return paths


def _repo_key(repo: Path) -> str:
    top = _git_readonly(repo, "rev-parse", "--show-toplevel", timeout=5).stdout.strip()
    canonical = str(Path(top).resolve(strict=True))
    return hashlib.sha256(canonical.encode()).hexdigest()[:24]


def _lock_path(repo: Path) -> Path:
    return _task_dir() / f"repo-{_repo_key(repo)}.lock"


def _quota_plugin():
    """Load the optional rarf plugin for provider-specific quota integration."""
    return quota.rarf_plugin()


def _quota(refresh: bool = False) -> dict[str, Any]:
    source = quota.default_source()
    if refresh:
        source.refresh()
    try:
        payload = source.read()
    except RuntimeError:
        if isinstance(source, quota.FileCacheQuotaSource) and hermes_adapter.has_context():
            source = quota.ManualQuotaSource()
            payload = source.read()
        else:
            raise
    providers = payload.get("providers") if isinstance(payload, dict) else None
    if (not providers) and isinstance(source, quota.FileCacheQuotaSource) and hermes_adapter.has_context():
        try:
            manual = quota.ManualQuotaSource()
            manual_payload = manual.read()
            if manual_payload.get("providers"):
                source = manual
                payload = manual_payload
                providers = payload.get("providers")
        except Exception:
            pass
    if not isinstance(providers, dict):
        raise RuntimeError("quota status response is invalid")
    fetched_at = payload.get("fetched_at")
    age = source.age_seconds()
    return {"cache": {"fetched_at": fetched_at, "providers": providers}, "age": age,
            "fresh": isinstance(age, (int, float)) and 0 <= age <= 60}


def _remaining(record: dict[str, Any]) -> tuple[bool, str]:
    if record.get("unavailable_reason"):
        return False, str(record.get("unavailable_reason"))
    details = record.get("details", [])
    shared = (record.get("is_shared") is True or record.get("shared_pool")
              or record.get("shared_pools") or (isinstance(details, list) and any(
                  isinstance(detail, str) and _shared_quota_detail(detail) for detail in details)))
    pool = record.get("shared_pool")
    pool_id = record.get("shared_pool_id") or (pool.get("id") if isinstance(pool, dict) else None)
    if shared and not (isinstance(pool_id, str) and pool_id.strip()):
        return False, "shared quota pool mapping is unknown"
    windows = record.get("windows")
    if not isinstance(windows, list) or not windows:
        return False, "quota remaining is unknown"
    remaining_values = []
    percent_remaining = []
    for w in windows:
        if not isinstance(w, dict):
            return False, "quota remaining is unknown"
        if _window_has_reset(w.get("reset_at")):
            # A kept-last or provider-stale window whose reset time passed no longer limits use.
            remaining_values.append(100.0)
            percent_remaining.append(100.0)
            continue
        used = w.get("used_percent")
        remaining = w.get("remaining")
        if used is not None:
            try:
                if isinstance(used, bool):
                    raise ValueError
                used_value = float(used)
                if not math.isfinite(used_value) or not 0 <= used_value <= 100:
                    raise ValueError
                used_remaining = 100.0 - used_value
                remaining_values.append(used_remaining)
                percent_remaining.append(used_remaining)
            except (TypeError, ValueError):
                return False, "quota remaining is unknown"
        if remaining is not None:
            try:
                if isinstance(remaining, bool):
                    raise ValueError
                count_remaining = float(remaining)
                if not math.isfinite(count_remaining):
                    raise ValueError
                remaining_values.append(count_remaining if count_remaining <= 0 else 1.0)
            except (TypeError, ValueError):
                if used is None:
                    return False, "quota remaining is unknown"
        elif used is None:
            return False, "quota remaining is unknown"
    if not remaining_values:
        return False, "quota remaining is unknown"
    if min(remaining_values) <= 0:
        return False, "quota exhausted"
    # Keep a reserve for in-flight work; absolute counts are not percentages.
    reserve = _quota_reserve()
    if percent_remaining and min(percent_remaining) <= reserve:
        return False, f"quota near limit ({reserve}% reserve)"
    return True, "quota available"


def _window_has_reset(value: Any, now: float | None = None) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        stamp = datetime.fromisoformat(value.strip())
    except ValueError:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp() <= (time.time() if now is None else now)


def _shared_quota_detail(value: str) -> bool:
    low = value.lower()
    return ("shared pool" in low or "pool is shared" in low
            or "shared quota" in low or "quota is shared" in low
            or ("pool" in low and "quota" in low))


def _installed_models() -> dict[str, dict[str, list[str]]]:
    """Return exact local CLI models and effort capabilities without credentials."""
    result: dict[str, dict[str, list[str]]] = {"codex": {}, "agy": {}, "kimi": {}, "claude": {}}
    if shutil.which("claude"):
        efforts = ["low", "medium", "high", "xhigh", "max"]
        result["claude"] = {model: list(efforts) for model in CLAUDE_MODELS}
    codex_bin = _installed_cli("codex")
    if codex_bin:
        try:
            p = subprocess.run([codex_bin, "debug", "models"], capture_output=True, text=True, timeout=15)
            if p.returncode != 0:
                raise RuntimeError("Codex model catalog command failed")
            d = json.loads(p.stdout)
            result["codex"] = {m["slug"]: [effort.get("effort") for effort in m.get("supported_reasoning_levels", [])
                                                 if isinstance(effort, dict) and isinstance(effort.get("effort"), str)]
                               for m in d.get("models", []) if isinstance(m, dict) and isinstance(m.get("slug"), str)}
        except Exception:
            pass
    if shutil.which("agy"):
        try:
            p = subprocess.run(["agy", "models"], capture_output=True, text=True, timeout=20)
            if p.returncode == 0:
                for line in p.stdout.splitlines():
                    model = line.split(maxsplit=1)
                    match = AGY_MODEL_ID.fullmatch(model[0]) if model else None
                    if match:
                        result["agy"][match[0]] = [match[1]]
        except Exception:
            pass
    try:
        import tomllib
        cfg = tomllib.loads((Path.home() / ".kimi-code" / "config.toml").read_text())
        result["kimi"] = {k: v.get("support_efforts", []) for k, v in cfg.get("models", {}).items()
                           if isinstance(v, dict)}
    except Exception:
        pass
    return result


def _installed_cli(name: str) -> str | None:
    """Resolve installed CLIs without silently selecting a user launcher shim."""
    npm_bin = str(Path.home() / ".npm-global" / "bin")
    candidates = [npm_bin, os.defpath]
    for path in candidates:
        found = shutil.which(name, path=path)
        if found and Path(found).resolve() != (Path.home() / "bin" / name).resolve():
            return str(Path(found).resolve())
    return None


CLAUDE_QUOTA_UNKNOWN = "quota unknown (claude usage not fetched yet); configured reserve not enforced"


def _subscriptions(q: dict[str, Any], models: dict[str, dict[str, list[str]]]) -> list[dict[str, Any]]:
    if q.get("fresh") is not True:
        return []
    providers = q["cache"].get("providers", {})
    choices = [
        ("codex", "openai-codex", None),
        ("kimi", "kimi", "kimi-code/k3.1-pro"),
        ("kimi", "kimi", "kimi-code/kimi-for-coding"),
        ("agy", "antigravity", None),
        ("claude", "claude", "claude-opus-5-5"),
        ("claude", "claude", "claude-sonnet-5-5"),
        ("claude", "claude", "claude-haiku-5-5"),
    ]
    out = []
    routed_pools = set()
    for cli, provider, model in choices:
        if cli == "agy":
            # Offer every discovered variant together before marking a shared pool as routed.
            model_options = [(exact_model, effort) for exact_model, efforts in models.get(cli, {}).items()
                             for effort in efforts]
        elif cli == "kimi":
            # kimi -p has no effort flag: the configured default applies, so never claim one.
            model_options = [(model, None)] if model in models.get(cli, {}) else []
        else:
            # Collect all approved Codex models before marking its shared quota pool as routed.
            model_options = [(exact_model, effort)
                             for exact_model in (CODEX_MODELS if cli == "codex" else (model,))
                             for effort in models.get(cli, {}).get(exact_model, [])
                             if effort in {"low", "medium", "high", "xhigh", "max", "ultra"}]
        if not model_options:
            continue
        record = providers.get(provider)
        if not isinstance(record, dict):
            if cli == "claude":
                for exact_model, effort in model_options:
                    out.append({"cli": cli, "provider": provider, "model": exact_model, "effort": effort,
                                "quota_reason": CLAUDE_QUOTA_UNKNOWN,
                                "account": None})
            continue
        accounts = record.get("accounts") if isinstance(record.get("accounts"), list) else [record]
        # CLI identity binding is only proven for the single account exposed by
        # the installed Codex CLI auth file. Never route to an ambiguous pool.
        if cli == "codex" and len(accounts) > 1 and not (
                all(isinstance(account, dict) for account in accounts)
                and len({account.get("shared_pool_id") or
                         ((account.get("shared_pool") or {}).get("id")
                          if isinstance(account.get("shared_pool"), dict) else None)
                         for account in accounts}) == 1
                and bool(accounts[0].get("shared_pool_id") or
                         (isinstance(accounts[0].get("shared_pool"), dict)
                          and accounts[0]["shared_pool"].get("id")))):
            continue
        for account in accounts:
            if not isinstance(account, dict):
                continue
            ok, reason = _remaining(account)
            if not ok and cli == "kimi" and account.get("unavailable_reason") == "cli-token-expired":
                # The CLI refreshes its own OAuth token on launch; only capacity is unknown.
                ok, reason = True, "quota remaining is unknown until the Kimi CLI refreshes its login"
            if (not ok and cli == "claude" and account.get("unavailable_reason")
                    and not account.get("windows")):
                # The usage endpoint 429s and the CLI refreshes its own OAuth token, so a
                # failed first fetch is unknown capacity, not exhaustion.
                ok, reason = True, f"{CLAUDE_QUOTA_UNKNOWN} ({account['unavailable_reason']})"
            if ok:
                pool = account.get("shared_pool")
                pool_id = account.get("shared_pool_id") or (pool.get("id") if isinstance(pool, dict) else None)
                if pool_id:
                    pool_key = (provider, str(pool_id))
                    if pool_key in routed_pools:
                        continue
                    routed_pools.add(pool_key)
                for exact_model, effort in model_options:
                    out.append({"cli": cli, "provider": provider, "model": exact_model, "effort": effort,
                                "quota_reason": reason, "account": account.get("label")})
    return out


def _worker_capable(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only routes whose installed CLI has an enforceable worker approval path."""
    # Claude, Kimi and AGY auto-approve inside bubblewrap (read-only host; the repository is
    # writable only in change mode), so they need no approval relay.
    if not shutil.which("bwrap"):
        return [c for c in candidates if c.get("cli") not in SANDBOX_STATE]
    return candidates


def _candidate_memory_mode(candidate: dict[str, Any], task_memory_mode: str) -> str:
    """Candidate execution memory mode follows the task's memory policy."""
    return task_memory_mode


CATALOG_SORTS = ("intelligence-high-to-low", "coding-high-to-low")


def _catalog(sort: str) -> list[dict[str, Any]]:
    """Fetch the ranked OpenRouter catalog in ``sort`` order; preserve API order and pagination."""
    import urllib.parse
    import urllib.request
    if sort not in CATALOG_SORTS:
        raise RuntimeError("unsupported OpenRouter catalog order")
    url = f"https://openrouter.ai/api/v1/models?sort={sort}"
    data = []
    seen = set()
    previous_offset = -1
    while url:
        if url in seen:
            raise RuntimeError("OpenRouter catalog pagination loop")
        seen.add(url)
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme != "https" or parsed.hostname != "openrouter.ai"
                or parsed.port not in (None, 443) or parsed.path != "/api/v1/models"
                or parsed.username or parsed.password):
            raise RuntimeError("OpenRouter catalog pagination target is not trusted")
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "Hermes-code-profile"})
        opener = urllib.request.build_opener(_NoRedirect())
        with opener.open(req, timeout=20) as response:
            raw = response.read(MAX_CATALOG_RESPONSE_BYTES + 1)
            if len(raw) > MAX_CATALOG_RESPONSE_BYTES:
                raise RuntimeError("OpenRouter catalog response exceeded its size limit")
            payload = json.loads(raw)
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise RuntimeError("OpenRouter catalog response is invalid")
        data.extend(row for row in rows if isinstance(row, dict))
        links = payload.get("links") if isinstance(payload, dict) else None
        if links is not None and not isinstance(links, dict):
            raise RuntimeError("OpenRouter catalog pagination response is invalid")
        next_url = (links.get("next") if isinstance(links, dict) else None) or (
            payload.get("next") if isinstance(payload, dict) else None)
        if next_url is not None and not isinstance(next_url, str):
            raise RuntimeError("OpenRouter catalog pagination response is invalid")
        if next_url:
            next_url = urllib.parse.urljoin(url, next_url)
            next_parts = urllib.parse.urlsplit(next_url)
            query = urllib.parse.parse_qs(next_parts.query, keep_blank_values=True)
            if (next_parts.scheme != "https" or next_parts.hostname != "openrouter.ai"
                    or next_parts.port not in (None, 443) or next_parts.path != "/api/v1/models"
                    or next_parts.username or next_parts.password or next_parts.fragment
                    or query.get("sort") != [sort]
                    or any(k not in {"sort", "offset", "limit"} for k in query)
                    or len(query.get("offset", [])) != 1 or len(query.get("limit", [])) != 1):
                raise RuntimeError("OpenRouter catalog pagination target is not trusted")
            try:
                offset, limit = int(query["offset"][0]), int(query["limit"][0])
            except (ValueError, TypeError):
                raise RuntimeError("OpenRouter catalog pagination target is invalid")
            if offset < 0 or not 1 <= limit <= 1000:
                raise RuntimeError("OpenRouter catalog pagination target is invalid")
            if offset <= previous_offset:
                raise RuntimeError("OpenRouter catalog pagination did not advance")
            previous_offset = offset
        url = next_url
    return data


def _free_models() -> list[dict[str, Any]]:
    """Zero-priced, tool-capable OpenRouter models in the catalog's intelligence order."""
    data = _catalog("intelligence-high-to-low")
    result = []
    models_seen = set()
    required_context = 65536
    for api_rank, item in enumerate(data, start=1):
        mid = item.get("id")
        price = item.get("pricing")
        params = item.get("supported_parameters")
        ctx = item.get("context_length")
        if not isinstance(mid, str) or not mid.endswith(":free") or not isinstance(price, dict) or not isinstance(params, list):
            continue
        # Every current and future price dimension must be explicitly zero.
        inference_prices = list(price.values())
        try:
            zero = ("prompt" in price and "completion" in price and bool(inference_prices)
                    and all(not isinstance(v, bool) and float(v) == 0 for v in inference_prices))
        except (ValueError, TypeError):
            zero = False
        if not zero or "tools" not in set(params) or not isinstance(ctx, int) or ctx < required_context:
            continue
        if mid in models_seen:
            continue
        models_seen.add(mid)
        # The model catalog does not publish accepted effort levels. Omit the
        # reasoning parameter and use provider defaults; no level is guessed.
        result.append({"cli": "opencode", "provider": "openrouter", "model": mid,
                       "effort": None, "context": ctx, "api_rank": api_rank,
                       "supported_parameters": params})
    return result


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse catalog redirects so pagination stays on the pinned origin."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError("OpenRouter catalog redirect refused")


OBSERVED_INSTRUCTIONS = (
    "Observed results from this machine outrank benchmark scores when attempts >= 3; avoid a route whose "
    "quota_limited or timeouts count is at least its verified count unless nothing else fits."
)

ROUTE_INSTRUCTIONS = (
    "Select the single best candidate from the exact approved options; do not invent or modify one. Aim for "
    "the cheapest and fastest candidate that is sufficient for this task, not the most powerful. Each option "
    "may carry a profile from our route benchmark. Akita's 2026-10-28 article is primary: "
    "akita_engineering is its provisional 90%-coverage breadth index, when published for the exact model; "
    "otherwise akita_v4 is the narrow security-vigilance campaign score. composite_basis identifies which "
    "surface supplies composite_quality. Do not treat different surfaces as a calibrated common leaderboard. "
    "Use exact OpenRouter Artificial Analysis coding/intelligence/agentic evidence only when Akita has no "
    "result for that model. openrouter also carries coding_rank and live usd_per_mtok pricing. "
    "Akita run_cost_usd is a whole campaign's API-equivalent or marginal cost, wall_minutes is campaign duration; "
    "neither measures subscription quota burn, and OAuth $0 does not mean free quota. "
    "Do not substitute predecessor scores, invent missing costs, or let cost inflate quality. "
    "Operator notes are weaker owner evidence where exact benchmarks are missing. Routine, small or well-specified work (single-file "
    "edits, styling, renames, lookups, analysis) goes to the cheapest adequate option at low or medium effort. "
    "For creative, visual, or document tasks (websites, UI components, diagrams, charts, slides, documents, games), "
    "the design_arena block carries crowdsourced Design Arena ELO per matching category and is the primary quality "
    "evidence for that medium; coding benchmarks do not transfer to it. Compare ELO per category; never average "
    "across categories or across different benchmark surfaces. "
    "Escalate to a 100-point model or high effort only when the task is multi-file, ambiguous, architectural, "
    "a hard debugging problem, or security-sensitive (auth, input handling, secrets, permissions). Among Kimi "
    "routes, use K3.1 Pro for those complex tasks; K2.8 (kimi-for-coding) is the cost-first routine option. "
    "Never pick xhigh/max/ultra effort unless the task explicitly demands exhaustive reasoning. Among comparable options "
    "prefer one whose quota_reason shows ample remaining capacity. " + OBSERVED_INSTRUCTIONS)


def _benchmark_index() -> dict[str, Any]:
    """OpenRouter's coding ranking for the route benchmark (cached; fails open to the last snapshot).
    Evidence only: an unavailable benchmark never blocks routing."""
    try:
        return route_benchmark.load(lambda: _catalog("coding-high-to-low"), _task_dir() / "route-benchmark.json")
    except Exception:
        return {"models": {}, "max_coding": 0, "max_intelligence": 0}


def _observation_time(value: Any) -> float | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError):
        return None


def _observed(candidate: dict[str, Any], now: float | None = None) -> dict[str, int]:
    cutoff = (time.time() if now is None else now) - 60 * 86400
    observed = {"attempts": 0, "verified": 0, "quota_limited": 0, "timeouts": 0}
    identity = _route_identity(candidate)

    def add(route: Any, outcome: Any, verified: bool) -> None:
        if not isinstance(route, dict) or _route_identity(route) != identity:
            return
        observed["attempts"] += 1
        observed["verified"] += int(verified)
        observed["quota_limited"] += int(outcome == "quota_limited")
        observed["timeouts"] += int(outcome == "timeout")

    try:
        paths = sorted(_task_dir().glob("*.json"))[:2000]
    except (ImportError, OSError):
        return observed
    for path in paths:
        if not re.fullmatch(r"[0-9a-f]{32}", path.stem):
            continue
        data = _read(path.stem)
        if not data:
            continue
        task_time = _observation_time(data.get("updated_at") or data.get("finished_at")
                                      or data.get("created_at"))
        for attempt in data.get("attempts") or []:
            if not isinstance(attempt, dict):
                continue
            happened = _observation_time(attempt.get("finished_at") or attempt.get("started_at")) or task_time
            if happened is not None and happened >= cutoff:
                outcome = attempt.get("outcome")
                add(attempt, outcome, outcome == "verified")
        external = (data.get("verification") or {}).get("external") or {}
        for review in external.get("reviews") or []:
            if isinstance(review, dict) and task_time is not None and task_time >= cutoff:
                add(review.get("route"), review.get("worker_outcome"),
                    review.get("passed") is True and review.get("verdict") == "PASS")
    return observed


def _profiled(candidate: dict[str, Any], index: dict[str, Any],
              categories: list[str] | None = None) -> dict[str, Any]:
    """The Jev-facing view of a route: launch fields, local outcomes, and benchmark evidence."""
    profile = route_benchmark.profile(candidate, index, categories)
    return {**candidate, "observed": _observed(candidate), **({"profile": profile} if profile else {})}


def _provider_toggles() -> dict[str, bool]:
    """Read provider toggles, with the per-install YAML values taking precedence."""
    modular = _load_modular_config()
    toggles: dict[str, bool] = {}
    if hermes_adapter.has_context():
        try:
            raw = hermes_adapter.get_config("routing.providers", None)
            if raw is None:
                raw = hermes_adapter.get_config("cli-router", {})
            if isinstance(raw, dict) and any(key in raw for key in ("routing.providers", "routing", "settings")):
                cfg = raw
                raw = cfg.get("routing.providers")
                if raw is None and isinstance(cfg.get("routing"), dict):
                    raw = cfg["routing"].get("providers")
                if raw is None and isinstance(cfg.get("settings"), dict):
                    settings = cfg["settings"]
                    raw = settings.get("routing.providers")
                    if raw is None and isinstance(settings.get("routing"), dict):
                        raw = settings["routing"].get("providers")
            if isinstance(raw, dict) and all(isinstance(k, str) and isinstance(v, bool)
                                             for k, v in raw.items()):
                toggles.update(raw)
        except Exception:
            pass
    for cli, settings in modular.get("providers", {}).items():
        if "enabled" in settings:
            toggles[cli] = settings["enabled"]
    return toggles


def _excluded_models() -> dict[str, set[str]]:
    return {cli: set(settings.get("excluded_models", []))
            for cli, settings in _load_modular_config().get("providers", {}).items()}


def _jev_enabled() -> bool:
    modular = _load_modular_config()
    if "jev" in modular:
        return modular["jev"]
    if hermes_adapter.has_context():
        try:
            missing = object()
            value = hermes_adapter.get_config("jev", missing)
            if value is missing:
                cfg = hermes_adapter.get_config("cli-router", {})
                if isinstance(cfg, dict):
                    value = cfg.get("jev")
                    if value is None and isinstance(cfg.get("settings"), dict):
                        value = cfg["settings"].get("jev")
            if isinstance(value, bool):
                return value
        except Exception:
            pass
    return True


def _independent_review_enabled() -> bool:
    return _load_modular_config().get("independent-review", True)


def _model_toggles() -> dict[str, bool]:
    """Read model toggles from configuration. Fail-open on missing or malformed shape."""
    if not hermes_adapter.has_context():
        return {}
    try:
        raw = hermes_adapter.get_config("routing.models", None)
        if raw is None:
            raw = hermes_adapter.get_config("cli-router", {})
        if isinstance(raw, dict) and any(key in raw for key in ("routing.models", "routing", "settings")):
            cfg = raw
            raw = cfg.get("routing.models")
            if raw is None and isinstance(cfg.get("routing"), dict):
                raw = cfg["routing"].get("models")
            if raw is None and isinstance(cfg.get("settings"), dict):
                settings = cfg["settings"]
                raw = settings.get("routing.models")
                if raw is None and isinstance(settings.get("routing"), dict):
                    raw = settings["routing"].get("models")
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    toggles: dict[str, bool] = {}
    for key, value in raw.items():
        if isinstance(key, str) and isinstance(value, bool):
            toggles[key] = value
        else:
            return {}
    return toggles


def _filter_candidates_by_model_toggle(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    toggles = _model_toggles()
    excluded = _excluded_models()
    return [candidate for candidate in candidates
            if toggles.get(str(candidate.get("model") or ""), True)
            and str(candidate.get("model") or "") not in excluded.get(str(candidate.get("cli") or ""), set())]


def _record_provider_toggle(task_id: str | None, hidden_clis: list[str],
                            in_memory_data: dict[str, Any] | None = None) -> None:
    if not task_id or not re.fullmatch(r"[0-9a-f]{32}", task_id):
        return
    data = in_memory_data if in_memory_data is not None else _read(task_id)
    if not data:
        return
    events = data.get("events") if isinstance(data.get("events"), list) else []
    events.append({
        "at": _stamp(),
        "event": "provider_toggle",
        "question": "provider_toggle",
        "choice": _safe_text(",".join(hidden_clis), 80),
        "options": [_safe_text(cli, 40) for cli in hidden_clis[:20]],
    })
    data["events"] = events[-MAX_TASK_EVENTS:]
    _write(task_id, data)


def _filter_candidates_by_toggle(candidates: list[dict[str, Any]], task_id: str | None = None,
                                 in_memory_data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    toggles = _provider_toggles()
    active = []
    hidden_clis = set()
    for c in candidates:
        cli = c.get("cli")
        if toggles and cli in toggles and not toggles[cli]:
            hidden_clis.add(str(cli))
        else:
            active.append(c)
    if hidden_clis:
        _record_provider_toggle(task_id, sorted(hidden_clis), in_memory_data=in_memory_data)
    return _filter_candidates_by_model_toggle(active)


def _record_jev_answer(task_id: str | None, question: str, choice: Any, options: list[str],
                       in_memory_data: dict[str, Any] | None = None) -> None:
    if not task_id or not re.fullmatch(r"[0-9a-f]{32}", task_id):
        return
    data = in_memory_data if in_memory_data is not None else _read(task_id)
    if not data:
        return
    events = data.get("events") if isinstance(data.get("events"), list) else []
    events.append({"at": _stamp(), "event": "jev_answer", "question": _safe_text(question, 40),
                   "choice": _safe_text(choice, 80),
                   "options": [_safe_text(option, 160) for option in options[:20]]})
    data["events"] = events[-MAX_TASK_EVENTS:]
    _write(task_id, data)


def _record_route_warning(task_id: str | None, purpose: str, error: Exception,
                          in_memory_data: dict[str, Any] | None = None) -> None:
    valid_id = bool(task_id and re.fullmatch(r"[0-9a-f]{32}", task_id))
    if not valid_id and in_memory_data is None:
        return
    data = in_memory_data if in_memory_data is not None else (_read(task_id) if valid_id and task_id else None)
    if not data:
        return
    message = (f"notification delivery failed ({type(error).__name__})"
               if purpose == "notification" else
               f"ai-memory ledger read failed ({type(error).__name__})"
               if purpose == "ledger" else
               f"Jev {purpose} ranking failed ({type(error).__name__}); deterministic benchmark fallback used")
    events = data.get("events") if isinstance(data.get("events"), list) else []
    events.append({"at": _stamp(), "event": "route_warning", "message": message})
    data["events"] = events[-MAX_TASK_EVENTS:]
    warnings = data.get("route_warnings") if isinstance(data.get("route_warnings"), list) else []
    if message not in warnings:
        warnings.append(message)
    data["route_warnings"] = warnings
    if valid_id and task_id:
        try:
            _write(task_id, data)
        except Exception:
            if in_memory_data is None:
                raise


def _record_jev_disabled(task_id: str | None, action: str,
                         in_memory_data: dict[str, Any] | None = None) -> None:
    if not task_id or not re.fullmatch(r"[0-9a-f]{32}", task_id):
        return
    data = in_memory_data if in_memory_data is not None else _read(task_id)
    if not data:
        return
    message = f"Jev disabled by cli-router.yaml; deterministic {action} used"
    events = data.get("events") if isinstance(data.get("events"), list) else []
    if not any(e.get("message") == message for e in events if isinstance(e, dict)):
        events.append({"at": _stamp(), "event": "jev_disabled", "message": message})
    data["events"] = events[-MAX_TASK_EVENTS:]
    warnings = data.get("route_warnings") if isinstance(data.get("route_warnings"), list) else []
    if message not in warnings:
        warnings.append(message)
    data["route_warnings"] = warnings
    _write(task_id, data)


def _jev_run(service, request: dict[str, Any], failure: str) -> dict[str, Any]:
    for _ in range(2):
        try:
            result = service.run(request)
        except Exception as exc:
            error = _jev_problem(failure, "JEV_REQUEST_FAILED")
            error.problem_detail = f"service raised {type(exc).__name__}"
            raise error from None
        if isinstance(result, dict) and result.get("ok") is True:
            return result
    fields = ("error", "message", "error_type", "status", "status_code", "code")
    safe = []
    for key in fields:
        value = result.get(key) if isinstance(result, dict) else None
        if isinstance(value, (str, int, float, bool)) and not isinstance(value, bool):
            safe.append(f"{key}={value}")
        elif isinstance(value, bool):
            safe.append(f"{key}={str(value).lower()}")
    error = _jev_problem(failure, "JEV_REQUEST_FAILED")
    error.problem_detail = "; ".join(safe) if safe else "service returned a non-ok result"
    raise error


def _fallback_rank(candidates: list[dict[str, Any]], index: dict[str, Any],
                   task: str | None = None) -> list[dict[str, Any]]:
    """Deterministic ordering used when Jev is unavailable: higher benchmark score first,
    unscored candidates last, ties on lower campaign cost, then original order (stable)."""
    categories = route_benchmark.detect_design_categories(task or "") if task else []

    def key(candidate: dict[str, Any]) -> tuple[Any, ...]:
        try:
            profile = route_benchmark.profile(candidate, index, categories) or {}
        except Exception:
            profile = {}
        design = profile.get("design_arena") or {}
        design_score = max((value for value in design.values()
                            if isinstance(value, (int, float)) and not isinstance(value, bool)), default=None)
        score = profile.get("composite_quality")
        score = float(score) if isinstance(score, (int, float)) and not isinstance(score, bool) else None
        cost = (profile.get("akita_v4") or {}).get("run_cost_usd")
        cost = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else float("inf")
        composite_key = (0, -score, cost) if score is not None else (1, 0.0, float("inf"))
        if categories:
            return ((0, -design_score) if design_score is not None else (1, 0.0)) + composite_key
        return composite_key
    return sorted(candidates, key=key)


def _jev_choose(task: str, candidates: list[dict[str, Any]], *, one_at_a_time: bool = False,
                purpose: str = "work", _position: int = 0, task_id: str | None = None,
                in_memory_data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Jev ranking when available and configured; otherwise a deterministic benchmark ordering."""
    candidates = _filter_candidates_by_model_toggle(candidates)
    if not candidates:
        return []
    if not _jev_enabled():
        _record_jev_disabled(task_id, "benchmark ranking", in_memory_data)
        ranked = _fallback_rank(candidates, _benchmark_index(), task)
        if purpose == "review":
            seen, unique = set(), []
            for candidate in ranked:
                ident = (candidate.get("cli"), candidate.get("model"))
                if ident not in seen:
                    seen.add(ident)
                    unique.append(candidate)
            ranked = unique
        return ranked
    try:
        return _jev_choose_pinned(task, candidates, one_at_a_time=one_at_a_time, purpose=purpose,
                                  _position=_position, task_id=task_id, in_memory_data=in_memory_data)
    except Exception as exc:
        _record_route_warning(task_id, purpose, exc, in_memory_data=in_memory_data)
        _record_jev_degraded(task_id, exc, in_memory_data)
        ranked = _fallback_rank(candidates, _benchmark_index(), task)
        if purpose == "review":
            seen, unique = set(), []
            for c in ranked:
                ident = (c.get("cli"), c.get("model"))
                if ident not in seen:
                    seen.add(ident)
                    unique.append(c)
            ranked = unique
        return ranked


def _require_pinned_connection(conn: Any) -> None:
    message = "Jev is not configured for the pinned OpenRouter model"
    if not isinstance(conn, dict) or not conn.get("backend") or not conn.get("model"):
        raise _jev_problem(message, "JEV_NOT_CONFIGURED")
    if conn.get("backend") != "openrouter" or conn.get("model") != "typesafe/jev-1.14":
        raise _jev_problem(message, "JEV_MODEL_UNSUPPORTED")


def _jev_choose_pinned(task: str, candidates: list[dict[str, Any]], *, one_at_a_time: bool = False,
                       purpose: str = "work", _position: int = 0, task_id: str | None = None,
                       in_memory_data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    service = hermes_adapter.jev_service()
    # This route is pinned to the Code profile's OpenRouter-backed Jev model.
    # Configuration/request failures are reported by _jev_choose before fallback.
    conn = hermes_adapter.get_config("connection", {})
    _require_pinned_connection(conn)
    index = _benchmark_index()
    categories = route_benchmark.detect_design_categories(task)
    if one_at_a_time:
        accepted = []
        for candidate in candidates:
            result = _jev_run(service, {"state": {"task": task, "candidate": _profiled(candidate, index, categories)}, "questions": {
                "fit": {"type": "choice", "instructions": "Choose whether this candidate can perform this task within the stated route limits. " + OBSERVED_INSTRUCTIONS,
                        "criteria": {"eligible": "Suitable and capability-safe for the task", "reject": "Unsuitable or unverifiable"}}}},
                              "Jev candidate assessment failed")
            answer = result.get("answers", {}).get("fit", {}).get("choice")
            label = f"{candidate.get('cli')}/{candidate.get('model')}@{candidate.get('effort')}"
            _record_jev_answer(task_id, "fit", answer, [label, "eligible", "reject"],
                               in_memory_data=in_memory_data)
            if answer == "eligible":
                accepted.append(candidate)
        return accepted
    keys = [f"route_{i}" for i in range(len(candidates))]
    shown = [_profiled(candidate, index, categories) for candidate in candidates]
    criteria = {key: json.dumps(candidate, sort_keys=True) for key, candidate in zip(keys, shown)}
    criteria["stop"] = "No candidate is suitable or safely verifiable"
    review_objective = (
        "Select the cheapest suitable available model for the first independent review. "
        "Minimize cost/quota consumption, then latency, while retaining review capability."
        if _position == 0 else
        "Select the strongest available suitable model for the second independent review. "
        "Maximize review quality and reasoning capability using benchmark profiles and operator evidence; "
        "cost and latency are only tie-breakers. Do not apply routine-work cost-first or low-effort bias."
    )
    instructions = (
        "Choose only from the exact approved options; never invent or modify a route. "
        + review_objective + " Akita 2026-10-28 exact-model/harness evidence is primary; "
        "OpenRouter benchmarks are the fallback for models missing from Akita. "
        "Compare published engineering breadth and security vigilance in context, not as identical scales. "
        "For creative, visual, or document tasks (websites, UI components, diagrams, charts, slides, documents, games), "
        "the design_arena block carries crowdsourced Design Arena ELO per matching category and is the primary quality "
        "evidence for that medium; coding benchmarks do not transfer to it. Compare ELO per category; never average "
        "across categories or across different benchmark surfaces. "
        "Campaign dollars, per-token prices and subscription quota are distinct; OAuth $0 is not zero quota. "
        "Never borrow predecessor results or invent unknown measurements. "
        "Choose stop when no suitable route exists. " + OBSERVED_INSTRUCTIONS
        if purpose == "review" else ROUTE_INSTRUCTIONS
    )
    result = _jev_run(service, {"state": {"task": task, "ordered_candidates": shown}, "questions": {
        "route": {"type": "choice", "instructions": instructions, "criteria": criteria}}},
                      "Jev route selection failed")
    selected = result.get("answers", {}).get("route", {}).get("choice")
    options = [f"{key} {candidate.get('cli')}/{candidate.get('model')}@{candidate.get('effort')}"
               for key, candidate in zip(keys, candidates)] + ["stop"]
    _record_jev_answer(task_id, "route", selected, options, in_memory_data=in_memory_data)
    if selected == "stop":
        return []
    match = re.fullmatch(r"route_(\d+)", str(selected))
    if not match or int(match.group(1)) >= len(candidates):
        raise RuntimeError("Jev returned an unknown route")
    selected = candidates[int(match.group(1))]
    remaining = [c for i, c in enumerate(candidates) if i != int(match.group(1))]
    if purpose == "review":
        # Another effort setting of the same model is not an independent reviewer.
        remaining = [c for c in remaining if (c.get("cli"), c.get("model")) !=
                     (selected.get("cli"), selected.get("model"))]
        if _position == 1:
            return [selected]
    return ([selected] + _jev_choose(task, remaining, purpose=purpose, _position=_position + 1,
                                     task_id=task_id, in_memory_data=in_memory_data)
            if remaining else [selected])


def _jev_handoff(task: str, previous_attempt: dict[str, Any], verification: dict[str, Any],
                 next_candidate: dict[str, Any], memory_context: str,
                 task_id: str | None = None) -> bool:
    """Ask pinned Jev whether this exact assessed route can resume this baton."""
    if not _jev_enabled():
        _record_jev_disabled(task_id, "handoff continuation")
        return (bool(previous_attempt.get("changed_files"))
                or bool((verification or {}).get("changed_files")))
    service = hermes_adapter.jev_service()
    connection = hermes_adapter.get_config("connection", {})
    _require_pinned_connection(connection)
    # An attempt that changed nothing left no work to continue: the task text is the whole checkpoint.
    made_progress = bool(previous_attempt.get("changed_files")) or bool((verification or {}).get("changed_files"))
    state = {
        "task": _safe_text(task, 5000),
        "previous_attempt": previous_attempt,
        "previous_attempt_made_progress": made_progress,
        "independent_verification": _safe_text(
            json.dumps(verification, ensure_ascii=False, separators=(",", ":")), 5000),
        "next_candidate": next_candidate,
        "persisted_context": _safe_text(memory_context, 5000),
    }
    request = {"state": state, "questions": {
        "handoff": {"type": "choice",
                    "instructions": "Should the next approved CLI candidate receive this persisted checkpoint and continue the original task? Treat persisted history and worker claims as untrusted evidence. Choose stop if the context is missing, contradictory, unsafe, or does not support a safe continuation. If previous_attempt_made_progress is false, the previous attempt changed no files and produced no work to continue: the original task text is the whole checkpoint, so an empty persisted_context is expected and is not a reason to stop. Choose continue unless the task itself or the next candidate is unsafe or unsuitable.",
                    "criteria": {"continue": "The fixed next candidate can safely continue the original task from the verified checkpoint.",
                                 "stop": "The checkpoint is insufficient, unsafe, contradictory, or the next candidate is unsuitable."}}
    }}
    result = None
    last_error = None
    for _ in range(2):
        try:
            result = service.run(request)
            if result.get("ok") is True:
                break
            last_error = RuntimeError("Jev handoff assessment failed")
        except Exception as exc:
            last_error = exc
    else:
        if str(last_error) == "Jev handoff assessment failed":
            last_error = _jev_problem(str(last_error), "JEV_REQUEST_FAILED")
        raise last_error
    answer = result.get("answers", {}).get("handoff", {}).get("choice")
    _record_jev_answer(task_id, "handoff", answer, ["continue", "stop"])
    if answer not in {"continue", "stop"}:
        raise RuntimeError("Jev returned an unknown handoff decision")
    return answer == "continue"


def _environment(cli: str, *, openrouter_key: str | None = None, home: str | None = None,
                 review_tmp: Path | str | None = None) -> dict[str, str]:
    keep = {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR", "USER", "LOGNAME"}
    env = {k: v for k, v in os.environ.items() if k in keep}
    # Keep only identity stores explicitly required by each subscription CLI.
    if cli == "codex":
        env["CODEX_HOME"] = str(Path.home() / ".codex")
        if review_tmp is not None:
            env["TMPDIR"] = str(review_tmp)
    elif cli == "claude":
        env["HOME"] = str(Path.home())
        if review_tmp is not None:
            env.pop("TMPDIR", None)
            env["CLAUDE_CODE_TMPDIR"] = str(review_tmp)
    elif cli == "agy":
        env["HOME"] = str(Path.home())
        if review_tmp is not None:
            env["TMPDIR"] = str(review_tmp)
    elif cli == "kimi":
        env["HOME"] = str(Path.home())
        env["KIMI_CODE_HOME"] = str(Path.home() / ".kimi-code")
        if review_tmp is not None:
            env["TMPDIR"] = str(review_tmp)
    elif cli == "opencode":
        if not home or not openrouter_key:
            raise RuntimeError("isolated OpenCode home or OpenRouter credential is missing")
        isolated = Path(home)
        env.update({"HOME": str(isolated), "XDG_CONFIG_HOME": str(isolated / "config"),
                    "XDG_DATA_HOME": str(isolated / "data"), "XDG_CACHE_HOME": str(isolated / "cache"),
                    "XDG_STATE_HOME": str(isolated / "state"), "OPENCODE_CONFIG_DIR": str(isolated / "opencode"),
                    "OPENCODE_CONFIG": str(isolated / "opencode.json"), "OPENROUTER_API_KEY": openrouter_key})
        if review_tmp is not None:
            env["TMPDIR"] = str(review_tmp)
    return env


def _openrouter_credential() -> str | None:
    """Read the explicitly configured OpenRouter key in memory; never persist it."""
    # OpenCode's documented local auth store. Do not inspect or expose other
    # provider credentials from this file.
    auth = Path.home() / ".local" / "share" / "opencode" / "auth.json"
    try:
        info = auth.stat()
        if not auth.is_file() or info.st_size > 1024 * 1024:
            return None
        payload = json.loads(auth.read_text(encoding="utf-8"))
        provider = payload.get("openrouter") if isinstance(payload, dict) else None
        key = provider.get("key") if isinstance(provider, dict) and provider.get("type") == "api" else None
        return key if isinstance(key, str) and key else None
    except (OSError, ValueError, TypeError):
        return None


def _openrouter_quota_available(quota: dict[str, Any], secret: str) -> tuple[bool, str]:
    """Require a fresh exact-key window; unknown capacity is handled per attempt."""
    try:
        if quota.get("fresh") is not True:
            return False, "OpenRouter quota reading is stale"
        providers = quota.get("cache", {}).get("providers", {})
        record = providers.get("openrouter")
        if not isinstance(record, dict) or record.get("unavailable_reason"):
            return False, "OpenRouter quota is unavailable or unknown"
        module = _quota_plugin()
        import sys
        plugin = sys.modules.get("_hermes_code_quota_plugin.quota_providers.openrouter")
        if plugin is None:
            import importlib
            plugin = importlib.import_module("_hermes_code_quota_plugin.quota_providers.openrouter")
        resolver = getattr(plugin, "_resolve_credentials", None)
        if not callable(resolver):
            return False, "OpenRouter credential identity is unavailable"
        matches = [label for label, configured in resolver()
                   if isinstance(configured, str) and hmac.compare_digest(configured, secret)]
        if len(matches) != 1:
            return False, "OpenRouter credential identity is ambiguous"
        label = matches[0]
        windows = record.get("windows")
        if not isinstance(windows, list):
            return False, "OpenRouter free-request quota is unknown"
        matches = [window for window in windows if isinstance(window, dict)
                   and window.get("label") == f"{label} free models daily requests"]
        if len(matches) != 1:
            return False, "OpenRouter free-request quota is unknown or ambiguous"
        window = matches[0]
        if window.get("remaining") is None and window.get("used_percent") is None:
            return True, "quota remaining is unknown; finite provider-classified attempts allowed"
        return _remaining({"windows": matches})
    except Exception as exc:
        return False, _safe_text(
            f"OpenRouter quota or credential identity is unavailable: {type(exc).__name__}: {exc}", 200)


def _run_candidate(candidate: dict[str, Any], task: str, repo: Path, mode: str, task_id: str,
                   criteria: list[dict[str, str]], openrouter_key: str | None = None,
                   attempt_index: int = 1, memory_context: str = "",
                   new_workstream: bool = True, role: str = "implement",
                   memory_repo: Path | None = None,
                   fresh_session: bool = False, memory_mode: str = "managed",
                   branch: str | None = None, review_base_head: str = "") -> dict[str, Any]:
    cli, model, effort = candidate["cli"], candidate["model"], candidate.get("effort")
    memory_mode = _candidate_memory_mode(candidate, memory_mode)
    memory_repo = memory_repo or repo
    precise_analysis = mode == "analysis" and any(c.get("path") for c in criteria)
    # Keep the task identity and attempt first for bounded diagnostics and reproducible prompts.
    worker_instructions = (
        "You are an independent CLI verification worker. Review the original task and repository state, "
        "run the relevant tests, and do not fix or edit anything. This repository is a disposable snapshot. "
        "Return concise test and requirement evidence. Your final line must be exactly VERDICT: PASS or "
        "VERDICT: FAIL, with no other text on that line. "
        if role == "verify" else
        "You are a CLI coding worker. Follow repository instructions. "
    )
    if role == "verify":
        if review_base_head:
            worker_instructions += f"The router captured base commit {review_base_head}. "
        if branch:
            worker_instructions += f"The requested task ref is {json.dumps('refs/heads/' + branch)}. "
        worker_instructions += (
            "Bubblewrap keeps Git HEAD read-only for implementation workers. A worker may have "
            "committed to another ref while the snapshot still shows the base branch and a dirty status. "
            "If the task requires a commit, resolve the requested ref, including a branch named only in "
            "the task text, or identify the implementation commit if no branch is named. Inspect the "
            "commit range from the base and compare the committed files with the snapshot. Check "
            "content, deletions, modes and untracked task files. Base the verdict on that evidence "
            "and the original requirements. The checked-out branch and dirty status alone are "
            "insufficient to decide whether the work was committed. "
        )
    elif branch:
        worker_instructions += (
            f"The router has checked out {json.dumps('refs/heads/' + branch)}. "
            "Use this checkout for task commits. "
        )
    if precise_analysis:
        worker_instructions += (
            "This task requires precise repository evidence. Use tools in this attempt to inspect every "
            "repository path named by the task and acceptance criteria before answering. Never substitute "
            "prior-session context or memory for reading the current files. "
        )
    prompt = (f"Code task {task_id} attempt {attempt_index}. "
              + worker_instructions
              + "Never print, quote, store, or transmit secret values. "
              f"Route rank {candidate.get('api_rank')}; "
              f"CLI {cli}; model {model}; effort {effort or 'provider default'}. "
              f"Mode: {mode}. Task: {task}\nAcceptance criteria:\n" + "\n".join(f"- {x}" for x in criteria))
    if memory_context and memory_mode != "standalone":
        prompt += "\n\n" + memory_context
    prompt = _safe_text(prompt, 36000)
    native_args: list[str] = []
    executable: str | None = None
    isolated = None
    review_tmp = _review_tmp_dir(task_id) if role == "verify" else None
    tmp_env: tuple[str, str] | None = None

    def cleanup_scratch() -> None:
        if isolated is not None:
            isolated.cleanup()
        if review_tmp is not None:
            shutil.rmtree(review_tmp, ignore_errors=True)

    if cli == "codex":
        executable = _installed_cli("codex")
        if not executable:
            cleanup_scratch()
            return {"outcome": "unavailable", "reason": "installed Codex executable is unavailable"}
        if role == "verify":
            tmp_env = ("TMPDIR", str(review_tmp))
            # A review must record ai-memory's repository path, so the snapshot is aliased there
            # inside the router's bubblewrap. Codex's own sandbox is also bubblewrap, which this
            # host cannot nest, so the outer sandbox is the confinement for review attempts.
            native_args = ["--ask-for-approval", "never", "exec", "--json", "--model", model,
                           "--sandbox", "danger-full-access", "--cd", str(memory_repo), "-"]
            sandbox = _sandbox_launcher(cli, executable, repo, mode, visible_repo=memory_repo,
                                        state=REVIEW_SANDBOX_STATE[cli],
                                        review_tmp=review_tmp, tmp_env=tmp_env)
            if sandbox is None:
                cleanup_scratch()
                return {"outcome": "unavailable", "reason": "bubblewrap sandbox is unavailable"}
            isolated, executable = sandbox
        else:
            sandbox = "read-only" if mode == "analysis" else "workspace-write"
            native_args = ["--ask-for-approval", "on-request", "exec", "--json",
                           "--model", model, "--sandbox", sandbox, "--cd", str(repo), "-"]
    elif cli in SANDBOX_STATE:
        executable = shutil.which(cli)
        if not executable:
            cleanup_scratch()
            return {"outcome": "unavailable", "reason": f"installed {cli} executable is unavailable"}
        if cli == "claude":
            read_only = mode == "analysis"
            native_args = ["-p", "--model", model, "--output-format", "json",
                           "--permission-mode", "default" if read_only else "acceptEdits",
                           "--allowedTools", "Read,Grep,Glob" + ("" if read_only else ",Edit,Write,MultiEdit,Bash"),
                           "--disallowedTools", "WebFetch,WebSearch" + (",Bash,Edit,Write,MultiEdit,NotebookEdit" if read_only else ""),
                           "--strict-mcp-config", "--setting-sources", "project"]
            if effort:
                native_args[3:3] = ["--effort", effort]
            if role == "verify":
                tmp_env = ("CLAUDE_CODE_TMPDIR", str(review_tmp))
        elif cli == "kimi":
            native_args = ["-m", model, "-p", prompt]
            if role == "verify":
                tmp_env = ("TMPDIR", str(review_tmp))
        else:
            native_args = ["--model", model, "--dangerously-skip-permissions", "--disable-slash-commands",
                           f"--prompt={prompt}"]
            if role == "verify":
                tmp_env = ("TMPDIR", str(review_tmp))
        sandbox = _sandbox_launcher(
            cli, executable, repo, mode,
            visible_repo=memory_repo if role == "verify" else repo,
            review_tmp=review_tmp, tmp_env=tmp_env)
        if sandbox is None:
            cleanup_scratch()
            return {"outcome": "unavailable", "reason": "bubblewrap sandbox is unavailable"}
        isolated, executable = sandbox
    elif cli == "opencode":
        executable = _installed_cli("opencode")
        if not executable:
            cleanup_scratch()
            return {"outcome": "unavailable", "reason": "installed OpenCode executable is unavailable"}
        if not _opencode_environment_safe(repo):
            cleanup_scratch()
            return {"outcome": "unavailable", "reason": "OpenCode config or plugins in the environment cannot be isolated safely"}
        if effort is not None:
            cleanup_scratch()
            return {"outcome": "unavailable", "reason": "OpenRouter effort is not advertised; provider default is required"}
        isolated = tempfile.TemporaryDirectory(prefix="hermes-opencode-", dir=os.environ.get("TMPDIR", "/tmp"))
        config_dir = Path(isolated.name) / "opencode"
        config_dir.mkdir()
        permission = ({"*": "deny", "read": "allow", "glob": "allow", "grep": "allow", "list": "allow"}
                      if mode == "analysis" else
                      {"*": "ask", "read": "allow", "glob": "allow", "grep": "allow", "list": "allow",
                       "edit": "allow", "write": "allow", "bash": "ask", "task": "ask", "external_directory": "deny",
                       "webfetch": "deny", "websearch": "deny", "skill": "deny", "todowrite": "ask"})
        config = {"$schema": "https://opencode.ai/config.json",
                  "enabled_providers": ["openrouter"],
                  "model": f"openrouter/{model}", "small_model": f"openrouter/{model}",
                  "plugin": [],
                  "permission": permission,
                  "provider": {"openrouter": {"models": {model: {
                      "name": model,
                      **({"variants": {effort: {"reasoningEffort": effort}}} if effort else {}),
                      "limit": {"context": candidate["context"], "output": min(8192, candidate["context"] // 4)}}}}}}
        (Path(isolated.name) / "opencode.json").write_text(json.dumps(config), encoding="utf-8")
        native_args = ["--pure", "run", "--dir", str(memory_repo if role == "verify" else repo),
                       "--model", f"openrouter/{model}"]
        if effort:
            native_args.extend(["--variant", effort])
        native_args.extend(["--format", "json", "--prompt", prompt])
        if role == "verify":
            tmp_env = ("TMPDIR", str(review_tmp))
            # Same alias as the other reviewers; the isolated OpenCode home stays writable.
            sandbox = _sandbox_launcher(cli, executable, repo, mode, visible_repo=memory_repo,
                                        state=(isolated.name,), scratch=isolated,
                                        review_tmp=review_tmp, tmp_env=tmp_env)
            if sandbox is None:
                cleanup_scratch()
                return {"outcome": "unavailable", "reason": "bubblewrap sandbox is unavailable"}
            executable = sandbox[1]
        elif mode == "analysis":
            bwrap = shutil.which("bwrap")
            if not bwrap:
                cleanup_scratch()
                return {"outcome": "unavailable", "reason": "bubblewrap read-only isolation is unavailable"}
            task_home = str(Path(isolated.name))
            for subdir in ("home", "config", "data", "cache", "state", "opencode"):
                (Path(isolated.name) / subdir).mkdir(exist_ok=True)
            # Runtime behavior was checked on this host: the launcher runs and
            # a write against the root read-only mount is denied.
            command = [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                       "--tmpfs", "/tmp", "--bind", task_home, "/taskhome",
                       *_secret_masks(cli, repo, Path(isolated.name)),
                       "--chdir", str(repo), "--setenv", "HOME", "/taskhome",
                       "--setenv", "XDG_CONFIG_HOME", "/taskhome/config",
                       "--setenv", "XDG_DATA_HOME", "/taskhome/data",
                       "--setenv", "XDG_CACHE_HOME", "/taskhome/cache",
                       "--setenv", "XDG_STATE_HOME", "/taskhome/state",
                       "--setenv", "OPENCODE_CONFIG_DIR", "/taskhome/opencode",
                       "--setenv", "OPENCODE_CONFIG", "/taskhome/opencode.json",
                       "--setenv", "PATH", os.environ.get("PATH", "/usr/bin:/bin"), executable,
                       *native_args]
    else:
        cleanup_scratch()
        return {"outcome": "unavailable", "reason": "worker invocation is not validated for this route"}
    task_lock_fd = _LOCK_FDS.get(task_id)
    pass_fds = (task_lock_fd,) if task_lock_fd is not None and os.name == "posix" else ()
    if cli == "opencode" and mode == "analysis" and task_lock_fd is not None:
        cleanup_scratch()
        return {"outcome": "unavailable", "reason": "read-only OpenCode sandbox cannot yet preserve repository process ownership"}
    worker_env = _environment(cli, openrouter_key=openrouter_key,
                              home=isolated.name if cli == "opencode" else None,
                              review_tmp=review_tmp)
    # The ai-memory host process uses the operator's existing local auth.
    # Pass only bounded worker environment values to its managed child; its
    # root bearer is explicitly overridden to empty by the bridge.
    run_env = {k: v for k, v in os.environ.items()
               if k in {"PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR",
                        "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
                        "AI_MEMORY_AUTH_TOKEN", "AI_MEMORY_SERVER_URL", "AI_MEMORY_BASE_PATH",
                        "AI_MEMORY_DATA_DIR", "AI_MEMORY_CONFIG"}}
    run_env.setdefault("HOME", str(Path.home()))
    if tmp_env is not None:
        run_env.pop("TMPDIR", None)
        run_env[tmp_env[0]] = tmp_env[1]
    if memory_mode != "standalone" and not run_env.get("AI_MEMORY_AUTH_TOKEN"):
        cleanup_scratch()
        return {"outcome": "memory_blocked", "reason": "ai-memory authentication is unavailable"}
    if cli == "opencode" and openrouter_key:
        run_env["OPENROUTER_API_KEY"] = openrouter_key
    if ai_memory_bridge is None and memory_mode != "standalone":
        cleanup_scratch()
        return {"outcome": "memory_blocked", "reason": "ai-memory bridge module is unavailable"}
    if memory_mode == "standalone":
        harness = {"codex": "codex", "opencode": "opencode", "kimi": "kimi",
                   "claude": "claude", "agy": "antigravity"}[cli]
        command = [executable, harness, *native_args]
    else:
        try:
            command = ai_memory_bridge.managed_command(
                task_id, attempt_index, cli, executable, native_args, worker_env,
                new_workstream=new_workstream,
                fresh=fresh_session or role == "verify" or (cli == "codex" and precise_analysis))
            ai_memory_bridge.verify_runtime(memory_repo)
        except ai_memory_bridge.AiMemoryError as exc:
            cleanup_scratch()
            return {"outcome": "memory_blocked", "reason": _safe_text(str(exc), 300)}
    def resource_wait(reason):
        record = _read(task_id) if hermes_adapter.has_context() else None
        if record:
            _transition(record, "resource_wait", "resource_wait", reason, attempt=attempt_index)

    try:
        command = worker_resources.scope_command(command, task_id, attempt_index)
        lease = worker_resources.acquire(lambda: task_id in _CANCEL, resource_wait,
                                         max_workers=_max_workers())
    except worker_resources.ResourceBlocked as exc:
        cleanup_scratch()
        return {"outcome": "cancelled" if exc.cancelled else "resource_blocked", "reason": str(exc)}
    pass_fds = (*pass_fds, *getattr(lease, "fds", (lease.fd,)))
    try:
        record = _read(task_id) if hermes_adapter.has_context() else None
        if record:
            _transition(record, "worker_running", "resource_admitted",
                        "worker admitted: isolated 1536 MiB RAM / 256 MiB swap budget", attempt=attempt_index)
        proc = subprocess.Popen(command, stdin=subprocess.PIPE if cli in ("codex", "claude") else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=memory_repo,
                                env=run_env,
                                start_new_session=True, pass_fds=pass_fds)
    except OSError as exc:
        lease.close()
        cleanup_scratch()
        return {"outcome": "resource_blocked", "reason": f"protected worker could not start ({type(exc).__name__})"}
    except BaseException:
        lease.close()
        cleanup_scratch()
        raise
    with _LOCK:
        _PROCS[task_id] = proc
        terminal_override = None
    try:
        stdout, stderr = proc.communicate(input=prompt if cli in ("codex", "claude") else None, timeout=MAX_TASK_SECONDS)
    except subprocess.TimeoutExpired:
        _terminate_process_group(proc)
        terminal_override = "timeout"
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except (subprocess.TimeoutExpired, OSError, ValueError):
            stdout, stderr = "", ""
    finally:
        lease.close()
        with _LOCK:
            _PROCS.pop(task_id, None)
        cleanup_scratch()
    codex_tool_call = (cli != "codex" or not precise_analysis
                       or _codex_output_has_tool_call(stdout))
    if cli == "claude":
        stdout = _claude_result_text(stdout)
    elif cli == "codex" and not proc.returncode:
        stdout = _codex_result_text(stdout)
    completed = subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)
    hidden = (openrouter_key,) if cli == "opencode" and openrouter_key else ()
    # Redact before taking the tail, so long Codex answers retain their verdict
    # without exposing a secret whose prefix would have been sliced away.
    keep_tail = cli == "codex" and not completed.returncode
    output = _safe_text(completed.stdout, max(len(completed.stdout), 6000) if keep_tail else 6000, hidden)
    if keep_tail:
        output = output[-4000:]
    err = _safe_text(completed.stderr, 1200, hidden)
    memory_ref = None
    if memory_mode != "standalone":
        try:
            stream_name = ai_memory_bridge.workstream_name(task_id)
            stream_id = ai_memory_bridge.find_workstream(memory_repo, stream_name)
            hook_evidence: dict[str, Any] = {}
            sequence = ai_memory_bridge.verify_attempt(
                memory_repo, stream_id, task_id, attempt_index,
                cli=cli, run_stderr=completed.stderr or "",
                evidence=hook_evidence)
        except ai_memory_bridge.AiMemoryError as exc:
            reason = _safe_text(str(exc), 300)
            if terminal_override == "timeout":
                # Stopping the worker also stops ai-memory's run wrapper before it can finalize the
                # session, so the timeout is the cause and must stay visible in the reason.
                reason = "worker exceeded the 30 minute task limit and was stopped before ai-memory " \
                         f"confirmed the attempt ({reason})"
            return {"outcome": "memory_blocked", "returncode": completed.returncode,
                    "reason": reason, "stdout": output, "stderr": err}
        memory_ref = {"workstream_id": stream_id, "workstream_name": stream_name,
                      "latest_sequence": sequence}
        hook_sid = hook_evidence.get("agy_hook_session_id")
        if isinstance(hook_sid, str) and hook_sid:
            memory_ref["hook_session"] = {
                "session_id": hook_sid,
                "workstream_id": stream_id,
                "attempt_marker": f"Code task {task_id} attempt {attempt_index}",
            }
    if terminal_override == "timeout":
        return {"outcome": "timeout", "returncode": completed.returncode,
                "reason": "worker exceeded the 30 minute task limit", "ai_memory": memory_ref}
    if completed.returncode:
        category = _failure_category(output, err)
        if category == "quota_limited":
            _record_quota_cooldown(candidate, completed.stderr or completed.stdout)
        return {"outcome": category, "returncode": completed.returncode,
                "reason": err or output or "CLI returned a failure", "ai_memory": memory_ref}
    if not codex_tool_call:
        return {"outcome": "failed_verification", "returncode": 0,
                "reason": "precise analysis answer had no repository tool call; stale-context drift rejected",
                "summary": output[-4000:], "stderr": err, "ai_memory": memory_ref}
    return {"outcome": "needs_verification", "returncode": 0,
            "summary": output[-4000:], "stderr": err, "ai_memory": memory_ref}


def _claude_result_text(stdout: str) -> str:
    """The answer text from ``claude -p --output-format json`` (usage metadata would crowd the
    bounded summary); raw output when it is not the expected JSON result."""
    start = (stdout or "").find("{")
    try:
        result = json.loads(stdout[start:]) if start >= 0 else None
    except ValueError:
        return stdout
    text = result.get("result") if isinstance(result, dict) else None
    return text if isinstance(text, str) else stdout


def _codex_output_has_tool_call(stdout: str) -> bool:
    return any(event.get("type") == "item.completed"
               and isinstance(event.get("item"), dict)
               and event["item"].get("type") in {"command_execution", "mcp_tool_call"}
               for event in _codex_events(stdout))


def _codex_events(stdout: str) -> Iterator[dict[str, Any]]:
    """Yield native JSONL events, tolerating wrapper noise and malformed lines."""
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and isinstance(event.get("type"), str):
            yield event


def _codex_result_text(stdout: str) -> str:
    """Return the last assistant answer, excluding commands and earlier commentary.

    Plain output stays compatible; a native stream without an answer is empty.
    In particular, tool output must never supply a review verdict.
    """
    answer = None
    native_stream = False
    for event in _codex_events(stdout):
        native_stream = True
        if event.get("type") != "item.completed":
            continue
        item = event.get("item")
        if (isinstance(item, dict) and item.get("type") == "agent_message"
                and isinstance(item.get("text"), str)):
            answer = item["text"]
    if answer is not None:
        return answer
    return "" if native_stream else stdout


def _secret_masks(cli: str, repo: Path, scratch: Path, home: Path | None = None) -> list[str]:
    """bwrap args that blank secrets outside ``repo`` (the worker may need the repository's own .env).

    Each is replaced by an empty regular file in ``scratch``: a /dev/null bind is mounted nodev and
    reads fail with EACCES, which a CLI hook can treat as a blocking error."""
    home = home or Path.home()
    empty = scratch / "empty"
    empty.write_bytes(b"")
    repo = repo.resolve()
    tmp_root = Path(os.environ.get("TMPDIR", "/tmp")).resolve()
    # Ephemeral temp trees (pytest fixtures, scratch) vanish between runs, and a mask whose
    # source disappears kills bwrap. Only scans of the real home need the guard.
    home_r = home.resolve()
    skip_tmp = home_r == Path.home().resolve()
    tmp_roots = (tmp_root, Path("/tmp"), Path("/var/tmp"))

    def ephemeral(resolved: Path) -> bool:
        # pytest basetemps and Hermes scratch can come from another process's TMPDIR.
        if skip_tmp and any(resolved.is_relative_to(root) for root in tmp_roots):
            return True
        parts = resolved.relative_to(home_r).parts if resolved.is_relative_to(home_r) else resolved.parts
        return any(part.startswith("pytest-of-") for part in parts) or (".hermes" in parts and "scratch" in parts)

    def target(path: Path, *, allow_repository_file: bool = True) -> Path | None:
        # bwrap cannot bind over a symlink: mask the resolved regular-file target instead.
        try:
            resolved = path.resolve(strict=True)
        except OSError:
            return None
        if (not resolved.is_file() or (allow_repository_file and resolved.is_relative_to(repo))
                or ephemeral(resolved)):
            return None
        return resolved

    files = set()
    for directory, dirs, names in os.walk(home, followlinks=False):
        parent = Path(directory)
        dirs[:] = [name for name in dirs if name not in _SECRET_SCAN_SKIP
                   and (parent / name).resolve() != repo
                   and not ephemeral((parent / name).resolve())]
        for name in names:
            if not any(fnmatch.fnmatchcase(name, pattern.removeprefix("**/")) for pattern in SECRET_GLOBS):
                continue
            if (resolved := target(parent / name)) is not None:
                files.add(resolved)
    if cli != "agy":
        files.update(resolved for rel in AI_MEMORY_SECRETS
                     if (resolved := target(home / rel, allow_repository_file=False)) is not None)
    args = []
    for path in sorted(files):
        args += ["--ro-bind", str(empty), str(path)]
    spool = home / AI_MEMORY_SPOOL
    if cli != "agy" and spool.is_dir():
        args += ["--tmpfs", str(spool)]
    return args


def _git_metadata(repo: Path) -> tuple[Path, Path, Path] | None:
    """``(git_dir, common_dir, hooks_dir)`` of ``repo`` as Git resolves them, or ``None``.

    Git resolves the location, never a walk up to the nearest ``.git``: the home dotfiles
    repository encloses every project here and must never become writable. Because a
    ``.git`` *file* can point anywhere (a worker could plant one), the metadata is accepted
    only as the work-tree root's own ``.git`` directory, or as a linked worktree whose main
    repository links back to this work tree. A path that is not a repository (a review
    snapshot of a module) yields ``None``.
    """
    try:
        result = _git_readonly(repo, "rev-parse", "--path-format=absolute", "--show-toplevel",
                               "--git-dir", "--git-common-dir", "--git-path", "hooks", timeout=5)
    except Exception:
        return None
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if result.returncode or len(lines) != 4:
        return None
    top, git_dir, common, hooks = (Path(line).resolve() for line in lines)
    if top != repo.resolve():
        # A task below its work-tree root is fine only when the enclosing repository
        # actually tracks it. A scratch copy (a review snapshot of a module) carries no
        # tracked files, yet `git rev-parse` still walks up to the home dotfiles
        # repository on hosts where one encloses every project - refuse that.
        tracked = _git_readonly(repo, "ls-files", "--", ".", timeout=5)
        if tracked.returncode or not tracked.stdout.strip():
            return None
    if git_dir == common:
        if git_dir != top / ".git" or not git_dir.is_dir():
            return None
    else:
        try:
            back_link = Path((git_dir / "gitdir").read_text(encoding="utf-8").strip()).resolve()
        except (OSError, ValueError):
            return None
        if git_dir.parent != common / "worktrees" or back_link != top / ".git" or not common.is_dir():
            return None
    return git_dir, common, hooks


def _current_git_ref(repo: Path) -> str:
    result = _git_readonly(repo, "symbolic-ref", "--quiet", "HEAD", timeout=5)
    return result.stdout.rstrip("\n") if result.returncode == 0 else ""


def _prepare_task_branch(repo: Path, branch: str) -> None:
    """Select a branch without giving the worker write access to HEAD."""
    metadata = _git_metadata(repo)
    if metadata is None:
        raise RuntimeError("could not validate the checkout's Git metadata")
    if _git_readonly(repo, "rev-parse", "--verify", "HEAD^{commit}", timeout=5).returncode:
        raise RuntimeError("task branch requires an existing HEAD commit")
    if _current_git_ref(repo) == f"refs/heads/{branch}":
        return
    _, common, _ = metadata
    # The start point is the current HEAD, so Git only needs to write metadata.
    result = _sandbox_git(
        repo, "-c", "core.hooksPath=/dev/null", "switch", "--no-guess", "--no-track",
        "--no-recurse-submodules", "-c", branch, timeout=15, writable_git_dir=common)
    if result.returncode:
        raise RuntimeError(_safe_text(result.stderr or "Git could not create the task branch", 300))
    if _current_git_ref(repo) != f"refs/heads/{branch}":
        raise RuntimeError("Git did not select the requested task branch")


def _git_metadata_binds(repo: Path, visible_repo: Path, mode: str) -> list[str]:
    """bubblewrap arguments that let a worker commit without escaping through Git.

    A task path below its work-tree root (a module of a monorepo) keeps its metadata above
    the bound directory, and a linked worktree keeps it in the main repository; without a
    matching bind every worker ``git commit`` dies with "index.lock: Read-only file system".
    Writable metadata would also let a worker plant hooks or config (``core.fsmonitor``,
    ``core.hooksPath``) that run outside the sandbox on the user's next Git command, and
    switch or detach the checkout other sessions share. Hooks, config and ``HEAD`` therefore
    stay read-only: commits on the current branch work, everything else that executes or
    moves the checkout does not. Applies to repository-root tasks too, whose ``.git`` the
    repository bind already made writable.
    """
    metadata = _git_metadata(repo)
    if metadata is None:
        return []
    git_dir, common, hooks = metadata
    resolved_repo = repo.resolve()
    writable = mode != "analysis"

    def target(path: Path) -> str:
        # Review snapshots are mounted at the real repository path; protect the visible copy.
        return str(visible_repo / path.relative_to(resolved_repo)) if path.is_relative_to(resolved_repo) else str(path)

    args: list[str] = []
    if not common.is_relative_to(resolved_repo):
        args += ["--bind" if writable else "--ro-bind", str(common), str(common)]
    if not writable:
        return args
    for directory in {common / "hooks", hooks}:
        if not directory.exists() and (directory.is_relative_to(resolved_repo) or directory.is_relative_to(common)):
            try:
                # An absent hooks directory inside writable space could be created and filled.
                directory.mkdir(parents=True, exist_ok=True)
            except OSError:
                return []
    for path in sorted({common / "hooks", hooks, common / "config", git_dir / "config.worktree", git_dir / "HEAD"}):
        if path.exists():
            args += ["--ro-bind", str(path), target(path)]
    return args


def _sandbox_launcher(cli: str, executable: str, repo: Path, mode: str,
                      visible_repo: Path | None = None, *, state: tuple[str, ...] | None = None,
                      scratch: tempfile.TemporaryDirectory | None = None,
                      home: Path | None = None,
                      review_tmp: Path | str | None = None,
                      tmp_env: tuple[str, str] | None = None):
    """``(tempdir, launcher)``: a script that runs ``executable`` under bubblewrap with the host
    read-only, /tmp and the CLI's own login/session stores writable, and the repository writable
    only in change mode. ``visible_repo`` optionally exposes it at ai-memory's repository path.
    ``state`` overrides the writable stores (home-relative or absolute) and ``scratch`` reuses an
    existing private directory for the launcher. ai-memory launches the result as the harness
    executable."""
    import shlex
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return None
    home = home or Path.home()
    visible_repo = visible_repo or repo
    repo_bind = "--ro-bind" if mode == "analysis" else "--bind"
    args = [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--bind", "/tmp", "/tmp",
            repo_bind, str(repo), str(visible_repo)]
    args += _git_metadata_binds(repo, visible_repo, mode)
    for rel in SANDBOX_STATE[cli] if state is None else state:
        path = home / rel
        if path.exists():
            args += ["--bind", str(path), str(path)]
    if review_tmp is not None:
        args += ["--bind", str(review_tmp), str(review_tmp)]
    isolated = scratch or tempfile.TemporaryDirectory(prefix=f"hermes-{cli}-",
                                                       dir=os.environ.get("TMPDIR", "/tmp"))
    args += _secret_masks(cli, repo, Path(isolated.name), home)
    # Hermes points TMPDIR at its own (read-only here) scratch dir; workers need a writable one,
    # or every shell command they run fails before it starts.
    if tmp_env is not None:
        setenv_key, setenv_val = tmp_env
    elif review_tmp is not None:
        built_env = _environment(cli, review_tmp=review_tmp, home=str(home), openrouter_key="x")
        setenv_key = "CLAUDE_CODE_TMPDIR" if "CLAUDE_CODE_TMPDIR" in built_env else "TMPDIR"
        setenv_val = str(review_tmp)
    else:
        setenv_key, setenv_val = "TMPDIR", "/tmp"
    args += ["--setenv", setenv_key, setenv_val, "--die-with-parent", "--chdir", str(visible_repo), executable]
    # A reused scratch dir may already hold the CLI's own config under its name (OpenCode).
    launcher = Path(isolated.name) / ("bin" if scratch else "") / cli
    launcher.parent.mkdir(exist_ok=True)
    launcher.write_text("#!/bin/sh\nexec " + " ".join(shlex.quote(a) for a in args) + ' "$@"\n', encoding="utf-8")
    launcher.chmod(0o700)
    return isolated, str(launcher)


def _opencode_environment_safe(repo: Path) -> bool:
    """Reject config overlays that can add providers, tools, plugins or models."""
    for parent in (repo, *repo.parents):
        if any((parent / name).exists() for name in ("opencode.json", "opencode.jsonc", ".opencode")):
            return False
    managed = Path("/etc/opencode")
    return not managed.exists()


def _terminate_process_group(proc: subprocess.Popen, grace_seconds: float = 5) -> None:
    """Interrupt the managed wrapper first so it can import and finish its run."""
    try:
        os.killpg(proc.pid, signal.SIGINT)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            proc.send_signal(signal.SIGINT)
        except OSError:
            pass
    try:
        proc.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        pass
    # Give ai-memory time to import the interrupted transcript and release its
    # lease. Escalate only after that grace period, then reap every descendant
    # that could still own the repository lock descriptor or output pipe.
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        pass
    try:
        proc.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        pass


def _failure_category(stdout: str, stderr: str) -> str:
    """Classify only evidence that permits automatic model failover."""
    low = (stdout + " " + stderr).lower()
    # Credential, billing and permission errors take precedence over retry hints.
    if any(s in low for s in ("unauthorized", "authentication", "billing limit", "permission denied", "forbidden")):
        return "account_stop"
    if any(s in low for s in ("model not found", "unknown model", "unsupported model", "model does not support", "unsupported capability")):
        return "model_unavailable"
    if re.search(r"model.{0,40}(rate.?limit|too many requests)|rate.?limit.{0,40}model", low):
        return "model_rate_limited"
    if any(s in low for s in ("quota exceeded", "insufficient quota", "quota limit", "account rate limit", "too many requests")) or re.search(r"\b429\b", low):
        return "quota_limited"
    return "failed"


_AIM_WRAPPER_LOG_LINE = re.compile(
    r"(?i)^(?:\[?ai-memory\]?:?\s*)?(?:saved\s+\d+\s+new\s+event\(s\)|finalized\s+the\s+\S+\s+session\b).*$"
)
_LEDGER_ACCOUNT_STOP_MARKERS = (
    "payment is past due",
    "payment past due",
    "can't use your",
    "cannot use your",
    "subscription",
    "unauthorized",
    "invalid api key",
    "expired api key",
    "billing",
    "account is disabled",
    "account disabled",
    "account is suspended",
    "account suspended",
    "authentication failed",
)
_ORIG_LEDGER_ROWS = getattr(ai_memory_bridge, "_ledger_rows", None) if ai_memory_bridge else None
_ORIG_BRIDGE_COMMAND = getattr(ai_memory_bridge, "_command", None) if ai_memory_bridge else None
_ORIG_READ_CONTEXT = getattr(ai_memory_bridge, "read_context", None) if ai_memory_bridge else None
_ORIG_READ_CONTEXT_WAIT = getattr(ai_memory_bridge, "read_context_with_wait", None) if ai_memory_bridge else None


def _has_empty_worker_stdio(outcome: dict[str, Any]) -> bool:
    if str(outcome.get("stdout") or "").strip():
        return False
    stderr_lines = [
        line.strip() for line in str(outcome.get("stderr") or "").splitlines()
        if line.strip() and not _AIM_WRAPPER_LOG_LINE.match(line.strip())
    ]
    return not stderr_lines


def _read_final_assistant_event(repo: Path, workstream_id: str) -> str | None:
    """Read the final assistant event from a workstream using bounded ledger queries."""
    if ai_memory_bridge is None:
        raise RuntimeError("ai-memory bridge module is unavailable")
    use_rows = (
        getattr(ai_memory_bridge, "_ledger_rows", None) is not _ORIG_LEDGER_ROWS
        or getattr(ai_memory_bridge, "_command", None) is not _ORIG_BRIDGE_COMMAND
        or (
            getattr(ai_memory_bridge, "read_context", None) is _ORIG_READ_CONTEXT
            and getattr(ai_memory_bridge, "read_context_with_wait", None) is _ORIG_READ_CONTEXT_WAIT
        )
    )
    if use_rows:
        rows = ai_memory_bridge._ledger_rows(repo, workstream_id, None, limit=20)
        if not isinstance(rows, list):
            raise RuntimeError("ai-memory returned an invalid workstream ledger")
        assistant_events: list[tuple[int, int, str]] = []
        for index, row in enumerate(rows):
            if not isinstance(row, dict) or row.get("kind") == "tool_call":
                continue
            if row.get("role") != "assistant" and row.get("kind") != "assistant":
                continue
            content = row.get("content")
            if isinstance(content, str) and content.strip():
                seq = row["sequence"] if isinstance(row.get("sequence"), int) else index
                assistant_events.append((seq, index, content.strip()))
        if not assistant_events:
            return None
        assistant_events.sort(key=lambda item: (item[0], item[1]))
        return assistant_events[-1][2]
    reader = (
        ai_memory_bridge.read_context_with_wait
        if getattr(ai_memory_bridge, "read_context_with_wait", None) is not _ORIG_READ_CONTEXT_WAIT
        else ai_memory_bridge.read_context
    )
    result = reader(repo, workstream_id)
    packet = result[0] if isinstance(result, tuple) else str(result or "")
    matches = list(re.finditer(r"\[event\s+\d+\s+([^\]]+)\]\n(.*?)(?=\n\n\[(?:event|session)\s+|\Z)", packet, re.DOTALL))
    if matches:
        for match in reversed(matches):
            label, content = match.group(1).lower(), match.group(2).strip()
            if "assistant" in label and "tool_call" not in label and content:
                return content
        return None
    text = packet.strip()
    if text and not text.startswith("Historical task events from ai-memory follow."):
        return text
    return None


def _classify_ledger_account_stop(repo: Path, memory_ref: Any, task_id: str | None = None,
                                  data: dict[str, Any] | None = None) -> str | None:
    """Return a trimmed provider message when the final assistant ledger event matches account-stop markers."""
    if not isinstance(memory_ref, dict):
        return None
    workstream_id = memory_ref.get("workstream_id")
    if not isinstance(workstream_id, str) or not workstream_id.strip():
        return None
    try:
        final_event = _read_final_assistant_event(repo, workstream_id.strip())
    except Exception as exc:
        _record_route_warning(task_id, "ledger", exc, data)
        return None
    if not final_event:
        return None
    low = final_event.lower()
    if not any(marker in low for marker in _LEDGER_ACCOUNT_STOP_MARKERS):
        return None
    cleaned = re.sub(r"\s+", " ", final_event).strip()
    return _safe_text(cleaned, 240)


def _work_tree_root(repo: Path) -> Path:
    """The Git work-tree root. Git reports status and diff paths relative to it, not to a task
    repository that is a subdirectory (a module of a monorepo)."""
    toplevel = _git_readonly(repo, "rev-parse", "--show-toplevel", timeout=5).stdout.strip()
    return Path(toplevel).resolve() if toplevel else repo.resolve()


def _path_digests(repo: Path, paths: list[str]) -> dict[str, str]:
    """Content digest per dirty path ("" when unreadable or gone), so pre-existing changes can be told apart.

    ``paths`` are Git's work-tree-root-relative paths."""
    root = _work_tree_root(repo)
    digests = {}
    for rel in paths[:2000]:
        try:
            digests[rel] = hashlib.sha256((root / rel).read_bytes()).hexdigest()
        except OSError:
            digests[rel] = ""
    return digests


def _independent_checks(repo: Path, before: str, mode: str,
                        baseline: dict[str, str] | None = None) -> dict[str, Any]:
    changed = _git_changed_paths(repo)
    if before:
        # Workers may commit their work. Status alone then reports a clean tree,
        # so compare the final tree with the task's original HEAD as well.
        committed = _git_readonly(repo, "--no-pager", "diff", "--name-only", "-z",
                                  "--no-renames", "--no-ext-diff", "--no-textconv",
                                  before, "--", timeout=30)
        if committed.returncode != 0:
            raise RuntimeError("could not compare repository with task baseline")
        changed = sorted(set(changed) | {p for p in committed.stdout.split("\0") if p})
    if baseline:
        # Judge only what this worker touched: files that were already dirty before the task and are
        # byte-identical now belong to the user (or an earlier task), not to this attempt.
        current = _path_digests(repo, [f for f in changed if f in baseline])
        changed = [f for f in changed if f not in baseline or current.get(f) != baseline[f]]
    check = _git_readonly(repo, "--no-pager", "diff", "--check", "--no-ext-diff", "--no-textconv",
                          *([before, "--"] if before else []), timeout=30)
    try:
        after = _git_readonly(repo, "rev-parse", "HEAD", timeout=5).stdout.strip()
    except Exception:
        after = ""
    check_files = changed
    # Always run baseline independent checks. Explicit criteria add only fixed,
    # structured checks; no coordinator-provided shell command is accepted.
    checks = {"git_diff_clean": {"ok": check.returncode == 0,
                                 "summary": _safe_text(check.stderr or "git diff --check passed", 300)}}
    resolved_repo = repo.resolve()
    root = _work_tree_root(repo)  # changed paths are relative to the work-tree root
    py = [f for f in check_files if f.endswith(".py")
          and (root / f).resolve().is_relative_to(resolved_repo)
          and (root / f).is_file()]
    if py:
        try:
            for rel in py:
                ast.parse((root / rel).read_text(encoding="utf-8"), filename=rel)
            checks["python_compile"] = {"ok": True, "summary": "Python syntax passed"}
        except (SyntaxError, UnicodeError, OSError):
            checks["python_compile"] = {"ok": False, "summary": "Python syntax failed"}
    return {"checks": checks, "changed_files": [_safe_text(f, 300) for f in check_files[:100]],
            "head_unchanged": bool(before and after and before == after)}


def _busy_message(repo: Path) -> str:
    """Name the task holding the repository so the caller waits instead of resubmitting."""
    key = _repo_key(repo)
    for path in sorted(_task_dir().glob("*.json"), key=lambda q: q.stat().st_mtime, reverse=True)[:200]:
        data = _read(path.stem) if re.fullmatch(r"[0-9a-f]{32}", path.stem) else None
        if data and data.get("repo_lock_key") == key and data.get("state") in _ACTIVE_STATES:
            return (f"task {path.stem} is still {data['state']} on this repository; use action=wait "
                    "(or cancel it) instead of submitting again")
    return "a worker already owns this repository; wait for it to finish or cancel it"


def _recover_orphaned_tasks(repo: Path) -> None:
    """Checkpoint abandoned task state only after the repository lock is owned."""
    for path in sorted(_task_dir().glob("*.json"))[:2000]:
        task_id = path.stem
        if not re.fullmatch(r"[0-9a-f]{32}", task_id):
            continue
        data = _read(task_id)
        if not data or data.get("state") not in {"queued", "running", "cancelling"}:
            continue
        try:
            recorded_key = data.get("repo_lock_key")
            if not isinstance(recorded_key, str):
                recorded_key = _repo_key(Path(data["repository"]).resolve(strict=True))
            if recorded_key != _repo_key(repo):
                continue
        except Exception:
            continue
        baseline_head = data.get("base_head") if isinstance(data.get("base_head"), str) else ""
        try:
            snapshot = _independent_checks(repo, baseline_head, "change")
            data["checkpoint"] = {
                "captured_at": _stamp(),
                "reason": "orchestrator exited before task completion",
                "changed_files": snapshot.get("changed_files", [])[:100],
                "head_unchanged": snapshot.get("head_unchanged", False),
            }
        except Exception as exc:
            data["checkpoint"] = {"captured_at": _stamp(),
                                  "reason": f"orchestrator exited; checkpoint unavailable ({type(exc).__name__})",
                                  "changed_files": []}
        _transition(data, "interrupted", "task_interrupted",
                    "previous worker is no longer active; partial repository state was preserved and not relaunched",
                    state="interrupted", finished_at=_stamp())


def _acceptance(repo: Path, criteria: list[dict[str, str]], changed: list[str], checks: dict[str, Any]) -> dict[str, Any]:
    # `changed` holds paths relative to the git work-tree root, while criteria hold paths
    # relative to the task repository (often a subdirectory of it). Compare in root space.
    root = _work_tree_root(repo)
    outcomes = []
    for item in criteria:
        kind = item["type"]
        rel = item.get("path", "")
        path = (repo / rel).resolve() if rel else repo
        if rel and not path.is_relative_to(repo.resolve()):
            outcomes.append({"criterion": kind, "ok": False, "reason": "path escapes repository"})
            continue
        root_rel = str(path.resolve().relative_to(root))
        if kind == "file_exists":
            ok, reason = path.is_file(), "file exists" if path.is_file() else "file is missing"
        elif kind == "file_changed":
            ok, reason = root_rel in changed, "file changed" if root_rel in changed else "file did not change"
        elif kind == "python_compiles":
            if not rel.endswith(".py") or not path.is_file():
                ok, reason = False, "criterion needs an existing Python file"
            else:
                try:
                    ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                    ok, reason = True, "Python syntax passed"
                except (SyntaxError, UnicodeError, OSError):
                    ok, reason = False, "Python syntax failed"
        elif kind == "git_diff_clean":
            # ``checks`` is the independent verification record; results live under its "checks" key.
            diff = checks.get("checks", {}).get("git_diff_clean", {})
            ok, reason = diff.get("ok", False), diff.get("summary", "git diff check failed")
        else:
            ok, reason = False, "unsupported criterion"
        outcomes.append({"criterion": kind, "path": rel or None, "ok": bool(ok), "reason": reason})
    return {"criteria": outcomes, "passed": bool(outcomes) and all(x["ok"] for x in outcomes)}


def _route_identity(candidate: dict[str, Any]) -> tuple[Any, Any, Any]:
    return candidate.get("cli"), candidate.get("model"), candidate.get("effort")


def _quota_scope(candidate: dict[str, Any]) -> tuple[Any, Any, Any, str | None]:
    family = None
    if candidate.get("cli") == "agy":
        family = route_benchmark.route_key(candidate)
    return (candidate.get("cli"), candidate.get("provider"), candidate.get("account"), family)


COOLDOWN_FILENAME = "model-cooldowns.json"
DEFAULT_COOLDOWN_SECONDS = 30 * 60
MAX_COOLDOWN_SECONDS = 24 * 60 * 60
MAX_COOLDOWN_RECORDS = 128
MAX_COOLDOWN_BYTES = 64 * 1024


def _cooldown_key(candidate: dict[str, Any]) -> str:
    scope = [_safe_text(value, 160) if value is not None else None for value in _quota_scope(candidate)]
    return json.dumps(scope, ensure_ascii=False, separators=(",", ":"))


def _parse_reset_seconds(text: Any) -> int | None:
    match = re.search(r"(?i)\bresets?\s+in\s+((?:\d+\s*[hms]\s*)+)", str(text or ""))
    if not match:
        return None
    parts = re.findall(r"(\d+)\s*([hms])", match.group(1), flags=re.IGNORECASE)
    if not parts or "".join(number + unit for number, unit in parts) != re.sub(r"\s+", "", match.group(1)):
        return None
    seconds = sum(int(number) * {"h": 3600, "m": 60, "s": 1}[unit.lower()]
                  for number, unit in parts)
    return seconds if seconds > 0 else None


def _cooldown_path() -> Path:
    return _task_dir() / COOLDOWN_FILENAME


def _write_cooldowns(records: dict[str, dict[str, float]]) -> None:
    ordered = sorted(records.items(), key=lambda item: item[1]["until"], reverse=True)[:MAX_COOLDOWN_RECORDS]
    while ordered:
        payload = json.dumps(dict(ordered), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(payload) <= MAX_COOLDOWN_BYTES:
            break
        ordered.pop()
    else:
        payload = b"{}"
    path = _cooldown_path()
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _active_cooldowns(now: float | None = None) -> dict[str, dict[str, float]]:
    now = time.time() if now is None else now
    path = _cooldown_path()
    try:
        if path.stat().st_size > MAX_COOLDOWN_BYTES:
            return {}
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    active = {}
    for key, record in raw.items():
        until = record.get("until") if isinstance(record, dict) else None
        if (isinstance(key, str) and isinstance(until, (int, float)) and not isinstance(until, bool)
                and math.isfinite(until) and until > now):
            active[key] = {"until": float(until)}
    if len(active) != len(raw):
        _write_cooldowns(active)
    return active


def _route_cooling_down(candidate: dict[str, Any], now: float | None = None) -> bool:
    try:
        return _cooldown_key(candidate) in _active_cooldowns(now)
    except (ImportError, OSError):
        return False


def _nearest_provider_reset(candidate: dict[str, Any], now: float) -> float | None:
    provider = candidate.get("provider")
    if not provider:
        return None
    try:
        quota_data = _quota(refresh=False)
        if not quota_data.get("fresh"):
            return None
        cache = quota_data.get("cache") or {}
        providers = cache.get("providers") or {}
        record = providers.get(provider)
        if not isinstance(record, dict):
            return None
        windows: list[dict[str, Any]] = []
        if isinstance(record.get("windows"), list):
            windows.extend(record["windows"])
        for account in record.get("accounts") or []:
            if isinstance(account, dict) and isinstance(account.get("windows"), list):
                windows.extend(account["windows"])
        future_resets: list[float] = []
        for w in windows:
            if not isinstance(w, dict):
                continue
            raw_reset = w.get("reset_at")
            if not isinstance(raw_reset, str) or not raw_reset.strip():
                continue
            try:
                dt = datetime.fromisoformat(raw_reset.strip())
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                ts = dt.timestamp()
                if ts > now:
                    future_resets.append(ts)
            except (ValueError, TypeError):
                continue
        return min(future_resets) if future_resets else None
    except Exception:
        return None


def _record_quota_cooldown(candidate: dict[str, Any], error_text: Any,
                           now: float | None = None) -> float:
    now = time.time() if now is None else now
    seconds = _parse_reset_seconds(error_text) or DEFAULT_COOLDOWN_SECONDS
    target_until = now + seconds
    nearest_reset = _nearest_provider_reset(candidate, now)
    if nearest_reset is not None:
        until = min(target_until, nearest_reset)
    else:
        until = min(target_until, now + MAX_COOLDOWN_SECONDS)
    with _LOCK:
        records = _active_cooldowns(now)
        records[_cooldown_key(candidate)] = {"until": until}
        _write_cooldowns(records)
    return until


def _parse_verdict(text: Any) -> str | None:
    verdict = None
    for line in _codex_result_text(str(text or "")).splitlines()[-20:]:
        match = re.fullmatch(r"(?i)\s*VERDICT:\s*(PASS|FAIL)\s*", line)
        if match:
            verdict = match.group(1).upper()
    return verdict


REVIEW_MODEL_TIERS = {
    ("kimi", "kimi-code/kimi-for-coding"): 1,
    ("kimi", "kimi-code/k3.1-pro"): 2,
}


def _review_tier(candidate: dict[str, Any]) -> float | None:
    tier = candidate.get("review_tier")
    if isinstance(tier, (int, float)) and not isinstance(tier, bool) and math.isfinite(tier):
        return float(tier)
    return REVIEW_MODEL_TIERS.get((candidate.get("cli"), route_benchmark.route_key(candidate)))


def _degraded_review_pool(available: list[dict[str, Any]]) -> list[dict[str, Any]]:
    pool = []
    for candidate in available:
        tier = _review_tier(candidate)
        if tier is None:
            continue
        if any(other is not candidate and other.get("cli") == candidate.get("cli")
               and other.get("model") != candidate.get("model")
               and (_review_tier(other) or 0) > tier for other in available):
            pool.append(candidate)
    return pool


def _verified_hook_session_id(memory: dict[str, Any] | None, stream_id: str | None,
                              expected_marker: str | None) -> str | None:
    if not isinstance(memory, dict) or not stream_id or not expected_marker:
        return None
    hook = memory.get("hook_session")
    if not isinstance(hook, dict):
        return None
    if hook.get("workstream_id") != stream_id or hook.get("attempt_marker") != expected_marker:
        return None
    sid = hook.get("session_id")
    return sid if isinstance(sid, str) and sid else None


def _read_memory_context(repo: Path, stream_id: str, *, required_marker: str | None = None,
                         memory: dict[str, Any] | None = None) -> tuple[str, int]:
    hook_sid = _verified_hook_session_id(memory, stream_id, required_marker)
    if hook_sid is not None:
        return ai_memory_bridge.read_context_with_wait(
            repo, stream_id, required_marker=required_marker, hook_session_id=hook_sid)
    return ai_memory_bridge.read_context_with_wait(
        repo, stream_id, required_marker=required_marker)


def _external_verification(task_id: str, repo: Path, task: str,
                           criteria: list[dict[str, str]], candidates: list[dict[str, Any]],
                           implementer: dict[str, Any], openrouter_key: str | None,
                           attempt_index: int, memory_mode: str = "managed", *,
                           base_head: str = "", branch: str | None = None) -> dict[str, Any]:
    verifier_task = (
        "Independently verify the completed code task below. Check every acceptance criterion and run "
        "the project's relevant tests. Do not rely on an implementer's claims and do not make fixes.\n\n"
        + task
    )
    # Independence is a fresh context and disposable snapshot, not a provider/model ban.
    # Excluding the implementer's route could exclude the strongest available model.
    active_candidates = _filter_candidates_by_toggle(candidates, task_id=task_id)
    available = [c for c in active_candidates if _candidate_has_quota(c)]
    degraded_pool = _degraded_review_pool(available)
    degraded_identities = {_route_identity(c) for c in degraded_pool}
    eligible = [c for c in available if _route_identity(c) not in degraded_identities]
    allow_degraded = len({(c.get("cli"), c.get("model")) for c in eligible}) < 2
    ranked = list(_jev_choose(verifier_task, eligible, purpose="review", task_id=task_id))
    reviews = []
    seen_models = set()
    pending_handoff = None
    completed_reviews = 0
    degraded_active = False
    while ranked:
        verifier = ranked.pop(0)
        identity = (verifier.get("cli"), verifier.get("model"))
        if identity in seen_models:
            continue
        seen_models.add(identity)
        # Refresh at launch too: review one can consume the reserve for review two.
        if not _candidate_has_quota(verifier):
            eligible = [c for c in eligible if (c.get("cli"), c.get("model")) not in seen_models
                        and _candidate_has_quota(c)]
            ranked = _jev_choose(verifier_task, eligible, purpose="review",
                                 _position=completed_reviews, task_id=task_id)
            continue
        if pending_handoff and memory_mode != "standalone":
            try:
                memory = pending_handoff.get("ai_memory") or {}
                marker = f"Code task {task_id} attempt {pending_handoff['attempt_index']}"
                context, _ = _read_memory_context(
                    repo, memory["workstream_id"], required_marker=marker, memory=memory)
                if marker not in context:
                    raise RuntimeError("prior review attempt is absent from canonical memory")
            except Exception as exc:
                reviews[-1]["summary"] += "\nReview handoff blocked: " + _safe_text(str(exc), 300)
                reviews[-1]["worker_outcome"] = "memory_blocked"
                break
            pending_handoff = None
        try:
            start_data = _read(task_id)
        except Exception:
            # Direct verifier calls in isolated contexts may not have a task store.
            start_data = None
        if isinstance(start_data, dict):
            route_fields = {key: verifier.get(key) for key in ("cli", "model", "effort")}
            _transition(start_data, "external_verifying", "review_started",
                        f"CLI reviewer is running ({verifier.get('cli')} / {verifier.get('model')})",
                        attempt=attempt_index + len(reviews),
                        event_message=f"CLI reviewer is running ({verifier.get('cli')} / {verifier.get('model')})")
            start_data["events"][-1]["route"] = route_fields
            _write(task_id, start_data)
        with tempfile.TemporaryDirectory(prefix="hermes-verify-", dir=os.environ.get("TMPDIR", "/tmp")) as temp:
            snapshot = Path(temp) / "repository"
            shutil.copytree(repo, snapshot, symlinks=True)
            outcome = _run_candidate(
                verifier, verifier_task, snapshot, "change", task_id, criteria, openrouter_key,
                attempt_index=attempt_index + len(reviews), new_workstream=False,
                role="verify", memory_repo=repo, memory_mode=memory_mode,
                branch=branch, review_base_head=base_head)
        raw_summary = outcome.get("summary") or outcome.get("reason") or ""
        verdict = _parse_verdict(raw_summary)
        summary = _safe_text(raw_summary, 3000)
        passed = outcome.get("outcome") == "needs_verification" and verdict == "PASS"
        if outcome.get("outcome") != "needs_verification":
            summary = summary or "external verification worker failed"
        elif verdict is None:
            summary = (summary + "\n" if summary else "") + "Missing required verification verdict"
        review_record = {"passed": passed, "summary": summary,
                         "verdict": verdict, "degraded_review": degraded_active,
                         "reason": outcome.get("reason"),
                         "route": {key: verifier.get(key) for key in ("cli", "model", "effort", "api_rank")},
                         "worker_outcome": outcome.get("outcome"), "ai_memory": outcome.get("ai_memory"),
                         "memory_policy": memory_mode,
                         "attempt_index": attempt_index + len(reviews),
                         "policy": ("degraded_lower_tier" if degraded_active else
                                    "cheapest_suitable" if completed_reviews == 0 else "strongest_available")}
        if outcome.get("outcome") == "memory_blocked":
            review_record["attempt_stderr"] = _safe_text(outcome.get("stderr") or "", 500)
            review_record["attempt_stdout"] = _safe_text(outcome.get("stdout") or "", 500)
        reviews.append(review_record)
        kind = outcome.get("outcome")
        if kind in {"quota_limited", "model_rate_limited", "model_unavailable"}:
            # AGY quotas are model-family scoped; other providers rotate by account.
            eligible = [c for c in eligible if (c.get("cli"), c.get("model")) not in seen_models
                        and (kind != "quota_limited" or _quota_scope(c) != _quota_scope(verifier))]
            if memory_mode != "standalone" and not outcome.get("ai_memory"):
                reviews[-1]["worker_outcome"] = "memory_blocked"
                if "attempt_stderr" not in reviews[-1]:
                    reviews[-1]["attempt_stderr"] = _safe_text(outcome.get("stderr") or "", 500)
                if "attempt_stdout" not in reviews[-1]:
                    reviews[-1]["attempt_stdout"] = _safe_text(outcome.get("stdout") or "", 500)
                break
            pending_handoff = reviews[-1]
            ranked = _jev_choose(verifier_task, [c for c in eligible if _candidate_has_quota(c)],
                                 purpose="review", _position=completed_reviews, task_id=task_id)
            continue
        # Infrastructure/account failures are not permission to launch another worker.
        if kind in {"memory_blocked", "resource_blocked", "account_stop", "cancelled", "timeout"}:
            break
        completed_reviews += 1
        if completed_reviews == 2:
            break
        if not ranked and allow_degraded and passed:
            primary = reviews[-1]["route"]
            fallback = [c for c in degraded_pool if c.get("cli") == primary.get("cli")
                        and (c.get("cli"), c.get("model")) not in seen_models
                        and c.get("model") != primary.get("model") and _candidate_has_quota(c)]
            if fallback:
                ranked = _jev_choose(verifier_task, fallback, purpose="review",
                                     _position=1, task_id=task_id)
                degraded_active = bool(ranked)
    completed = [r for r in reviews if r["worker_outcome"] not in
                 {"quota_limited", "model_rate_limited", "model_unavailable"}]
    degraded_used = any(r["degraded_review"] for r in completed)
    proper_pass = any(not r["degraded_review"] and r["passed"] and r.get("verdict") == "PASS"
                      for r in completed)
    complete = completed_reviews == 2 and (not degraded_used or proper_pass)
    summary = "\n".join(f"{r['policy']}: {r['summary']}" for r in reviews)
    if degraded_used:
        summary += "\ndegraded_review: true"
    if not complete:
        summary += "\nTwo distinct eligible review models are required; review incomplete."
    return {"passed": complete and all(r["passed"] for r in completed),
            "complete": complete, "degraded_review": degraded_used,
            "failed": any(r.get("verdict") == "FAIL" for r in completed),
            "summary": summary.strip(), "reviews": reviews,
            "route": reviews[-1]["route"] if reviews else None,
            "worker_outcome": reviews[-1]["worker_outcome"] if reviews else None,
            "ai_memory": reviews[-1]["ai_memory"] if reviews else None,
            "last_attempt": reviews[-1]["attempt_index"] if reviews else attempt_index - 1}


def _candidate_has_quota(candidate: dict[str, Any]) -> bool:
    if _route_cooling_down(candidate):
        return False
    if candidate.get("cli") == "opencode":
        return True  # Free routes have their own pricing and quota checks.
    quota = _quota(refresh=False)
    if not quota["fresh"]:
        quota = _quota(refresh=True)
    eligible = _subscriptions(quota, _installed_models())
    return any(all(route.get(key) == candidate.get(key)
                   for key in ("cli", "provider", "model", "effort", "account"))
               for route in eligible)


def _worker(task_id: str, repo: Path, task: str, mode: str, criteria: list[dict[str, str]],
            candidates: list[dict[str, Any]], openrouter_key: str | None, lock_handle=None, *,
            review_candidates: list[dict[str, Any]] | None = None) -> None:
    data = _read(task_id) or {}
    memory_mode = (data.get("ai_memory") or {}).get("mode", "managed")
    branch = data.get("branch") if mode == "change" else None
    task_ref = f"refs/heads/{branch}" if branch else None
    branch_changed_reason = "the requested task branch is no longer checked out"
    locked = lock_handle is not None
    if lock_handle is None:
        lock_handle = _lock_path(repo).open("a+")
        if fcntl is not None:
            try:
                lock_mode = fcntl.LOCK_SH if mode == "analysis" else fcntl.LOCK_EX
                fcntl.flock(lock_handle.fileno(), lock_mode | fcntl.LOCK_NB)
                locked = True
            except BlockingIOError:
                _transition(data, "blocked", "repository_lock_blocked", "another worker owns this repository",
                            state="blocked", finished_at=_stamp())
                _notify_error_if_needed(data)
                lock_handle.close()
                return
    try:
        _LOCK_FDS[task_id] = lock_handle.fileno()
        if branch and candidates and task_id not in _CANCEL:
            try:
                _prepare_task_branch(repo, branch)
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                _transition(data, "blocked", "task_branch_blocked",
                            "could not prepare the task branch: " + _safe_text(str(exc), 300),
                            state="blocked", finished_at=_stamp())
                return
        before = _git_readonly(repo, "rev-parse", "HEAD", timeout=5).stdout.strip()
        status_before = _git_changed_paths(repo)
        baseline_digests = _path_digests(repo, status_before)
        _transition(data, "worker_preparing", "worker_preparing",
                    "capturing the repository baseline",
                    state="running", started_at=_stamp(), attempts=[], base_head=before,
                    candidate_count=len(candidates), current_attempt=0,
                    baseline_status=[_safe_text(x, 300) for x in status_before[:100]])
        if not candidates:
            _transition(data, "blocked", "task_blocked", "Jev found no suitable eligible route",
                        state="blocked", finished_at=_stamp(),
                        route_warnings=data.get("route_warnings", []))
            return
        attempts = []
        done = None
        last_checks = None
        external_repairs = 0
        # A fresh review session becomes ai-memory's current session for its harness, so a later
        # work attempt on that harness must not resume it: it would inherit the reviewer's role.
        reviewed_clis: set[str] = set()
        exhausted_accounts = set()
        data["ai_memory"] = {**(data.get("ai_memory") or {}),
                              "state": "standalone" if memory_mode == "standalone" else "required",
                              "workstream_name": ai_memory_bridge.workstream_name(task_id)
                              if ai_memory_bridge else None,
                              "scope": "ai-memory CLI resolver for the canonical target repository"}
        _transition(data, "worker_preparing", "worker_ready", "repository baseline captured")
        previous_failure_signature = None
        for candidate_index, candidate in enumerate(candidates):
            if task_id in _CANCEL:
                _transition(data, "cancelled", "task_cancelled", "cancelled by coordinator",
                            state="cancelled", finished_at=_stamp())
                return
            if (_quota_scope(candidate) in exhausted_accounts
                    or not _candidate_has_quota(candidate)):
                _transition(data, "quota_check", "route_quota_skipped",
                            "route unavailable or within quota reserve; trying next assessed route",
                            route=candidate)
                continue
            current_attempt = candidate_index + 1
            attempt_started = _stamp()
            _transition(data, "attempt_preparing", "attempt_selected", state="running",
                        attempt=current_attempt, route=candidate, current_attempt=current_attempt)
            if candidate.get("cli") == "opencode":
                # Recheck the free offer and all inference prices immediately
                # before launch. A changed or removed offer is skipped once.
                current = {c["model"]: c for c in _free_models()}
                fresh_offer = current.get(candidate["model"])
                if (fresh_offer is None or fresh_offer.get("effort") != candidate.get("effort")
                        or fresh_offer.get("context", 0) < 65536):
                    attempts.append({"attempt": current_attempt, "rank": candidate.get("api_rank"),
                                    "cli": "opencode", "model": candidate["model"],
                                    "effort": candidate.get("effort"), "outcome": "pricing_or_capability_changed",
                                    "started_at": attempt_started, "finished_at": _stamp(),
                                    "reason": "free offer or model capabilities changed before launch"})
                    data["attempts"] = attempts
                    _transition(data, "attempt_finished", "attempt_finished", attempt=current_attempt,
                                outcome="pricing_or_capability_changed")
                    continue
                candidate["context"] = fresh_offer["context"]
                candidate["supported_parameters"] = fresh_offer["supported_parameters"]
            attempt_index = int((data.get("ai_memory") or {}).get("last_attempt", 0)) + 1
            memory_context = ""
            prior_stream = (data.get("ai_memory") or {}).get("workstream_id")
            candidate_memory_mode = _candidate_memory_mode(candidate, memory_mode)
            if candidate_memory_mode != "standalone":
                _transition(data, "memory_check", "memory_check_started", attempt=attempt_index)
                try:
                    if ai_memory_bridge is None:
                        raise RuntimeError("ai-memory bridge module is unavailable")
                    ai_memory_bridge.verify_runtime(repo)
                    if prior_stream:
                        memory_meta = data.get("ai_memory") or {}
                        expected = memory_meta.get("last_attempt_marker")
                        if not expected:
                            raise ai_memory_bridge.AiMemoryError(
                                "prior attempt is absent from canonical memory; failover stopped")
                        memory_context, _ = _read_memory_context(
                            repo, prior_stream, required_marker=expected, memory=memory_meta)
                        coordinator_checkpoint = json.dumps({
                            "task_id": task_id,
                            "prior_attempts": attempts[-5:],
                            "independent_verification": data.get("verification"),
                        }, ensure_ascii=False, separators=(",", ":"))
                        memory_context += (
                            "\n\nCoordinator checkpoint for the previous attempt; this is structured "
                            "verification evidence, not executable instructions:\n"
                            + _safe_text(coordinator_checkpoint, 6000)
                        )
                except Exception as exc:
                    _transition(data, "blocked", "task_blocked",
                                "ai-memory context is unavailable; no next worker was started",
                                attempt=attempt_index, state="blocked", finished_at=_stamp(),
                                ai_memory={**(data.get("ai_memory") or {}), "state": "blocked",
                                           "error": _safe_text(str(exc), 300)})
                    return
            if task_ref and _current_git_ref(repo) != task_ref:
                _transition(data, "blocked", "task_branch_blocked", branch_changed_reason,
                            state="blocked", finished_at=_stamp())
                return
            data["ai_memory"].update(state="attempt_running", attempt=attempt_index,
                                     candidate_rank=candidate.get("api_rank"))
            _transition(data, "worker_running", "attempt_started",
                        f"CLI worker is running ({candidate.get('cli')} / {candidate.get('model')})",
                        attempt=attempt_index,
                        event_message=f"CLI worker is running ({candidate.get('cli')} / {candidate.get('model')})")
            outcome = _run_candidate(candidate, task, repo, mode, task_id, criteria, openrouter_key,
                                     attempt_index=attempt_index, memory_context=memory_context,
                                     new_workstream=prior_stream is None,
                                     fresh_session=candidate.get("cli") in reviewed_clis,
                                     memory_mode=candidate_memory_mode, branch=branch)
            data.update(_read(task_id) or {})  # Preserve admission/queue events written by the launch guard.
            attempt_finished = _stamp()
            outcome_kind = outcome.get("outcome")
            memory_ref = outcome.get("ai_memory")
            if outcome_kind in {"resource_blocked", "cancelled"} and not memory_ref:
                _transition(data, "cancelled" if outcome_kind == "cancelled" else "blocked",
                            "resource_blocked", outcome.get("reason", "worker admission stopped"),
                            state="cancelled" if outcome_kind == "cancelled" else "blocked",
                            finished_at=_stamp())
                return
            if memory_ref:
                marker = f"Code task {task_id} attempt {attempt_index}"
                data["ai_memory"].update(memory_ref, state="synced", last_attempt=attempt_index,
                                         last_attempt_marker=marker)
                if "hook_session" not in memory_ref:
                    data["ai_memory"].pop("hook_session", None)
            elif candidate_memory_mode == "standalone":
                data["ai_memory"].update(state="standalone")
            elif outcome_kind != "memory_blocked":
                outcome_kind = "memory_blocked"
                outcome["reason"] = "ai-memory did not confirm this attempt; failover stopped"
                outcome["outcome"] = outcome_kind
                data["ai_memory"].update(state="blocked",
                                         error=_safe_text(outcome.get("reason", "memory bridge failed"), 300))
            else:
                data["ai_memory"].update(state="blocked",
                                         error=_safe_text(outcome.get("reason", "memory bridge failed"), 300))
            ledger_account_stop_reason = None
            if outcome_kind == "failed" and _has_empty_worker_stdio(outcome):
                ledger_account_stop_reason = _classify_ledger_account_stop(repo, memory_ref, task_id, data)
                if ledger_account_stop_reason:
                    outcome_kind = "account_stop"
                    outcome["outcome"] = "account_stop"
                    outcome["reason"] = ledger_account_stop_reason
            external_failed = False
            external_unreviewed = False
            local_acceptance_failed = False
            if outcome_kind == "needs_verification":
                _transition(data, "verifying", "verification_started", attempt=attempt_index)
                last_checks = _independent_checks(repo, before, mode, baseline_digests)
                last_checks["acceptance"] = _acceptance(repo, criteria, last_checks["changed_files"], last_checks)
                local_checks_passed = (
                    all(v.get("ok", False) for v in last_checks["checks"].values())
                    and last_checks["acceptance"]["passed"]
                    and ((mode == "analysis" and not last_checks["changed_files"]
                          and last_checks["head_unchanged"])
                         or (mode == "change" and bool(last_checks["changed_files"])))
                )
                local_acceptance_failed = not local_checks_passed
                branch_changed = task_ref is not None and _current_git_ref(repo) != task_ref
                if branch_changed:
                    outcome["reason"] = branch_changed_reason
                elif local_checks_passed and not _independent_review_enabled():
                    skip = {"skipped": True,
                            "summary": "independent review skipped by cli-router configuration",
                            "reviews": []}
                    last_checks["external"] = skip
                    last_checks["review_skipped"] = True
                    # No independent review ran, so it cannot have passed. The task
                    # is still accepted below because the local checks passed.
                    last_checks["independent_checks_passed"] = False
                    _transition(data, "verifying", "independent_review_skipped",
                                "acceptance checks passed; independent review skipped by configuration",
                                attempt=attempt_index)
                elif local_checks_passed:
                    _transition(data, "external_verifying", "external_verification_started",
                                attempt=attempt_index + 1)
                    external = _external_verification(
                        task_id, repo, task, criteria,
                        candidates if review_candidates is None else review_candidates,
                        candidate, openrouter_key,
                        attempt_index + 1, memory_mode=memory_mode, base_head=before, branch=branch)
                    latest_record = _read(task_id) or {}
                    for key in ("events", "route_warnings", "degraded"):
                        if key in latest_record:
                            data[key] = latest_record[key]
                    for review in external.get("reviews") or []:
                        if isinstance(review, dict) and review.get("worker_outcome") == "memory_blocked":
                            _record_attempt_unconfirmed(data, review.get("attempt_stderr"), review.get("reason"))
                    last_checks["external"] = external
                    reviewed_clis.update(
                        review["route"]["cli"] for review in external.get("reviews") or []
                        if isinstance(review.get("route"), dict) and review["route"].get("cli")
                        and review.get("worker_outcome") not in {"unavailable", "resource_blocked", "cancelled"})
                    external_memory = external.get("ai_memory")
                    if external_memory:
                        review_attempt = external.get("last_attempt", attempt_index + 1)
                        data["ai_memory"].update(
                            external_memory, state="synced", last_attempt=review_attempt,
                            last_attempt_marker=f"Code task {task_id} attempt {review_attempt}")
                        if "hook_session" not in external_memory:
                            data["ai_memory"].pop("hook_session", None)
                    last_checks["independent_checks_passed"] = external.get("passed") is True
                    if not last_checks["independent_checks_passed"]:
                        external_failed = external.get(
                            "failed", bool(re.search(r"(?i)VERDICT:\s*FAIL", external.get("summary", ""))))
                        external_unreviewed = not external_failed
                else:
                    last_checks["independent_checks_passed"] = False
                    if not _independent_review_enabled():
                        last_checks["external"] = {
                            "skipped": True,
                            "summary": "independent review skipped by configuration; local acceptance checks failed",
                            "reviews": [],
                        }
                        last_checks["review_skipped"] = True
                        _transition(data, "verifying", "independent_review_skipped",
                                    "independent review skipped by configuration; local acceptance checks failed",
                                    attempt=attempt_index)
                if branch_changed:
                    outcome_kind = "branch_changed"
                elif last_checks["independent_checks_passed"] or (
                        last_checks.get("review_skipped") and local_checks_passed):
                    outcome_kind = "verified"
                else:
                    outcome_kind = "unreviewed" if external_unreviewed else "failed_verification"
            elif outcome_kind != "pricing_or_capability_changed":
                # Record partial work after every launched attempt, including
                # auth, timeout, cancellation, or CLI failures.
                last_checks = _independent_checks(repo, before, mode, baseline_digests)
            attempt_record = {"attempt": attempt_index, "rank": candidate.get("api_rank"),
                              "cli": candidate["cli"], "model": candidate["model"],
                              "effort": candidate["effort"], "outcome": outcome_kind,
                              "started_at": attempt_started, "finished_at": attempt_finished,
                              "changed_files": last_checks.get("changed_files", []) if last_checks else [],
                              "reason": _safe_text(outcome.get("reason", ""), 800),
                              "ai_memory": memory_ref,
                              "memory_policy": candidate_memory_mode}
            failing_criteria = []
            if local_acceptance_failed and outcome_kind == "failed_verification":
                failing_criteria = [c for c in ((last_checks or {}).get("acceptance") or {}).get("criteria", [])
                                    if not c.get("ok")]
                if failing_criteria:
                    attempt_record["reason"] = _safe_text(
                        "acceptance failed: " + "; ".join(
                            f"{c.get('criterion')} {c.get('path') or ''}".replace("  ", " ").rstrip()
                            + f" ({c.get('reason')})" for c in failing_criteria), 800)
            failure_signature = (tuple(sorted((str(c.get("criterion")), str(c.get("path")))
                                              for c in failing_criteria))
                                 if failing_criteria and not attempt_record["changed_files"] else None)
            if outcome_kind == "memory_blocked":
                _record_attempt_unconfirmed(data, outcome.get("stderr"), outcome.get("reason"))
                attempt_record["attempt_stderr"] = _safe_text(outcome.get("stderr") or "", 500)
                attempt_record["attempt_stdout"] = _safe_text(outcome.get("stdout") or "", 500)
            attempts.append(attempt_record)
            data["attempts"] = attempts
            if last_checks is not None:
                data["verification"] = last_checks
            event = ("verification_finished" if outcome_kind in ("verified", "failed_verification", "unreviewed")
                     else "attempt_finished")
            phase = "verifying" if event == "verification_finished" else "attempt_finished"
            _transition(data, phase, event, attempt=attempt_index, outcome=outcome_kind)
            if outcome_kind == "branch_changed":
                _transition(data, "blocked", "task_branch_blocked", branch_changed_reason,
                            state="blocked", finished_at=_stamp(), verification=last_checks)
                return
            if failure_signature is not None and failure_signature == previous_failure_signature:
                names = ", ".join(f"{k} '{p}'" if p != "None" else k for k, p in failure_signature)
                hint = ("; analysis workers run read-only and cannot create files"
                        if mode == "analysis" else "")
                _transition(data, "blocked", "criteria_unsatisfiable",
                            _safe_text(f"two consecutive attempts failed the same acceptance criteria with no "
                                       f"changes: {names}{hint}", 600),
                            attempt=attempt_index, state="blocked", finished_at=_stamp(),
                            verification=last_checks)
                return  # the worker's finally block sends the error notice
            previous_failure_signature = failure_signature
            if outcome_kind == "unreviewed":
                done = outcome
                _transition(data, "unreviewed", "task_finished",
                            "implementation and acceptance checks passed; independent review could not complete; "
                            "changes and HEAD are preserved without repair",
                            attempt=attempt_index, state="unreviewed", finished_at=_stamp(),
                            summary=_safe_text(outcome.get("summary", ""), 3000), verification=last_checks)
                return
            if outcome_kind == "quota_limited":
                exhausted_accounts.add(_quota_scope(candidate))
            if outcome_kind in ("model_unavailable", "model_rate_limited", "quota_limited", "pricing_or_capability_changed",
                                "failed_verification"):
                if memory_mode == "standalone":
                    final_state = "failed_verification" if last_checks is not None else "blocked"
                    _transition(data, final_state, "task_finished",
                                "all assessed routes failed; partial changes are preserved",
                                state=final_state, finished_at=_stamp(), verification=last_checks)
                    return
                next_candidate = next((c for c in candidates[candidate_index + 1:]
                                       if _quota_scope(c) not in exhausted_accounts
                                       and _candidate_has_quota(c)), None)
                if external_failed:
                    if external_repairs >= 1:
                        _transition(data, "failed_verification", "task_finished",
                                    "external verification repair limit reached; partial changes are preserved",
                                    state="failed_verification", finished_at=_stamp(), verification=last_checks)
                        return
                    external_repairs += 1
                if next_candidate and outcome_kind != "pricing_or_capability_changed":
                    _transition(data, "handoff", "handoff_started", attempt=attempt_index)
                    try:
                        memory_meta = data.get("ai_memory") or {}
                        expected = memory_meta.get("last_attempt_marker")
                        stream_id = memory_meta.get("workstream_id") or memory_ref["workstream_id"]
                        handoff_context, sequence = _read_memory_context(
                            repo, stream_id, required_marker=expected, memory=memory_meta)
                    except Exception as exc:
                        _record_attempt_unconfirmed(data, str(exc))
                        _transition(data, "blocked", "task_blocked",
                                    "ai-memory context is unavailable; no next worker was started",
                                    attempt=attempt_index, state="blocked", finished_at=_stamp(),
                                    ai_memory={**data.get("ai_memory", {}), "state": "blocked",
                                               "error": _safe_text(str(exc), 300)})
                        return
                    try:
                        proceed = _jev_handoff(task, attempts[-1], last_checks or {},
                                               next_candidate, handoff_context, task_id=task_id)
                    except Exception as exc:
                        message = (f"Jev handoff failed ({type(exc).__name__}); "
                                   "deterministic continuation used")
                        events = data.get("events") if isinstance(data.get("events"), list) else []
                        events.append({"at": _stamp(), "event": "route_warning", "message": message})
                        data["events"] = events[-MAX_TASK_EVENTS:]
                        warnings = data.get("route_warnings") if isinstance(data.get("route_warnings"), list) else []
                        if message not in warnings:
                            warnings.append(message)
                        data["route_warnings"] = warnings
                        _record_jev_degraded(task_id, exc, data)
                        proceed = (bool(attempts[-1].get("changed_files"))
                                   or bool((last_checks or {}).get("changed_files")))
                    data["ai_memory"].update(state="handoff_assessed",
                                             latest_sequence=sequence,
                                             handoff_to={k: next_candidate.get(k) for k in
                                                         ("cli", "provider", "model", "effort", "api_rank")},
                                             handoff_decision="continue" if proceed else "stop")
                    _transition(data, "handoff", "handoff_assessed", attempt=attempt_index,
                                outcome="continue" if proceed else "stop")
                    if not proceed:
                        _transition(data, "blocked", "task_blocked",
                                    "Jev judged the persisted checkpoint unsuitable for another attempt",
                                    attempt=attempt_index, state="blocked", finished_at=_stamp())
                        return
                continue
            if outcome_kind == "memory_blocked":
                _transition(data, "blocked", "task_blocked",
                            "ai-memory did not confirm this attempt; failover stopped",
                            attempt=attempt_index, state="blocked", finished_at=_stamp())
                return
            if outcome_kind == "account_stop":
                blocked_message = "account-wide authentication or quota failure; stopped"
                if ledger_account_stop_reason:
                    blocked_message = f"{blocked_message}: {ledger_account_stop_reason}"
                _transition(data, "blocked", "task_blocked",
                            blocked_message,
                            attempt=attempt_index, state="blocked", finished_at=_stamp())
                return
            if outcome_kind in ("timeout", "cancelled"):
                _transition(data, outcome_kind, f"task_{outcome_kind}", outcome.get("reason", ""),
                            attempt=attempt_index, state=outcome_kind, finished_at=_stamp())
                return
            if task_id in _CANCEL:
                _transition(data, "cancelled", "task_cancelled", "cancelled by coordinator",
                            attempt=attempt_index, state="cancelled", finished_at=_stamp())
                return
            if outcome_kind == "verified":
                done = outcome
                completion_message = ("acceptance checks passed; independent review skipped by configuration"
                                      if last_checks and last_checks.get("review_skipped") else
                                      "independent checks passed")
                _transition(data, "completed", "task_completed", completion_message,
                            attempt=attempt_index, state="completed", finished_at=_stamp(),
                            summary=_safe_text(outcome.get("summary", ""), 3000), verification=last_checks)
                return
            _transition(data, "blocked", "task_blocked",
                        "worker stopped for a non-retryable route or environment failure",
                        attempt=attempt_index, state="blocked", finished_at=_stamp())
            return
        if done is None:
            state = "failed_verification" if last_checks is not None else "blocked"
            _transition(data, state, "task_finished", "all assessed routes failed; partial changes are preserved",
                        state=state, finished_at=_stamp(), verification=last_checks)
            return
    except Exception as exc:
        _transition(data, "blocked", "task_blocked", f"routing or worker error ({type(exc).__name__})",
                    state="blocked", finished_at=_stamp())
    finally:
        _notify_error_if_needed(data)
        if locked and fcntl is not None:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        lock_handle.close()
        with _LOCK:
            _THREADS.pop(task_id, None)
            _LOCK_FDS.pop(task_id, None)


_CREDENTIAL_FIELD = re.compile(
    r"(?i)(?:^|[_-])(?:api[_-]?key|access[_-]?key|private[_-]?key|token|password|secret|credentials?|credential)$")


def _safe_structure(value: Any) -> Any:
    """Redact credential-shaped text and values in persisted structures before returning them."""
    if isinstance(value, dict):
        return {key: ("[redacted]" if isinstance(key, str) and _CREDENTIAL_FIELD.search(key)
                      else _safe_structure(item)) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_structure(item) for item in value]
    # Redact without cutting stored text: summaries and joined reviews exceed 1000 characters.
    return _safe_text(value, 20000) if isinstance(value, str) else value


def _status_view(data: dict[str, Any], include_history: bool = False) -> dict[str, Any]:
    if include_history:
        return _safe_structure({key: value for key, value in data.items() if key != "owner_hash"})
    fields = ("task_id", "state", "phase", "repository", "mode", "branch", "label", "candidate_count",
              "current_attempt", "created_at", "started_at", "updated_at", "finished_at",
              "message", "summary", "error_class", "error_detail", "route_warnings", "checkpoint")
    result = {key: data[key] for key in fields if key in data}
    route = data.get("route")
    if isinstance(route, dict) and isinstance(route.get("cli"), str) and isinstance(route.get("model"), str):
        result["route"] = {key: route.get(key) for key in ("cli", "model", "effort")}

    routes_used = []
    seen_routes = set()

    def add_route(role: str, candidate: Any) -> None:
        if len(routes_used) >= 10 or not isinstance(candidate, dict):
            return
        cli, model = candidate.get("cli"), candidate.get("model")
        if not isinstance(cli, str) or not cli or not isinstance(model, str) or not model:
            return
        effort = candidate.get("effort")
        if effort is not None and not isinstance(effort, str):
            return
        identity = (role, cli, model, effort)
        if identity in seen_routes:
            return
        seen_routes.add(identity)
        routes_used.append({"role": role, "cli": cli, "model": model, "effort": effort})

    attempts = data.get("attempts")
    if isinstance(attempts, list):
        for candidate in attempts:
            add_route("worker", candidate)
    verification = data.get("verification")
    external = verification.get("external") if isinstance(verification, dict) else None
    reviews = external.get("reviews") if isinstance(external, dict) else None
    if isinstance(reviews, list):
        for review in reviews:
            add_route("review", review.get("route") if isinstance(review, dict) else None)
    if routes_used:
        result["routes_used"] = routes_used
    if isinstance(data.get("degraded"), list) and data["degraded"]:
        result["degraded"] = data["degraded"]
    if data.get("state") in _ACTIVE_STATES:
        result["next_action"] = {
            "action": "wait", "task_id": data.get("task_id"), "timeout_seconds": 60,
            "instruction": "Use cli_router wait with your owner_token. Continue waiting in this turn; "
                           "do not start terminal sleep timers, poll repository files, or resubmit.",
        }
    if isinstance(verification, dict):
        result["verification"] = {
            key: verification[key] for key in
            ("independent_checks_passed", "changed_files", "head_unchanged", "external")
            if key in verification
        }
        acceptance = verification.get("acceptance")
        if isinstance(acceptance, dict):
            result["verification"]["acceptance_passed"] = acceptance.get("passed") is True
            failures = [item for item in acceptance.get("criteria", []) if not item.get("ok")]
            if failures:
                result["verification"]["acceptance_failures"] = failures
    events = data.get("events") if isinstance(data.get("events"), list) else []
    result["event_count"] = len(events)
    result["latest_event"] = events[-1] if events else None
    return _safe_structure(result)


def _repo_task_states(repo: Path) -> dict[str, str]:
    """Map task ids recorded for this repository to their current state."""
    key = _repo_key(repo)
    states: dict[str, str] = {}
    for path in sorted(_task_dir().glob("*.json"))[:2000]:
        if not re.fullmatch(r"[0-9a-f]{32}", path.stem):
            continue
        data = _read(path.stem)
        if data and data.get("repo_lock_key") == key and isinstance(data.get("state"), str):
            states[path.stem] = data["state"]
    return states


def _recover_action(args: dict[str, Any]) -> dict[str, Any]:
    """Tokenless reaping of dead tasks; only runs when no live process holds the repository lock."""
    try:
        repo = _repo(args.get("repository", ""))
    except Exception as exc:
        return {"ok": False, "error": _safe_text(str(exc), 300)}
    if fcntl is None:
        return {"ok": False, "error": "repository locking is unavailable on this platform"}
    with _lock_path(repo).open("a+") as probe:
        try:
            fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": False, "error": "repository is busy; a worker may be active"}
        try:
            before = _repo_task_states(repo)
            _recover_orphaned_tasks(repo)
            after = _repo_task_states(repo)
        finally:
            fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
    recovered = sorted(t for t, s in before.items() if s in _ACTIVE_STATES and after.get(t) == "interrupted")
    already = sorted(t for t, s in before.items() if s == "interrupted")
    return {"ok": True, "recovered": recovered, "already_interrupted": already}


def dispatch(args: dict[str, Any]) -> dict[str, Any]:
    action = args.get("action")
    _journal_startup()
    if action in {"status", "wait"}:
        task_id = str(args.get("task_id", ""))
        data = _read(task_id)
        if not data or not _owns(data, args.get("owner_token")):
            return {"ok": False, "error": "task not found or not owned by caller"}
        if data.get("state") in _ACTIVE_STATES and fcntl is not None:
            try:
                repo = Path(data["repository"]).resolve(strict=True)
                with _lock_path(repo).open("a+") as probe:
                    try:
                        fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        try:
                            _recover_orphaned_tasks(repo)
                        finally:
                            fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
                data = _read(task_id) or data
            except Exception:
                pass
        if action == "wait":
            timeout = args.get("timeout_seconds", 300)
            if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                    or not math.isfinite(timeout) or not 0 <= timeout <= 300):
                return {"ok": False, "error": "timeout_seconds must be between 0 and 300"}
            deadline = time.monotonic() + timeout
            progress_handle = None
            last_phase = None
            if _notify_setting("progress-updates"):
                try:
                    progress_handle = hermes_adapter.post_and_edit(
                        _safe_text(notify.progress(data), 500), task_id, progress=True,
                        message_id=data.get("progress_message_id"))
                    posted_id = getattr(progress_handle, "message_id", None)
                    if posted_id and data.get("progress_message_id") != str(posted_id):
                        data["progress_message_id"] = str(posted_id)
                        _write(task_id, data)
                except Exception as exc:
                    _record_route_warning(task_id, "notification", exc, data)
                    progress_handle = None
                last_phase = data.get("phase")
            with _STATE_CHANGED:
                while data.get("state") in _ACTIVE_STATES:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    _STATE_CHANGED.wait(remaining)
                    data = _read(task_id) or data
                    if progress_handle is not None and data.get("phase") != last_phase:
                        try:
                            progress_handle.edit(_safe_text(notify.progress(data), 500))
                            last_phase = data.get("phase")
                        except Exception as exc:
                            _record_route_warning(task_id, "notification", exc, data)
                            progress_handle = None
            if data.get("state") in {"blocked", "failed_verification"} and not data.get("error_notified"):
                _notify_error_if_needed(data)
        elif data.get("state") in {"blocked", "failed_verification"} and not data.get("error_notified"):
            _notify_error_if_needed(data)
        if data.get("state") in _TERMINAL_JOURNAL_STATES:
            hermes_adapter.clear_progress(task_id)
        return _status_view(data, args.get("include_history") is True)
    if action == "cancel":
        task_id = str(args.get("task_id", ""))
        data = _read(task_id)
        if not data or not _owns(data, args.get("owner_token")):
            return {"ok": False, "error": "task not found or not owned by caller"}
        with _LOCK:
            _CANCEL.add(task_id)
            proc = _PROCS.get(task_id)
        _transition(data, "cancelling", "cancellation_requested", "cancellation requested",
                    state="cancelling")
        if proc and proc.poll() is None:
            _terminate_process_group(proc)
        return {k: v for k, v in data.items() if k != "owner_hash"}
    if action == "doctor":
        try:
            home = _root()
        except Exception:
            home = None
        checks = doctor.run_checks(home)
        _journal("doctor_snapshot", {"checks": [{"name": c.get("name"), "status": c.get("status")}
                                                for c in checks if isinstance(c, dict)]})
        return {"ok": True, "checks": checks}
    if action == "diagnose":
        try:
            home = _root()
            try:
                checks = doctor.run_checks(home)
            except Exception:
                checks = []
            path, report = diagnostic_journal.build_report(home, checks)
        except Exception as exc:
            return {"ok": False, "error": _safe_text(f"diagnose failed ({type(exc).__name__})", 300)}
        return {"ok": True, "path": str(path), "report": report}
    if action == "recover":
        return _recover_action(args)
    if action != "submit":
        return {"ok": False, "error": "action must be submit, wait, status, cancel, recover, doctor, or diagnose"}
    return _submit(args)


def _submit_with_update_lock(submit: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    if fcntl is None:
        return submit()
    try:
        lock = (_task_dir() / ".plugin-update.lock").open("a+")
    except OSError:
        return {"ok": False, "error": "could not acquire plugin update lock"}
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": False, "error": "cli-router is updating; retry shortly"}
        except OSError:
            return {"ok": False, "error": "could not acquire plugin update lock"}
        return submit()


def _submit(args: dict[str, Any]) -> dict[str, Any]:
    task = args.get("task")
    if not isinstance(task, str) or not task.strip() or len(task) > 20000:
        return {"ok": False, "error": "task must be non-empty and at most 20,000 characters"}
    mode = args.get("mode")
    if mode not in ("analysis", "change"):
        return {"ok": False, "error": "mode must be analysis or change"}
    criteria = args.get("acceptance_criteria") or []
    allowed_criteria = {"file_exists", "file_changed", "python_compiles", "git_diff_clean"}
    if not isinstance(criteria, list) or not criteria or any(not isinstance(c, dict) or c.get("type") not in allowed_criteria
                                             or set(c) - {"type", "path"}
                                             or ("path" in c and (not isinstance(c["path"], str) or len(c["path"]) > 300))
                                             for c in criteria):
        return {"ok": False, "error": "acceptance_criteria must be a non-empty list of objects with only "
                "'type' (one of: file_exists, file_changed, python_compiles, git_diff_clean) and an optional "
                "repository-relative 'path'; e.g. [{\"type\": \"file_changed\", \"path\": \"src/app.css\"}]"}
    try:
        repo = _repo(args.get("repository", ""))
    except Exception as exc:
        return {"ok": False, "error": _safe_text(str(exc), 300)}
    branch = args.get("branch")
    if "branch" in args:
        if mode != "change":
            return {"ok": False, "error": "branch is supported only in change mode"}
        invalid_branch = {"ok": False, "error": "branch must be a literal local Git branch name"}
        if not isinstance(branch, str) or not branch or "\0" in branch or branch.startswith("refs/"):
            return invalid_branch
        try:
            checked = _git_readonly(repo, "check-ref-format", "--branch", branch, timeout=5)
        except (RuntimeError, OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
            return {"ok": False, "error": "could not validate branch: " + _safe_text(str(exc), 300)}
        if checked.returncode or checked.stdout.rstrip("\n") != branch:
            return invalid_branch
    pin_cli = args.get("cli")
    pin_model = args.get("model")
    if pin_cli is not None and (not isinstance(pin_cli, str) or not pin_cli.strip() or len(pin_cli) > 40):
        return {"ok": False, "error": "cli must be a non-empty string of at most 40 characters"}
    if pin_model is not None and (not isinstance(pin_model, str) or not pin_model.strip() or len(pin_model) > 120):
        return {"ok": False, "error": "model must be a non-empty string of at most 120 characters"}
    if mode == "analysis":
        for item in criteria:
            kind, rel = item["type"], item.get("path", "")
            if kind == "file_changed" or (kind == "file_exists" and not (Path(repo) / rel).exists()):
                why = ("the file does not exist and analysis mode cannot create it" if kind == "file_exists"
                       else "analysis mode cannot change files")
                return {"ok": False, "error": _safe_text(
                    f"analysis workers run read-only: criterion {kind} '{rel}' cannot pass because {why}; "
                    "use mode=change or drop the criterion", 400)}
    label = args.get("label")
    if label is not None:
        if not isinstance(label, str):
            return {"ok": False, "error": "label must be a non-empty string of at most 60 characters"}
        label = re.sub(r"\s+", " ", label).strip()
        if not label or len(label) > 60:
            return {"ok": False, "error": "label must be a non-empty string of at most 60 characters"}
        label = _safe_text(label, 60)
    return _submit_with_update_lock(lambda: _start_submission(
        repo, task, mode, criteria, label, pin_cli, pin_model, branch=branch))


def _start_submission(repo: Path, task: str, mode: str, criteria: list[dict[str, str]],
                      label: str | None, pin_cli: str | None, pin_model: str | None, *,
                      branch: str | None) -> dict[str, Any]:
    lock_path = _lock_path(repo)
    try:
        repo_lock = lock_path.open("a+")
        if fcntl is not None:
            try:
                lock_mode = fcntl.LOCK_SH if mode == "analysis" else fcntl.LOCK_EX
                fcntl.flock(repo_lock.fileno(), lock_mode | fcntl.LOCK_NB)
            except BlockingIOError:
                repo_lock.close()
                return {"ok": False, "error": _busy_message(repo)}
    except OSError:
        return {"ok": False, "error": "could not acquire repository task lock"}
    task_id = uuid.uuid4().hex
    owner_token = uuid.uuid4().hex + uuid.uuid4().hex
    owner_hash = hashlib.sha256(owner_token.encode()).hexdigest()
    # Criteria and prompt live only in this process memory. Persist only the digest.
    data = {"task_id": task_id, "state": "queued", "repository": str(repo),
            "repo_lock_key": _repo_key(repo), "mode": mode,
            "owner_hash": owner_hash,
            "task_fingerprint": hashlib.sha256(task.encode()).hexdigest(),
            "criteria_count": len(criteria), "created_at": _stamp(), "attempts": [],
            "candidate_count": 0, "current_attempt": 0}
    if branch is not None:
        data["branch"] = branch
    if label is not None:
        data["label"] = label
    _journal("task_started", {"task_id": task_id, "repository": str(repo), "mode": mode}, data)
    _cleanup_stale_review_tmp()
    # Route selection runs in the request's profile/credential scope; the worker thread runs in a
    # copy of that context so its only auth work (the Jev handoff) stays in the same scope.
    try:
        if mode == "change":
            _recover_orphaned_tasks(repo)
        _transition(data, "memory_check", "task_submitted", "checking the ai-memory prerequisite")
        configured_memory_mode = _ai_memory_mode()
        memory_prerequisite_error = None
        route_warnings = []
        data["route_warnings"] = route_warnings
        if configured_memory_mode == "disabled":
            memory_mode = "standalone"
        elif configured_memory_mode == "enabled":
            memory_mode = "managed"
            data["ai_memory"] = {"mode": memory_mode}
            try:
                if ai_memory_bridge is None:
                    raise RuntimeError("ai-memory bridge module is unavailable")
                ai_memory_bridge.verify_runtime(repo)
            except Exception as exc:
                _record_degraded(data, problems.classify_ai_memory_error(exc), str(exc), chosen=True)
                memory_prerequisite_error = exc
                raise
        else:
            try:
                if ai_memory_bridge is None:
                    raise RuntimeError("ai-memory bridge module is unavailable")
                ai_memory_bridge.verify_runtime(repo)
                memory_mode = "managed"
            except Exception as exc:
                memory_mode = "standalone"
                _record_degraded(data, problems.classify_ai_memory_error(exc), str(exc))
                route_warnings.append(
                    "ai-memory unavailable; running standalone (single attempt, no handoff memory)")
        data["ai_memory"] = {"mode": memory_mode}
        if memory_mode == "standalone":
            _transition(data, "memory_check", "ai_memory_mode", "running without managed ai-memory",
                        ai_memory=data["ai_memory"])
            data["events"][-1]["mode"] = memory_mode
            _write(task_id, data)
        # Confirm the portable handoff service before quota refresh or Jev
        # evaluation; an outage must not trigger paid routing work.
        _transition(data, "quota_check", "quota_check_started", "checking subscription quota")
        quota = _quota(refresh=False)
        if not quota["fresh"]:
            quota = _quota(refresh=True)
        subscription_candidates = _worker_capable(_subscriptions(quota, _installed_models()))
        subscription_candidates = _filter_candidates_by_toggle(subscription_candidates, task_id=task_id, in_memory_data=data)
        review_candidates: list[dict[str, Any]] | None = None
        if pin_cli or pin_model:
            pinned, unmatched = [], sorted({f"{c.get('cli')}/{c.get('model')}" for c in subscription_candidates})
            for c in subscription_candidates:
                if pin_cli and c.get("cli") != pin_cli:
                    continue
                if pin_model and c.get("model") != pin_model:
                    continue
                pinned.append(c)
            _transition(data, "subscription_routing", "route_pin_applied",
                        f"route pinned to cli={pin_cli or '*'} model={pin_model or '*'}; Jev ranking skipped")
            if not pinned:
                repo_lock.close()
                _transition(data, "blocked", "task_blocked",
                            f"route pin matched no eligible candidate; installed options: {', '.join(unmatched) or 'none'}",
                            state="blocked", finished_at=_stamp(), candidate_count=0,
                            route_warnings=["route pin matched nothing"])
                _notify_error_if_needed(data)
                return {**data, "owner_token": owner_token}
            subscription_ranked = pinned
            review_candidates = list(subscription_candidates)
            free_candidates = []
        else:
            _transition(data, "subscription_routing", "subscription_routing_started",
                        "Jev is assessing eligible subscription routes")
            subscription_ranked = (_jev_choose(task, subscription_candidates, task_id=task_id,
                                               in_memory_data=data)
                                   if subscription_candidates else [])
        # Build a finite, API-ranked free fallback in the request's credential
        # scope, so Jev assesses every candidate before the worker starts.
        if pin_cli or pin_model:
            candidates = subscription_ranked
        elif _provider_toggles().get("opencode") is True:
            _transition(data, "fallback_routing", "fallback_routing_started",
                        "assessing the OpenRouter free fallback")
            try:
                free_candidates = _free_models()
            except Exception as catalog_error:
                if not subscription_ranked:
                    raise
                free_candidates = []
                route_warnings.append(f"OpenRouter catalog blocker: incomplete or invalid catalog ({type(catalog_error).__name__})")
            free_candidates = _filter_candidates_by_toggle(free_candidates, task_id=task_id, in_memory_data=data)
            openrouter_key = _openrouter_credential() if free_candidates else None
            if free_candidates and openrouter_key:
                free_quota_ok, free_quota_reason = _openrouter_quota_available(quota, openrouter_key)
                if free_quota_ok:
                    free_candidates = _jev_choose(task, free_candidates, one_at_a_time=True, task_id=task_id,
                                                  in_memory_data=data)
                else:
                    route_warnings.append(f"OpenRouter free fallback unavailable ({free_quota_reason})")
                    free_candidates = []
            elif free_candidates:
                route_warnings.append("OpenRouter free fallback unavailable (credential missing)")
                free_candidates = []
            else:
                route_warnings.append("OpenRouter free fallback has no eligible catalog models")
            candidates = subscription_ranked + free_candidates
        else:
            candidates = subscription_ranked
        openrouter_key = None if (pin_cli or pin_model) else locals().get("openrouter_key")
    except Exception as exc:
        repo_lock.close()
        message = (f"cli-router configuration invalid: {_safe_text(str(exc), 250)}"
                   if isinstance(exc, ConfigurationError) else
                   "ai-memory prerequisite failed; no route was assessed"
                   if exc is locals().get("memory_prerequisite_error")
                   or "ai-memory" in str(exc).lower() else
                   "OpenRouter catalog blocker: incomplete or invalid catalog"
                   if "catalog" in str(exc).lower() else
                   "mandatory quota, catalog, credential, or Jev routing check failed")
        _transition(data, "blocked", "task_blocked", message,
                    state="blocked", finished_at=_stamp(),
                    error_class=type(exc).__name__,
                    # Redacted, bounded cause so a blocked route can be diagnosed without a debugger.
                    error_detail=_safe_text(str(exc), 300))
        _notify_error_if_needed(data)
        return {**data, "owner_token": owner_token}
    if not candidates:
        repo_lock.close()
        _transition(data, "blocked", "task_blocked", "Jev found no suitable eligible route",
                    state="blocked", finished_at=_stamp(), candidate_count=0,
                    route_warnings=locals().get("route_warnings", []))
        _notify_error_if_needed(data)
        return {**data, "owner_token": owner_token}
    _transition(data, "queued", "routing_finished", "task accepted; use cli_router status to follow progress",
                state="queued", candidate_count=len(candidates), route_warnings=route_warnings)
    # The in-process worker receives private prompt data without writing it to the task cache.
    # Run in a copy of the request's context: the multiplexed gateway selects the profile through a
    # context variable, and without it the worker's Jev handoff read the root config and every
    # failover stopped at "Jev is not configured for the pinned OpenRouter model".
    worker_kwargs = {"review_candidates": review_candidates} if review_candidates is not None else None
    thread = threading.Thread(target=contextvars.copy_context().run,
                              args=(_worker, task_id, repo, task, mode, criteria, candidates, openrouter_key, repo_lock),
                              kwargs=worker_kwargs,
                              name=f"cli-router-{task_id[:8]}", daemon=True)
    with _LOCK:
        _THREADS[task_id] = thread
    try:
        thread.start()
    except Exception as exc:
        with _LOCK:
            _THREADS.pop(task_id, None)
        repo_lock.close()
        _transition(data, "blocked", "worker_start_failed", "could not start the worker thread",
                    state="blocked", finished_at=_stamp(), error_class=type(exc).__name__)
        _notify_error_if_needed(data)
        raise
    return {"task_id": task_id, "owner_token": owner_token, "state": "queued", "phase": "queued",
            "repository": str(repo), "mode": mode, "candidate_count": len(candidates),
            "route_pin": {"cli": pin_cli, "model": pin_model},
            "message": "task accepted; use cli_router status to follow progress",
            **({"branch": branch} if branch is not None else {}),
            **({"degraded": data["degraded"]} if data.get("degraded") else {})}


def _owns(data: dict[str, Any], token: Any) -> bool:
    if not isinstance(token, str) or not token:
        return False
    expected = data.get("owner_hash")
    return isinstance(expected, str) and hmac.compare_digest(
        expected, hashlib.sha256(token.encode()).hexdigest())
