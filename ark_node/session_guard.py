"""Session freshness guard for write entry points.

``agent_instruction_sync.requires_new_session_after_update`` means a session
that was started before a ruleset update must not keep performing writes with
the old instructions.  The guard stores one small record per session under
``~/.ark/sessions`` and compares the recorded index version with the version
that the caller just observed.

The module is standard-library only and never blocks reads.  It only reports
``BLOCKED_SESSION_STALE`` so callers can fail closed before any network write.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Optional

SCHEMA = "ark.session-state.v1"
CODE_SESSION_STALE = "BLOCKED_SESSION_STALE"


def _home() -> Path:
    return Path(os.environ.get("HOME") or str(Path.home())).expanduser()


def state_root() -> Path:
    return _home() / ".ark" / "sessions"


def _session_key(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:24]


def state_path(session_id: str) -> Path:
    return state_root() / f"{_session_key(session_id)}.json"


def read(session_id: str) -> Optional[dict[str, Any]]:
    text = str(session_id or "").strip()
    if not text:
        return None
    path = state_path(text)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _write(session_id: str, payload: dict[str, Any]) -> Path:
    path = state_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(f".tmp-{os.getpid()}-{int(time.time() * 1000)}")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, path)
    return path


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def resolve_key(context: Optional[dict[str, Any]] = None) -> str:
    """Resolve one session identity for both platform and local callers.

    Local sessions use ``ARK_SESSION_ID``.  Platform tasks may not have one;
    they fall back to ``ARK_RUN_ID`` and then to the stable
    ``workspace_id/agent_id`` pair, matching ``agent sync`` provenance.
    """
    ctx = context if isinstance(context, dict) else {}
    session_id = str(ctx.get("session_id") or os.environ.get("ARK_SESSION_ID") or "").strip()
    if session_id:
        return session_id
    run_id = str(ctx.get("run_id") or os.environ.get("ARK_RUN_ID") or "").strip()
    if run_id:
        return run_id
    workspace_id = str(ctx.get("workspace_id") or os.environ.get("ARK_WORKSPACE_ID") or "").strip()
    agent_id = str(ctx.get("agent_id") or os.environ.get("ARK_AGENT_ID") or "").strip()
    if workspace_id and agent_id:
        return f"{workspace_id}/{agent_id}"
    return ""


def _report(ok: bool, code: str, session_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "ok": ok,
        "code": code,
        "session_id_present": bool(str(session_id or "").strip()),
        "stale": not ok,
        **extra,
    }


def adopt(
    session_id: str,
    index_version: str,
    *,
    requires_new_session: bool,
    source: str = "agent-sync",
) -> dict[str, Any]:
    """Record that a session observed ``index_version``.

    A brand-new session is never blocked.  An existing session whose recorded
    version differs is marked stale when the catalog requires a new session;
    later write calls then fail with ``BLOCKED_SESSION_STALE``.
    """
    text = str(session_id or "").strip()
    version = str(index_version or "").strip()
    if not text:
        return _report(True, "NA-NO-SESSION", text)
    if not version:
        return _report(True, "NA-NO-INDEX-VERSION", text)
    previous = read(text)
    now = _now()
    if not previous:
        payload = {
            "schema": SCHEMA,
            "index_version": version,
            "previous_version": None,
            "stale": False,
            "stale_since": None,
            "first_seen_at": now,
            "last_seen_at": now,
            "source": source,
        }
        _write(text, payload)
        return _report(True, "SESSION_REGISTERED", text, index_version=version, stale=False)
    if str(previous.get("index_version") or "") == version:
        previous["last_seen_at"] = now
        previous["source"] = source
        _write(text, previous)
        return _report(True, "SESSION_CURRENT", text, index_version=version, stale=False)
    if requires_new_session:
        payload = {
            "schema": SCHEMA,
            "index_version": version,
            "previous_version": previous.get("index_version"),
            "stale": True,
            "stale_since": now,
            "first_seen_at": previous.get("first_seen_at") or now,
            "last_seen_at": now,
            "source": source,
        }
        _write(text, payload)
        return _report(
            False,
            CODE_SESSION_STALE,
            text,
            index_version=version,
            previous_version=previous.get("index_version"),
            detail="会话启动时的体系版本与当前 index 不一致；按 requires_new_session_after_update=true 请新开会话后继续写操作",
        )
    payload = {
        "schema": SCHEMA,
        "index_version": version,
        "previous_version": previous.get("index_version"),
        "stale": False,
        "stale_since": None,
        "first_seen_at": previous.get("first_seen_at") or now,
        "last_seen_at": now,
        "source": source,
    }
    _write(text, payload)
    return _report(True, "SESSION_ADOPTED", text, index_version=version, stale=False)


def check(session_id: str) -> dict[str, Any]:
    """Return whether this session is allowed to perform writes."""
    text = str(session_id or "").strip()
    if not text:
        return _report(True, "NA-NO-SESSION", text)
    record = read(text)
    if not record:
        return _report(True, "NA-SESSION-NOT-RECORDED", text)
    if record.get("stale"):
        return _report(
            False,
            CODE_SESSION_STALE,
            text,
            index_version=record.get("index_version"),
            previous_version=record.get("previous_version"),
            stale_since=record.get("stale_since"),
            detail="该会话在体系更新前启动；请新开会话后继续写操作",
        )
    return _report(True, "SESSION_CURRENT", text, index_version=record.get("index_version"), stale=False)
