"""Bounded Pi invocations for the Milestone 2 analysis worker.

Design: /specs/professional-knowledge-agent/11-milestone2-environment-and-design.md
sections 3, 5 and 9.

Python owns the process, the files and the verdict:

- Pi runs with ``--no-tools``, so it has no filesystem access. Task inputs
  are inlined into the prompt by Python; the only channel back is the stdout
  NDJSON stream, which Python writes to the task's ``stdout.log``.
- The process exit code is NOT the verdict in JSON mode: pi exits 0 even
  when the model call fails after internal retries (verified, design 1.7).
  Success and failure are classified from the event stream.
- The only network calls are to the configured local inference endpoint
  (chat completion via pi, and a ``GET /v1/models`` identity probe).
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import signal
import subprocess
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .config import Config, ConfigError

#: Fixed, verified flag set for a bounded, stateless, tool-less one-shot
#: (design doc 11, section 3; all flags verified against pi 1.9.0).
BASE_FLAGS: list[str] = [
    "-p",
    "--mode", "json",
    "--no-session",
    "--no-tools",
    "--offline",
    "--no-context-files",
    "--no-extensions",
    "--no-mcp",
    "--no-skills",
    "--no-prompt-templates",
]

#: Grace period between SIGTERM and SIGKILL when the watchdog fires.
KILL_GRACE_SECONDS = 10

_PI_VERSION: str | None = None


@dataclass
class WorkerResult:
    """Outcome of one pi invocation (one attempt)."""

    status: str  # "succeeded" | "failed"
    category: str  # "ok" | "timeout" | "model_error" | "invocation"
    answer: str = ""
    usage: dict = field(default_factory=dict)
    thinking: bool = False
    stop_reason: Optional[str] = None
    provider: Optional[str] = None
    model_requested: Optional[str] = None
    exit_code: Optional[int] = None
    error: Optional[str] = None
    duration_ms: int = 0
    events: int = 0

    @property
    def ok(self) -> bool:
        return self.status == "succeeded"


def effective_endpoint(cfg: Config) -> str:
    """Base URL of the local inference endpoint (design 11, 4.4).

    The environment variable named by ``pi.endpoint_env`` (if set) wins over
    the literal ``pi.endpoint``; dev and production therefore differ by
    environment, not by configuration fork.
    """
    pi = cfg.raw["pi"]
    env_name = pi.get("endpoint_env")
    if env_name:
        value = os.environ.get(env_name)
        if value:
            return value.strip().rstrip("/")
    return pi["endpoint"].strip().rstrip("/")


def _resolve_inside_root(cfg: Config, value: str) -> Path:
    p = Path(value)
    if not p.is_absolute():
        p = cfg.root / p
    p = p.resolve()
    try:
        p.relative_to(cfg.root)
    except ValueError as exc:
        raise ConfigError(
            f"pi.agent_overlay resolves outside the project root: {p}"
        ) from exc
    return p


def agent_overlay(cfg: Config) -> Path:
    """Materialize the per-run agent-dir overlay (design 11, 4.4).

    Copies the shared Pi ``models.json`` with only ``baseUrl`` rewritten to
    the effective endpoint, plus ``settings.json``, into the overlay dir.
    Returns the shared directory itself when it holds no ``models.json``
    (nothing to patch).
    """
    shared = Path(cfg.raw["pi"]["agent_dir"])
    models_src = shared / "models.json"
    if not models_src.is_file():
        return shared
    endpoint = effective_endpoint(cfg)
    try:
        models = json.loads(models_src.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read shared Pi models config {models_src}: {exc}") from exc
    for provider in (models.get("providers") or {}).values():
        base = provider.get("baseUrl")
        if isinstance(base, str) and base.rstrip("/") != endpoint:
            provider["baseUrl"] = endpoint
    overlay_dir = _resolve_inside_root(cfg, cfg.raw["pi"]["agent_overlay"])
    overlay_dir.mkdir(parents=True, exist_ok=True)
    (overlay_dir / "models.json").write_text(
        json.dumps(models, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    settings_src = shared / "settings.json"
    if settings_src.is_file():
        shutil.copyfile(settings_src, overlay_dir / "settings.json")
    return overlay_dir


def default_model_id(agent_dir: Path) -> str | None:
    """The pi default model from settings.json as 'provider/id', if set."""
    settings = Path(agent_dir) / "settings.json"
    if not settings.is_file():
        return None
    try:
        data = json.loads(settings.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    model = data.get("defaultModel")
    provider = data.get("defaultProvider")
    if not model:
        return None
    return f"{provider}/{model}" if provider else model


def resolve_model(cfg: Config, agent_dir: Path, instruct: bool = False) -> str | None:
    """Model ID passed via --model (design 11, 3).

    ``pi.model: null`` falls back to the settings default; cheap tasks
    request the ``-instruct`` variant, which forces non-thinking sampling
    at request level (ctxpact not required).
    """
    model = cfg.raw["pi"]["model"]
    if model is None:
        model = default_model_id(agent_dir)
    if model is None:
        return None
    if instruct:
        model = model + cfg.raw["pi"]["instruct_model_suffix"]
    return model


def probe_served_model(endpoint: str, timeout: float = 10.0) -> str | None:
    """``GET {endpoint}/models`` — the model the server actually serves.

    Returns None when the endpoint is unreachable; identity logging degrades
    gracefully (the operator loads models manually).
    """
    url = endpoint + "/models"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001 - probe must never fail the run
        return None
    ids = sorted({m.get("id") for m in data.get("data", []) if isinstance(m, dict) and m.get("id")})
    return ", ".join(ids) if ids else None


def pi_version(executable: str) -> str:
    global _PI_VERSION
    if _PI_VERSION is not None:
        return _PI_VERSION
    try:
        out = subprocess.run(
            [executable, "--version"], capture_output=True, timeout=15, check=False
        )
        text = (out.stdout or b"").decode(errors="replace").strip()
        _PI_VERSION = text.splitlines()[0] if text else "unknown"
    except (OSError, subprocess.SubprocessError):
        _PI_VERSION = "unknown"
    return _PI_VERSION


def extract_answer(message: dict) -> str:
    """Answer text of an assistant message: its text blocks, in order."""
    parts = []
    for block in message.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text", ""))
    return "".join(parts)


def _has_thinking(message: dict) -> bool:
    return any(
        isinstance(b, dict) and b.get("type") == "thinking"
        for b in message.get("content") or []
    )


def _apply_event(state: dict, obj: dict) -> None:
    etype = obj.get("type")
    if etype == "session":
        state["session"] = True
    elif etype == "message_end":
        message = obj.get("message")
        if isinstance(message, dict) and message.get("role") == "assistant":
            state["assistant"] = message  # keep the last assistant message
    elif etype == "auto_retry_end":
        if obj.get("success") is False:
            state["retry_failed"] = str(obj.get("finalError") or "model error")
    elif etype == "agent_settled":
        if obj.get("aborted"):
            state["settled_aborted"] = True


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=KILL_GRACE_SECONDS)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _tail(path: Path, limit: int = 500) -> str:
    try:
        data = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return data[-limit:].strip()


def invoke_pi(
    cfg: Config,
    task_dir: Path,
    *,
    system_prompt: str,
    user_prompt: str,
    model_id: str | None,
    overlay_dir: Path,
    timeout_s: float,
    executable: str | None = None,
) -> WorkerResult:
    """Run one bounded pi invocation and stream its output to the task dir.

    Writes ``stdout.log`` (raw NDJSON) and ``stderr.log`` while running.
    Never raises for model-level problems: those are classified into
    ``WorkerResult`` (design 11, 5.4).
    """
    exe = executable or cfg.raw["pi"]["executable"]
    argv = [
        exe,
        *BASE_FLAGS,
        "--agent-dir", str(overlay_dir),
        "--system-prompt", system_prompt,
    ]
    if model_id:
        argv += ["--model", model_id]
    argv.append(user_prompt)

    task_dir = Path(task_dir)
    task_dir.mkdir(parents=True, exist_ok=True)
    stdout_log = task_dir / "stdout.log"
    stderr_log = task_dir / "stderr.log"

    env = dict(os.environ)
    env["PI_OFFLINE"] = "1"

    start = time.monotonic()
    state: dict[str, Any] = {
        "session": False,
        "assistant": None,
        "retry_failed": None,
        "settled_aborted": False,
        "events": 0,
    }

    def _result(category: str, error: str | None, exit_code: int | None,
                extra: dict | None = None) -> WorkerResult:
        duration_ms = int((time.monotonic() - start) * 1000)
        fields: dict[str, Any] = {
            "status": "succeeded" if category == "ok" else "failed",
            "category": category,
            "exit_code": exit_code,
            "error": error,
            "duration_ms": duration_ms,
            "events": state["events"],
            "model_requested": model_id,
        }
        if extra:
            fields.update(extra)
        return WorkerResult(**fields)

    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
    except OSError as exc:
        return _result("invocation", f"spawn failed: {exc}", None)

    out_q: "queue.Queue" = queue.Queue()
    EOF = object()

    def pump_stdout(fh) -> None:
        for line in iter(fh.readline, b""):
            out_q.put(line)
        out_q.put(EOF)

    def pump_stderr(fh, dst) -> None:
        for line in iter(fh.readline, b""):
            dst.write(line)
        dst.flush()

    timed_out = False
    exit_code: int | None = None
    try:
        with open(stdout_log, "wb") as sf, open(stderr_log, "wb") as ef:
            threads = [
                threading.Thread(target=pump_stdout, args=(proc.stdout,), daemon=True),
                threading.Thread(target=pump_stderr, args=(proc.stderr, ef), daemon=True),
            ]
            for t in threads:
                t.start()

            deadline = start + timeout_s
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    item = out_q.get(timeout=min(remaining, 0.2))
                except queue.Empty:
                    continue
                if item is EOF:
                    break
                sf.write(item)
                sf.flush()
                stripped = item.decode("utf-8", errors="replace").strip()
                if not stripped.startswith("{"):
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                state["events"] += 1
                _apply_event(state, obj)

            if timed_out:
                _kill_group(proc)
            exit_code = proc.wait()
            for t in threads:
                t.join(timeout=5)
    finally:
        try:
            proc.stdout.close()
        except OSError:
            pass
        try:
            proc.stderr.close()
        except OSError:
            pass

    if timed_out:
        return _result(
            "timeout",
            f"watchdog timeout after {timeout_s:g}s (process group killed)",
            exit_code,
        )
    if exit_code != 0:
        return _result(
            "invocation",
            f"pi exit code {exit_code}: {_tail(stderr_log) or 'no stderr'}",
            exit_code,
        )
    if not state["session"]:
        return _result(
            "invocation",
            f"no session header in event stream: {_tail(stderr_log) or 'no stderr'}",
            exit_code,
        )
    if state["retry_failed"]:
        return _result(
            "model_error",
            f"model call failed after internal retries: {state['retry_failed']}",
            exit_code,
        )
    if state["settled_aborted"]:
        return _result("model_error", "agent run aborted", exit_code)

    assistant = state["assistant"]
    if assistant is not None:
        answer = extract_answer(assistant)
        if answer.strip():
            usage = assistant.get("usage") or {}
            return _result(
                "ok",
                None,
                exit_code,
                {
                    "answer": answer,
                    "usage": {
                        k: usage[k]
                        for k in ("input", "output", "totalTokens")
                        if usage.get(k) is not None
                    },
                    "thinking": _has_thinking(assistant),
                    "stop_reason": assistant.get("stopReason"),
                    "provider": assistant.get("provider"),
                    "model_requested": assistant.get("model") or model_id,
                },
            )
    return _result("model_error", "no assistant answer in event stream", exit_code)
