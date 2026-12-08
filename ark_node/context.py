"""执行上下文判定：平台智能体还是本地会话。

判定必须 fail-closed：显式参数优先，其次环境变量；缺失或冲突直接阻断，
不靠 agent.md、multica CLI 是否存在、名字或模型自述判断。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from . import identity, util

SCHEMA = "ark.execution-context.v1"

PLATFORM_KEYS = ("ARK_WORKSPACE_ID", "ARK_AGENT_ID")
LOCAL_KEYS = ("ARK_SESSION_ID",)


class ContextError(RuntimeError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _env(env: dict[str, str], key: str) -> str:
    return str(env.get(key) or "").strip()


def _normalize(kind: str) -> str:
    value = str(kind or "").strip().lower().replace("-", "_")
    if value in ("platform", "platform_agent", "agent"):
        return "platform_agent"
    if value in ("local", "local_session", "session"):
        return "local_session"
    raise ContextError("BLOCKED_CONTEXT_AMBIGUOUS", f"unknown context kind: {kind}")


def _node() -> str:
    try:
        return str(identity.resolve().get("node_id") or "unknown-node")
    except Exception:
        return os.environ.get("ARK_NODE") or "unknown-node"


def detect(
    explicit: str | None = None,
    env: dict[str, str] | None = None,
    validate_platform: bool = False,
    multica_bin: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    env = dict(env if env is not None else os.environ)
    kind_env = _env(env, "ARK_CONTEXT_KIND")
    workspace_id = _env(env, "ARK_WORKSPACE_ID")
    agent_id = _env(env, "ARK_AGENT_ID")
    run_id = _env(env, "ARK_RUN_ID")
    session_id = _env(env, "ARK_SESSION_ID")

    detected_by: list[str] = []
    if explicit:
        kind = _normalize(explicit)
        detected_by.append("EXPLICIT")
    elif kind_env:
        kind = _normalize(kind_env)
        detected_by.append("ARK_CONTEXT_KIND")
    elif workspace_id or agent_id:
        if session_id:
            raise ContextError(
                "BLOCKED_CONTEXT_AMBIGUOUS",
                "workspace/agent id and session id both present",
            )
        kind = "platform_agent"
        detected_by.append("ARK_WORKSPACE_ID+ARK_AGENT_ID")
    elif session_id:
        kind = "local_session"
        detected_by.append("ARK_SESSION_ID")
    else:
        raise ContextError(
            "BLOCKED_CONTEXT_AMBIGUOUS",
            "no explicit context, no ARK_CONTEXT_KIND, no workspace/agent id, no session id",
        )

    if kind == "platform_agent":
        if not workspace_id or not agent_id:
            raise ContextError(
                "BLOCKED_CONTEXT_MISSING",
                "platform context requires ARK_WORKSPACE_ID and ARK_AGENT_ID",
            )
        if explicit and session_id and not (workspace_id and agent_id):
            raise ContextError("BLOCKED_CONTEXT_AMBIGUOUS", "platform and local signals conflict")
        if validate_platform:
            _validate_agent(multica_bin or _env(env, "ARK_MULTICA_BIN") or "multica",
                            workspace_id, agent_id, timeout)
        return {
            "schema": SCHEMA,
            "context_kind": "platform_agent",
            "platform": "multica",
            "workspace_id": workspace_id,
            "agent_id": agent_id,
            "run_id": run_id or None,
            "session_id": None,
            "node": _node(),
            "runtime": _env(env, "ARK_RUNTIME") or None,
            "detected_by": detected_by,
            "detected_at": util.now_display(),
        }

    if workspace_id or agent_id:
        raise ContextError(
            "BLOCKED_CONTEXT_AMBIGUOUS",
            "local context but workspace/agent id present",
        )
    if not session_id:
        raise ContextError(
            "BLOCKED_CONTEXT_MISSING",
            "local context requires ARK_SESSION_ID",
        )
    return {
        "schema": SCHEMA,
        "context_kind": "local_session",
        "platform": None,
        "workspace_id": None,
        "agent_id": None,
        "run_id": None,
        "session_id": session_id,
        "node": _node(),
        "runtime": _env(env, "ARK_RUNTIME") or None,
        "detected_by": detected_by,
        "detected_at": util.now_display(),
    }


def _validate_agent(multica_bin: str, workspace_id: str, agent_id: str, timeout: float) -> None:
    result = subprocess.run(
        [multica_bin, "--workspace-id", workspace_id, "agent", "get", agent_id, "--output", "json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if result.returncode != 0:
        raise ContextError(
            "BLOCKED_CONTEXT_MISMATCH",
            f"multica agent get failed: {(result.stderr or result.stdout).strip()[:200]}",
        )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ContextError("BLOCKED_CONTEXT_MISMATCH", "multica agent get returned invalid JSON") from exc
    agent = payload.get("agent", payload) if isinstance(payload, dict) else payload
    if not isinstance(agent, dict) or str(agent.get("id") or "") != agent_id:
        raise ContextError("BLOCKED_CONTEXT_MISMATCH", "multica agent id mismatch")


def write_context(path: Path, context: dict[str, Any]) -> None:
    util.atomic_write_json(path, context, 0o600)


def run(args: argparse.Namespace) -> int:
    if getattr(args, "context_command", "detect") != "detect":
        util.info("unsupported context command")
        return util.EXIT_USAGE
    try:
        context = detect(
            explicit=args.context,
            validate_platform=args.validate_platform,
            multica_bin=args.multica_bin,
            timeout=args.timeout,
        )
    except ContextError as exc:
        util.emit({"ok": False, "code": exc.code, "detail": exc.detail})
        return util.EXIT_FAIL
    if args.out:
        write_context(Path(args.out).expanduser(), context)
    util.emit({"ok": True, **context})
    return util.EXIT_OK