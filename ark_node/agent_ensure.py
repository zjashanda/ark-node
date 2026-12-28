"""智能体接入 ensure：平台 Agent 或本地会话的幂等 onboarding。

默认只读（dry-run）；平台写入必须显式 ``--apply``，创建缺失 Agent 还必须
额外 ``--create``。ensure 契约来自 ``index['agent_instruction_sync']['ensure']``，
缺失即 fail-closed，绝不使用隐式默认规则。

复用 ``agent_sync`` 的索引/分层加载、说明与描述渲染、仓库门禁、回执写入和
Multica JSON API 更新能力；本模块只补充“查找/创建/校验/裁定”这一层编排。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from . import agent_sync, context as context_mod, netcheck, runtime as runtime_mod, session_guard, util, workspace_sync

SCHEMA_RECEIPT = "ark.agent-onboarding.v1"
CORE_MARKERS = ("TIER1", "ARK_RULES", "L2_BASE", "L3_SYSTEM")
DEFAULT_INDEX = agent_sync.DEFAULT_INDEX

EXTRA_MESSAGES_ZH = {
    "BLOCKED_ENSURE_CONTRACT_MISSING": "索引缺少合法的 agent ensure 契约，未执行任何写入。",
    "BLOCKED_AGENT_NOT_FOUND": "目标平台智能体不存在，且未授权创建。",
    "BLOCKED_APPROVAL_REQUIRED": "创建缺失智能体需要显式 --create 与 --apply 授权。",
    "BLOCKED_AGENT_STANDARD": "说明缺少 TIER1/ARK_RULES/L2_BASE/L3_SYSTEM 标记或描述缺版本，拒绝完成。",
    "BLOCKED_AGENT_SYNC": "ruleset 或 L2/L3 层内容与索引层不一致，拒绝完成。",
    "BLOCKED_AGENT_READBACK": "写入后回读的说明或描述与目标不一致，接入未完成。",
    "BLOCKED_RUNTIME_MISMATCH": "智能体缺少或 runtime 绑定不符，接入未完成。",
    "BLOCKED_RUNTIME_UNAVAILABLE": "统一运行时不可用或未通过检查，接入未完成。",
    "BLOCKED_STALE_REPO": "工作区仓库未与 index pin 对齐，或仓库门禁未执行，接入未完成。",
    "BLOCKED_CAPABILITY_UNAVAILABLE": "8090/8091 能力握手未通过，接入未完成。",
    "BLOCKED_SERVICE_UNREACHABLE": "8090/8091 在当前网段不可达，接入未完成。",
    "BLOCKED_NETWORK_NOT_TRUSTED": "当前网段不在受信 LAN 列表内，接入未完成。",
    "BLOCKED_WORKSPACE_SYNC": "OSS 工作区同步失败，接入未完成。",
    "FAILED_PLATFORM_CREATE": "平台创建智能体失败，未继续写入说明。",
}


def error_message_zh(code: str) -> str:
    return EXTRA_MESSAGES_ZH.get(str(code), agent_sync.error_message_zh(str(code)))


class EnsureError(RuntimeError):
    def __init__(
        self,
        code: str,
        detail: str,
        *,
        stage: str = "ensure",
        target: str | None = None,
        expected: Any = None,
        actual: Any = None,
    ) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.stage = stage
        self.target = target
        self.expected = expected
        self.actual = actual

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message_zh": error_message_zh(self.code),
            "stage": self.stage,
            "target": self.target,
            "expected": self.expected,
            "actual": self.actual,
            "detail": self.detail,
        }


def _arg(args: argparse.Namespace, name: str) -> str:
    value = getattr(args, name, None)
    return str(value).strip() if value is not None else ""


def _env_from_args(args: argparse.Namespace) -> dict[str, str]:
    env = dict(os.environ)
    for env_key, attr in (
        ("ARK_WORKSPACE_ID", "workspace_id"),
        ("ARK_AGENT_ID", "agent_id"),
        ("ARK_RUN_ID", "run_id"),
        ("ARK_SESSION_ID", "session_id"),
    ):
        value = _arg(args, attr)
        if value:
            env[env_key] = value
    return env


def resolve_context(args: argparse.Namespace) -> dict[str, Any]:
    """把 CLI/env 解析为 platform_agent 或 local_session，冲突即阻断。"""
    env = _env_from_args(args)
    requested = getattr(args, "context", None)
    workspace_id = _arg(args, "workspace_id") or str(env.get("ARK_WORKSPACE_ID") or "")
    agent_id = _arg(args, "agent_id") or str(env.get("ARK_AGENT_ID") or "")
    agent_name = _arg(args, "agent_name")
    session_id = _arg(args, "session_id") or str(env.get("ARK_SESSION_ID") or "")

    local_only = requested == "local" or (
        requested is None and session_id and not (workspace_id or agent_id or agent_name)
    )
    if local_only:
        session = context_mod.require_local(env=env, session_id=session_id)
        return {
            "context_kind": "local_session",
            "workspace_id": None,
            "agent_id": None,
            "agent_name": None,
            "run_id": None,
            "session_id": session,
        }
    if session_id:
        raise context_mod.ContextError(
            "BLOCKED_CONTEXT_AMBIGUOUS",
            "platform ensure cannot include a session id; platform and local are exclusive",
        )
    if agent_id:
        return context_mod.detect(explicit="platform", env=env)
    if not workspace_id:
        raise context_mod.ContextError(
            "BLOCKED_CONTEXT_MISSING", "platform ensure requires --workspace-id"
        )
    if not agent_name:
        raise context_mod.ContextError(
            "BLOCKED_CONTEXT_MISSING", "platform ensure requires --agent-id or --agent-name"
        )
    return {
        "context_kind": "platform_agent",
        "workspace_id": workspace_id,
        "agent_id": None,
        "agent_name": agent_name,
        "run_id": str(env.get("ARK_RUN_ID") or "") or None,
        "session_id": None,
    }


def load_contract(index: dict[str, Any]) -> dict[str, Any]:
    """读取并校验 index 的 ensure 机器契约；缺失即 fail-closed。"""
    sync = index.get("agent_instruction_sync")
    if not isinstance(sync, dict):
        raise EnsureError(
            "BLOCKED_ENSURE_CONTRACT_MISSING",
            "index.agent_instruction_sync is missing",
            stage="contract",
        )
    ensure = sync.get("ensure")
    if not isinstance(ensure, dict):
        raise EnsureError(
            "BLOCKED_ENSURE_CONTRACT_MISSING",
            "index.agent_instruction_sync.ensure is missing",
            stage="contract",
        )
    markers = ensure.get("required_markers")
    declared = {str(item) for item in markers} if isinstance(markers, list) else set()
    if not set(CORE_MARKERS).issubset(declared):
        raise EnsureError(
            "BLOCKED_ENSURE_CONTRACT_MISSING",
            "ensure.required_markers must include " + "/".join(CORE_MARKERS),
            stage="contract",
            expected=list(CORE_MARKERS),
            actual=sorted(declared),
        )
    receipt_schema = str(ensure.get("receipt_schema") or SCHEMA_RECEIPT)
    if receipt_schema != SCHEMA_RECEIPT:
        raise EnsureError(
            "BLOCKED_ENSURE_CONTRACT_MISSING",
            f"unsupported ensure.receipt_schema: {receipt_schema}",
            stage="contract",
            expected=SCHEMA_RECEIPT,
        )
    return {
        "sync": sync,
        "required_markers": [str(item) for item in markers],
        "require_runtime": ensure.get("require_runtime", True) is not False,
        "role_policies": ensure.get("role_policies") if isinstance(ensure.get("role_policies"), dict) else {},
        "service_capabilities": ensure.get("service_capabilities") if isinstance(ensure.get("service_capabilities"), dict) else {},
    }


def _has_marker(text: str, marker: str) -> bool:
    return re.search(rf"<!--\s*{re.escape(marker)}:BEGIN\s*-->", text) is not None


def _block_body(text: str, marker: str) -> str | None:
    pattern = re.compile(
        rf"<!--\s*{re.escape(marker)}:BEGIN\s*-->.*?<!--\s*{re.escape(marker)}:END\s*-->",
        re.DOTALL,
    )
    match = pattern.search(text)
    if not match:
        return None
    inner = match.group(0).split("-->", 1)[1].rsplit("<!--", 1)[0]
    return inner.strip()


def validate_instructions(
    text: str,
    *,
    version: str,
    layers: dict[str, Any],
    required_markers: tuple[str, ...] | list[str],
) -> dict[str, Any]:
    """校验 TIER1/ARK_RULES/L2_BASE/L3_SYSTEM 与 ruleset/层 SHA。"""
    missing = [m for m in required_markers if not _has_marker(text, m)]
    ruleset, _ = agent_sync.parse_ruleset(_block_body(text, "ARK_RULES"))
    l2_body = _block_body(text, "L2_BASE")
    l3_body = _block_body(text, "L3_SYSTEM")
    l2_match = (
        l2_body is not None
        and agent_sync.sha256_text(l2_body)
        == agent_sync.sha256_text(str(layers["l2"]).strip())
    )
    l3_match = (
        l3_body is not None
        and agent_sync.sha256_text(l3_body)
        == agent_sync.sha256_text(str(layers["l3"]).strip())
    )
    ruleset_ok = ruleset == version
    return {
        "ok": not missing and ruleset_ok and l2_match and l3_match,
        "missing_markers": missing,
        "ruleset": ruleset,
        "ruleset_ok": ruleset_ok,
        "l2_sha_match": l2_match,
        "l3_sha_match": l3_match,
    }


def _validation_error(validation: dict[str, Any], *, stage: str) -> EnsureError:
    missing = validation.get("missing_markers") or []
    if missing:
        return EnsureError(
            "BLOCKED_AGENT_STANDARD",
            "missing markers: " + ", ".join(missing),
            stage=stage,
            expected=list(CORE_MARKERS),
            actual=missing,
        )
    code = "BLOCKED_AGENT_READBACK" if stage == "readback" else "BLOCKED_AGENT_SYNC"
    return EnsureError(
        code,
        "ruleset/layer validation failed: "
        f"ruleset_ok={validation.get('ruleset_ok')} "
        f"l2={validation.get('l2_sha_match')} l3={validation.get('l3_sha_match')}",
        stage=stage,
    )


def _description_has_version(description: str, version: str) -> bool:
    ruleset = agent_sync.DESCRIPTION_RULESET_RE.search(description)
    index = agent_sync.DESCRIPTION_INDEX_RE.search(description)
    return bool(
        ruleset
        and ruleset.group(1) == version
        and index
        and index.group(1) == version
    )


def _agent_runtime(agent: dict[str, Any]) -> str:
    for key in ("runtime_id", "runtime", "runtimeId"):
        value = agent.get(key)
        if value:
            return str(value)
    return ""


def _role_policy(args: argparse.Namespace, contract: dict[str, Any], agent: dict[str, Any] | None = None) -> dict[str, Any]:
    role = _arg(args, "role") or str((agent or {}).get("role") or "jinyiwei")
    policy = contract.get("role_policies", {}).get(role)
    if not isinstance(policy, dict):
        raise EnsureError("BLOCKED_AGENT_STANDARD", f"role policy missing: {role}", stage="contract", target=role)
    return {"role": role, **policy}


def _apply_role_gate(args: argparse.Namespace, index: dict[str, Any], contract: dict[str, Any], agent: dict[str, Any] | None = None) -> dict[str, Any]:
    policy = _role_policy(args, contract, agent)
    return policy


def _configure_repo_args(args: argparse.Namespace, policy: dict[str, Any]) -> None:
    required = policy.get("required_repos") or []
    if required:
        setattr(args, "required_repos", ",".join(str(item) for item in required))


def _gate_for_policy(args: argparse.Namespace, index: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    if not policy.get("repo_gate_required"):
        return {"scope": "NA-ROLE-NOT-REQUIRES-REPOS", "repos": {}, "blockers": []}
    return agent_sync.platform_repo_gate(args, index)


def _assert_repo_gate(args: argparse.Namespace, policy: dict[str, Any], gate: dict[str, Any]) -> None:
    if not policy.get("repo_gate_required"):
        return
    if getattr(args, "skip_repos", False):
        raise EnsureError(
            "BLOCKED_STALE_REPO",
            "formal onboarding cannot use --skip-repos; use it only for offline diagnostics",
            stage="repo_gate",
        )
    scope = str(gate.get("scope") or "")
    if scope in ("", "NA-REPO-NOT-APPLICABLE"):
        raise EnsureError(
            "BLOCKED_STALE_REPO",
            "repo gate was not evaluated; pass --repos-root or let ensure resolve the workspace",
            stage="repo_gate",
            target=scope or None,
        )
    blockers = gate.get("blockers") or []
    if blockers:
        detail = "; ".join(
            ": ".join(
                part for part in (
                    str(item.get("code") or "").strip(),
                    str(item.get("detail") or "").strip(),
                ) if part
            ) or str(item)
            for item in blockers
            if isinstance(item, dict) or item
        )
        raise EnsureError(
            "BLOCKED_STALE_REPO",
            "repo gate blockers: " + (detail or "unknown"),
            stage="repo_gate",
            actual=blockers,
        )


def _assert_capabilities(policy: dict[str, Any], capabilities: dict[str, Any]) -> None:
    if not policy.get("service_capabilities_required"):
        return
    status = str((capabilities or {}).get("status") or "")
    if not status or status.startswith("NA-"):
        raise EnsureError(
            "BLOCKED_CAPABILITY_UNAVAILABLE",
            "service capabilities not verified: " + (status or "NA-NOT-PROBED"),
            stage="capability",
        )


def _runtime_check_ok(payload: dict[str, Any]) -> bool:
    return bool(
        payload.get("ok") is True
        and str(payload.get("import_checks") or "") == "OK"
        and str(payload.get("pip_check") or "") == "OK"
    )


def _runtime_launcher(args: argparse.Namespace) -> Path:
    raw_root = _arg(args, "repos_root")
    repos_root = Path(raw_root).expanduser() if raw_root else (util.workspace_root() / "repos")
    node = repos_root / "ark-node"
    if os.name == "nt":
        return node / "bin" / "ark-python.ps1"
    return node / "bin" / "ark-python.sh"


def _record_runtime_check(
    args: argparse.Namespace,
    ctx: dict[str, Any],
    policy: dict[str, Any],
) -> dict[str, Any]:
    """Record the real unified-runtime check, not just the index lock.

    The bootstrap writes its verified ``ark-python --check`` JSON and passes
    it in.  Direct callers without that handoff run the same fixed entrypoint
    themselves.  Either way the receipt must carry ok/import/pip evidence.
    """
    if not policy.get("runtime_required"):
        result = {"status": "NA-ROLE-NOT-REQUIRES-RUNTIME"}
        setattr(args, "_runtime_check", result)
        return result

    if getattr(args, "apply", False) is not True:
        result = {"status": "NA-DRY-RUN"}
        setattr(args, "_runtime_check", result)
        return result

    receipt_path = _arg(args, "runtime_check_receipt")
    if receipt_path:
        try:
            payload = json.loads(Path(receipt_path).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise EnsureError(
                "BLOCKED_RUNTIME_UNAVAILABLE",
                f"runtime check receipt unreadable: {receipt_path}: {type(exc).__name__}",
                stage="runtime",
                target=str(receipt_path),
            ) from exc
        if not isinstance(payload, dict) or not _runtime_check_ok(payload):
            raise EnsureError(
                "BLOCKED_RUNTIME_UNAVAILABLE",
                "runtime check receipt did not pass ok/import_checks/pip_check",
                stage="runtime",
                target=str(receipt_path),
                actual=payload if isinstance(payload, dict) else None,
            )
        result = dict(payload)
        result["status"] = "PASS"
        setattr(args, "_runtime_check", result)
        return result

    launcher = _runtime_launcher(args)
    if not launcher.is_file():
        raise EnsureError(
            "BLOCKED_RUNTIME_UNAVAILABLE",
            f"unified runtime entrypoint missing: {launcher}",
            stage="runtime",
            target=str(launcher),
        )
    if os.name == "nt":
        command = [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(launcher), "--check",
        ]
    else:
        command = [str(launcher), "--check"]
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=float(getattr(args, "timeout", 20.0)) + 120.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EnsureError(
            "BLOCKED_RUNTIME_UNAVAILABLE",
            f"unified runtime check failed to start: {type(exc).__name__}",
            stage="runtime",
            target=str(launcher),
        ) from exc
    payload: dict[str, Any] = {}
    match = re.search(r"\{.*\}", proc.stdout, re.S)
    if match:
        try:
            payload = json.loads(match.group(0))
        except ValueError:
            payload = {}
    if proc.returncode != 0 or not isinstance(payload, dict) or not _runtime_check_ok(payload):
        raise EnsureError(
            "BLOCKED_RUNTIME_UNAVAILABLE",
            "unified runtime check did not return ok/import_checks=OK/pip_check=OK",
            stage="runtime",
            target=str(launcher),
            actual=(payload or {"exit": proc.returncode, "stderr": (proc.stderr or "")[-300:]}),
        )
    result = dict(payload)
    result["status"] = "PASS"
    setattr(args, "_runtime_check", result)
    return result


def _prepare_onboarding(
    args: argparse.Namespace,
    ctx: dict[str, Any],
    index: dict[str, Any],
    contract: dict[str, Any],
    agent: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    policy = _apply_role_gate(args, index, contract, agent)
    _configure_repo_args(args, policy)
    _sync_workspace(args, policy)
    gate = _gate_for_policy(args, index, policy)
    _assert_repo_gate(args, policy, gate)
    if policy.get("service_capabilities_required"):
        capabilities = check_service_capabilities(args, contract)
    else:
        capabilities = {"status": "NA-ROLE-NOT-REQUIRES-CAPABILITIES"}
    _assert_capabilities(policy, capabilities)
    _record_runtime_check(args, ctx, policy)
    return policy, gate, capabilities


def _sync_workspace(args: argparse.Namespace, policy: dict[str, Any]) -> dict[str, Any]:
    """接入时把节点工作区仓库恢复为 OSS 最新包。"""
    if not policy.get("repo_gate_required"):
        report = {"schema": "ark.workspace-sync.v1", "status": "NA-ROLE-NOT-REQUIRES-REPOS", "ok": None, "repos": {}}
        setattr(args, "_workspace_sync_report", report)
        return report
    if getattr(args, "skip_workspace_sync", False):
        report = {"schema": "ark.workspace-sync.v1", "status": "SKIPPED_BY_FLAG", "ok": None, "repos": {}}
        setattr(args, "_workspace_sync_report", report)
        return report
    raw_names = policy.get("required_repos") or getattr(args, "required_repos", "") or "ark-node,lstest,burner,usb-tree"
    names = raw_names.split(",") if isinstance(raw_names, str) else list(raw_names)
    raw_root = _arg(args, "repos_root")
    repos_root = Path(raw_root).expanduser().resolve() if raw_root else (util.workspace_root() / "repos").resolve()
    setattr(args, "repos_root", str(repos_root))
    report = workspace_sync.sync_many(
        [str(name) for name in names],
        repos_root=repos_root,
        timeout=float(getattr(args, "workspace_sync_timeout", 180.0)),
        apply=bool(getattr(args, "apply", False)),
    )
    report["status"] = "PASS" if report.get("ok") else "BLOCKED"
    setattr(args, "_workspace_sync_report", report)
    if getattr(args, "apply", False) and not report.get("ok"):
        raise EnsureError(
            "BLOCKED_WORKSPACE_SYNC",
            "OSS 工作区同步未通过：" + str(report.get("code") or "BLOCKED_WORKSPACE_SYNC"),
            stage="workspace_sync",
            target=str(repos_root),
        )
    return report


def _capability_get(url: str, expected_protocol: str, timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        # Capability endpoints are public.  A 401/403 here means the service
        # rejected the source network, not that the caller forgot a token.
        code = "BLOCKED_NETWORK_NOT_TRUSTED" if exc.code in (401, 403) else "BLOCKED_CAPABILITY_UNAVAILABLE"
        raise EnsureError(
            code,
            f"capability request rejected: {url}: HTTP {exc.code}",
            stage="capability",
            target=url,
            actual=exc.code,
        ) from exc
    except (urllib.error.URLError, TimeoutError, ConnectionError, socket.timeout, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise EnsureError(
            "BLOCKED_SERVICE_UNREACHABLE",
            f"capability endpoint unreachable: {url}: {type(exc).__name__}: {reason}",
            stage="capability",
            target=url,
        ) from exc
    except (ValueError, UnicodeDecodeError) as exc:
        raise EnsureError(
            "BLOCKED_CAPABILITY_UNAVAILABLE",
            f"capability payload is not valid JSON: {url}: {type(exc).__name__}",
            stage="capability",
            target=url,
        ) from exc
    if not isinstance(payload, dict):
        raise EnsureError("BLOCKED_CAPABILITY_UNAVAILABLE", "capability payload is not an object", stage="capability", target=url)
    actual = str(payload.get("knowledge_upload_protocol") or payload.get("protocol_version") or "")
    if not actual:
        raise EnsureError(
            "BLOCKED_CAPABILITY_UNAVAILABLE",
            f"capability payload has no protocol declaration: {url}",
            stage="capability", target=url, expected=expected_protocol,
        )
    if actual != expected_protocol:
        raise EnsureError(
            "BLOCKED_CAPABILITY_UNAVAILABLE",
            f"protocol mismatch: expected={expected_protocol} actual={actual}",
            stage="capability", target=url, expected=expected_protocol, actual=actual,
        )
    return payload


def check_service_capabilities(args: argparse.Namespace, contract: dict[str, Any]) -> dict[str, Any]:
    spec = contract.get("service_capabilities") or {}
    required = str(spec.get("required_protocol") or "2.0.0")
    storage = _arg(args, "storage_url") or os.environ.get("ARK_STORAGE_URL", "") or netcheck.DEFAULT_STORAGE
    knowledge = _arg(args, "knowledge_url") or os.environ.get("ARK_KNOWLEDGE_URL", "") or netcheck.DEFAULT_KNOWLEDGE
    return {
        "status": "PASS",
        "required_protocol": required,
        "storage": _capability_get(storage.rstrip("/") + str(spec.get("storage_path") or "/storage/v1/capabilities"), required, args.timeout),
        "knowledge": _capability_get(knowledge.rstrip("/") + str(spec.get("knowledge_path") or "/v1/capabilities"), required, args.timeout),
    }


def _agent_list_run(
    bin_path: str, workspace_id: str, timeout: float, retries: int
) -> list[dict[str, Any]]:
    command = [bin_path, "--workspace-id", workspace_id, "agent", "list", "--output", "json"]

    def call() -> list[dict[str, Any]]:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[:300]
            raise agent_sync.SyncError(
                "FAILED_PLATFORM_GET",
                detail,
                stage="platform_read",
                retryable=agent_sync._transient(detail),
            )
        payload = json.loads(result.stdout or "null")
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        if isinstance(payload, dict):
            for key in ("agents", "items", "data"):
                value = payload.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
        raise agent_sync.SyncError(
            "FAILED_PLATFORM_GET", "agent list payload invalid", stage="platform_read"
        )

    return agent_sync._retry(call, retries, f"multica agent list {workspace_id}")


def find_agent(
    args: argparse.Namespace, workspace_id: str, agent_id: str, agent_name: str
) -> dict[str, Any] | None:
    for agent in _agent_list_run(args.multica_bin, workspace_id, args.timeout, args.retries):
        if agent.get("archived_at"):
            continue
        if agent_id and str(agent.get("id") or "") == agent_id:
            return agent
        if agent_name and str(agent.get("name") or "") == agent_name:
            return agent
    return None


def create_agent(
    args: argparse.Namespace,
    workspace_id: str,
    name: str,
    runtime_id: str,
    short_description: str,
) -> dict[str, Any]:
    """只用短字段创建，避免 Windows argv 过长；完整说明稍后走 JSON API。"""
    command = [
        args.multica_bin,
        "--workspace-id",
        workspace_id,
        "agent",
        "create",
        "--name",
        name,
        "--description",
        short_description,
        "--output",
        "json",
    ]
    if runtime_id:
        command += ["--runtime-id", runtime_id]

    def call() -> dict[str, Any]:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=args.timeout,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[:300]
            raise agent_sync.SyncError(
                "FAILED_PLATFORM_CREATE",
                detail,
                stage="platform_write",
                retryable=agent_sync._transient(detail),
            )
        payload = json.loads(result.stdout or "null")
        agent = payload.get("agent", payload) if isinstance(payload, dict) else payload
        if not isinstance(agent, dict) or not str(agent.get("id") or ""):
            raise EnsureError(
                "FAILED_PLATFORM_CREATE", "create returned no agent id", stage="platform_write"
            )
        return agent

    return agent_sync._retry(call, args.retries, f"multica agent create {workspace_id}")


def _render(
    args: argparse.Namespace,
    *,
    current: str,
    index: dict[str, Any],
    layers: dict[str, Any],
    agent_name: str,
    agent_description: str,
    force_adopt: bool = False,
) -> tuple[str, dict[str, Any]]:
    version = str(index.get("version") or "")
    allow_adopt, migrate, legacy = agent_sync.template_policy(args)
    if force_adopt:
        allow_adopt = True
    return agent_sync.render_instructions(
        current,
        version=version,
        l2=layers["l2"],
        l3=layers["l3"],
        l2_sha256=layers["l2_sha256"],
        l3_sha256=layers["l3_sha256"],
        overlays=layers["overlays"],
        allow_repair=getattr(args, "allow_repair", False) is True,
        allow_adopt=allow_adopt,
        agent_name=agent_name,
        agent_description=agent_description,
        migrate_legacy_self_sync=migrate,
        legacy_compatible=legacy,
    )


def _receipt(
    args: argparse.Namespace,
    ctx: dict[str, Any],
    *,
    status: str,
    operation: str,
    index: dict[str, Any],
    contract: dict[str, Any],
    layers: dict[str, Any],
    gate: dict[str, Any],
    runtime_id: str = "",
    current: str = "",
    target: str = "",
    current_desc: str = "",
    target_desc: str = "",
    validation: dict[str, Any] | None = None,
    blockers: list[dict[str, Any]] | None = None,
    capabilities: dict[str, Any] | None = None,
) -> dict[str, Any]:
    version = str(index.get("version") or "")
    git_commit = str((index.get("git") or {}).get("commit") or "")
    validation = validation or {}
    missing = set(validation.get("missing_markers") or [])
    receipt = {
        "schema": SCHEMA_RECEIPT,
        "status": status,
        "operation": operation,
        "execution_context": ctx.get("context_kind"),
        "context_kind": ctx.get("context_kind"),
        "workspace_id": ctx.get("workspace_id"),
        "agent_id": ctx.get("agent_id"),
        "agent_name": ctx.get("agent_name"),
        "session_id": ctx.get("session_id"),
        "run_id": ctx.get("run_id"),
        "local_workspace": ctx.get("local_workspace"),
        "index_version": version,
        "ruleset": version,
        "index_git_commit": git_commit,
        "root_commit": git_commit,
        "index_lock": ctx.get("index_lock") or {"status": "NA-NOT-CHECKED"},
        "session_state": ctx.get("session_state") or {"status": "NA-NOT-CHECKED"},
        "layer_version": str(layers.get("version") or ""),
        "l2_sha256": layers.get("l2_sha256"),
        "l3_sha256": layers.get("l3_sha256"),
        "required_markers": list(contract["required_markers"]),
        "markers": {m: m not in missing for m in contract["required_markers"]},
        "ruleset_ok": bool(validation.get("ruleset_ok", False)),
        "layers": {
            "l2_sha_match": bool(validation.get("l2_sha_match", False)),
            "l3_sha_match": bool(validation.get("l3_sha_match", False)),
        },
        "runtime_id": runtime_id or None,
        "runtime_check": getattr(args, "_runtime_check", {"status": "NA-NOT-RUN"}),
        "description": {
            "before": current_desc,
            "after": target_desc,
            "version_marker": bool(target_desc)
            and _description_has_version(target_desc, version),
        },
        "instructions_before_sha256": agent_sync.sha256_text(current) if current else None,
        "instructions_after_sha256": agent_sync.sha256_text(target) if target else None,
        "readback": {
            "instructions_sha256": agent_sync.sha256_text(target) if target else None,
            "description_sha256": agent_sync.sha256_text(target_desc) if target_desc else None,
            "valid": bool(validation.get("ok", False)),
        },
        "repo_gate": gate.get("scope"),
        "repos": gate.get("repos", {}),
        "workspace_sync": getattr(args, "_workspace_sync_report", {"status": "NA-NOT-RUN", "ok": None}),
        "capabilities": capabilities or {"status": "NA-NOT-PROBED"},
        "network": ctx.get("network") or {"status": "NA-NETCHECK-NOT-RUN"},
        "blockers": list(blockers or []),
        "started_at": util.now_display(),
        "finished_at": util.now_display(),
        "updated_at": util.now_display(),
    }
    return util.redact_obj(receipt)


def _write_receipt(
    args: argparse.Namespace, ctx: dict[str, Any], receipt: dict[str, Any]
) -> Path | None:
    if getattr(args, "skip_receipt", False) is True:
        return None
    if ctx.get("context_kind") == "local_session":
        agent_dir = _arg(args, "agent_dir")
        if not agent_dir:
            return None
        path = Path(agent_dir).expanduser().resolve() / "onboarding-receipt.json"
        util.atomic_write_json(path, receipt, 0o600)
        return path
    ident = (
        ctx.get("agent_id")
        or ctx.get("agent_name")
        or ctx.get("session_id")
        or "local"
    )
    context = {
        "workspace_id": ctx.get("workspace_id") or "local",
        "agent_id": ctx.get("agent_id") or ident,
        "session_id": ctx.get("session_id"),
    }
    return agent_sync.write_receipt(args, context, receipt)


def _emit(args: argparse.Namespace, ctx: dict[str, Any], receipt: dict[str, Any], *, write: bool) -> int:
    path: Path | None = None
    if write:
        path = _write_receipt(args, ctx, receipt)
    payload: dict[str, Any] = {"ok": receipt["status"] != "FAILED", **receipt}
    if path is not None:
        payload["receipt_path"] = str(path)
    util.emit(payload)
    return util.EXIT_OK if receipt["status"] != "FAILED" else util.EXIT_FAIL


def _ensure_platform(
    args: argparse.Namespace,
    ctx: dict[str, Any],
    index: dict[str, Any],
    contract: dict[str, Any],
    layers: dict[str, Any],
) -> int:
    workspace_id = str(ctx["workspace_id"])
    agent_id = str(ctx.get("agent_id") or "")
    agent_name = str(ctx.get("agent_name") or "")
    version = str(index.get("version") or "")
    required = contract["required_markers"]
    apply = getattr(args, "apply", False) is True
    create = getattr(args, "create", False) is True

    agent = find_agent(args, workspace_id, agent_id, agent_name)
    if agent is None and apply and not create:
        raise EnsureError(
            "BLOCKED_APPROVAL_REQUIRED",
            "creating a missing agent requires --create with --apply",
            stage="preflight",
        )

    policy, gate, capabilities = _prepare_onboarding(args, ctx, index, contract)
    if agent is None:
        return _ensure_create(
            args, ctx, index, contract, layers, gate, capabilities, policy,
            workspace_id=workspace_id, agent_name=agent_name, required=required,
            version=version, apply=apply, create=create,
        )

    live_id = str(agent.get("id") or agent_id)
    ctx = {**ctx, "agent_id": live_id}
    name = str(agent.get("name") or agent_name)
    current = agent_sync.agent_instructions(agent)
    current_desc = str(agent.get("description") or "")
    runtime_id = _agent_runtime(agent) or _arg(args, "runtime")
    rendered, _meta = _render(
        args, current=current, index=index, layers=layers,
        agent_name=name, agent_description=current_desc,
    )
    target_desc, _ = agent_sync.render_description(current_desc, version, name)
    validation = validate_instructions(
        rendered, version=version, layers=layers, required_markers=required
    )
    if not validation["ok"]:
        raise _validation_error(validation, stage="template")
    if not _description_has_version(target_desc, version):
        raise EnsureError(
            "BLOCKED_AGENT_STANDARD",
            "rendered description lacks ruleset/index version",
            stage="description",
            target=live_id,
        )
    if contract["require_runtime"] and not runtime_id:
        raise EnsureError(
            "BLOCKED_RUNTIME_MISMATCH",
            "agent has no runtime binding",
            stage="runtime",
            target=live_id,
        )

    changed = rendered != current or target_desc != current_desc
    if not changed:
        receipt = _receipt(
            args, ctx, status="COMPLETE", operation="unchanged", index=index,
            contract=contract, layers=layers, gate=gate, runtime_id=runtime_id,
            current=current, target=current, current_desc=current_desc,
            target_desc=current_desc, validation=validation, capabilities=capabilities,
        )
        receipt["role"] = policy["role"]
        return _emit(args, ctx, receipt, write=apply)

    if not apply:
        receipt = _receipt(
            args, ctx, status="PREVIEW", operation="update", index=index,
            contract=contract, layers=layers, gate=gate, runtime_id=runtime_id,
            current=current, target=rendered, current_desc=current_desc,
            target_desc=target_desc, validation=validation, capabilities=capabilities,
        )
        receipt["role"] = policy["role"]
        return _emit(args, ctx, receipt, write=False)

    agent_sync.multica_update(
        args.multica_bin, workspace_id, live_id, rendered,
        args.timeout, args.retries, description=target_desc,
    )
    readback = agent_sync.multica_get(
        args.multica_bin, workspace_id, live_id, args.timeout, 1
    )
    rb_text = agent_sync.agent_instructions(readback)
    rb_desc = str(readback.get("description") or "")
    rb_valid = validate_instructions(
        rb_text, version=version, layers=layers, required_markers=required
    )
    if not rb_valid["ok"]:
        raise _validation_error(rb_valid, stage="readback")
    runtime_id = _agent_runtime(readback) or runtime_id
    receipt = _receipt(
        args, ctx, status="COMPLETE", operation="update", index=index,
        contract=contract, layers=layers, gate=gate, runtime_id=runtime_id,
        current=current, target=rb_text, current_desc=current_desc,
        target_desc=rb_desc, validation=rb_valid, capabilities=capabilities,
    )
    receipt["role"] = policy["role"]
    return _emit(args, ctx, receipt, write=True)


def _ensure_create(
    args: argparse.Namespace,
    ctx: dict[str, Any],
    index: dict[str, Any],
    contract: dict[str, Any],
    layers: dict[str, Any],
    gate: dict[str, Any],
    capabilities: dict[str, Any],
    policy: dict[str, Any],
    *,
    workspace_id: str,
    agent_name: str,
    required: list[str],
    version: str,
    apply: bool,
    create: bool,
) -> int:
    runtime_id = _arg(args, "runtime")
    rendered, _meta = _render(
        args, current="", index=index, layers=layers,
        agent_name=agent_name or "NoahsArk Agent", agent_description="",
        force_adopt=True,
    )
    target_desc, _ = agent_sync.render_description("", version, agent_name)
    validation = validate_instructions(
        rendered, version=version, layers=layers, required_markers=required
    )
    if not validation["ok"]:
        raise _validation_error(validation, stage="template")

    if not (apply and create):
        status = "PREVIEW"
        receipt = _receipt(
            args, ctx, status=status, operation="create", index=index,
            contract=contract, layers=layers, gate=gate, runtime_id=runtime_id,
            current="", target=rendered, current_desc="",
            target_desc=target_desc, validation=validation, capabilities=capabilities,
        )
        if apply and not create:
            raise EnsureError(
                "BLOCKED_APPROVAL_REQUIRED",
                "creating a missing agent requires --create with --apply",
                stage="preflight",
            )
        receipt["role"] = policy["role"]
        return _emit(args, ctx, receipt, write=False)

    if not agent_name:
        raise EnsureError(
            "BLOCKED_CONTEXT_MISSING", "--create requires --agent-name", stage="preflight"
        )
    short = f"{agent_name}；{agent_sync.DESCRIPTION_RULESET_TOKEN} {version}"
    created = create_agent(args, workspace_id, agent_name, runtime_id, short)
    new_id = str(created.get("id") or "")
    agent_sync.multica_update(
        args.multica_bin, workspace_id, new_id, rendered,
        args.timeout, args.retries, description=target_desc,
    )
    readback = agent_sync.multica_get(
        args.multica_bin, workspace_id, new_id, args.timeout, 1
    )
    rb_text = agent_sync.agent_instructions(readback)
    rb_desc = str(readback.get("description") or "")
    rb_valid = validate_instructions(
        rb_text, version=version, layers=layers, required_markers=required
    )
    if not rb_valid["ok"]:
        raise _validation_error(rb_valid, stage="readback")
    ctx = {**ctx, "agent_id": new_id}
    receipt = _receipt(
        args, ctx, status="COMPLETE", operation="create", index=index,
        contract=contract, layers=layers, gate=gate,
        runtime_id=_agent_runtime(readback) or runtime_id,
        current="", target=rb_text, current_desc="", target_desc=rb_desc,
        validation=rb_valid, capabilities=capabilities,
    )
    receipt["role"] = policy["role"]
    return _emit(args, ctx, receipt, write=True)


def _local_namespace(args: argparse.Namespace, ctx: dict[str, Any]) -> argparse.Namespace:
    return argparse.Namespace(
        mode="local",
        apply=True,
        agent_dir=_arg(args, "agent_dir"),
        index_uri=_arg(args, "index_uri")
        or os.environ.get("ARK_INDEX_URI")
        or DEFAULT_INDEX,
        node=_arg(args, "node") or None,
        runtime=_arg(args, "runtime") or None,
        session_id=ctx.get("session_id") or None,
        local_platform=getattr(args, "local_platform", None),
        repos_root=_arg(args, "repos_root") or "repos",
        skip_repos=getattr(args, "skip_repos", False) is True,
        required_repos=getattr(args, "required_repos", "ark-node,lstest,burner,usb-tree"),
        receipt_dir=getattr(args, "receipt_dir", None),
        backup_dir=getattr(args, "backup_dir", None),
        skip_receipt=True,
        timeout=args.timeout,
        retries=args.retries,
    )


def _ensure_local(
    args: argparse.Namespace,
    ctx: dict[str, Any],
    index: dict[str, Any],
    contract: dict[str, Any],
    layers: dict[str, Any],
) -> int:
    agent_dir = _arg(args, "agent_dir")
    if not agent_dir:
        raise EnsureError(
            "BLOCKED_CONTEXT_MISSING", "--agent-dir is required for local ensure", stage="preflight"
        )
    _sync_workspace(args, _role_policy(args, contract))
    gate = {"scope": "LOCAL", "repos": {}, "blockers": []}
    if getattr(args, "apply", False) is not True:
        receipt = _receipt(
            args, ctx, status="PREVIEW", operation="local-sync", index=index,
            contract=contract, layers=layers, gate=gate,
        )
        return _emit(args, ctx, receipt, write=False)
    code = agent_sync.sync_local(_local_namespace(args, ctx))
    receipt = _receipt(
        args, ctx, status="COMPLETE" if code == util.EXIT_OK else "FAILED",
        operation="local-sync", index=index, contract=contract, layers=layers, gate=gate,
    )
    _write_receipt(args, ctx, receipt)
    return code


def _safe_context(args: argparse.Namespace) -> dict[str, Any]:
    try:
        return resolve_context(args)
    except Exception:  # noqa: BLE001 - failure receipt must survive a context error
        return {
            "context_kind": _arg(args, "context") or "unknown",
            "workspace_id": _arg(args, "workspace_id") or None,
            "agent_id": _arg(args, "agent_id") or None,
            "agent_name": _arg(args, "agent_name") or None,
            "session_id": _arg(args, "session_id") or None,
            "run_id": _arg(args, "run_id") or None,
            "local_workspace": None,
        }


def _error_block(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, EnsureError):
        return exc.as_dict()
    if isinstance(exc, agent_sync.SyncError):
        return exc.as_dict()
    code = str(getattr(exc, "code", "") or "FAILED")
    return {
        "code": code,
        "message_zh": error_message_zh(code),
        "stage": str(getattr(exc, "stage", "") or "context"),
        "target": getattr(exc, "target", None),
        "expected": getattr(exc, "expected", None),
        "actual": getattr(exc, "actual", None),
        "detail": util.redact(str(getattr(exc, "detail", "") or exc)),
    }


def _fail(args: argparse.Namespace, exc: BaseException, started_at: str) -> int:
    error = _error_block(exc)
    ctx = _safe_context(args)
    receipt = util.redact_obj(
        {
            "schema": SCHEMA_RECEIPT,
            "status": "FAILED",
            "operation": "ensure",
            "execution_context": ctx.get("context_kind"),
            "context_kind": ctx.get("context_kind"),
            "workspace_id": ctx.get("workspace_id"),
            "agent_id": ctx.get("agent_id"),
            "agent_name": ctx.get("agent_name"),
            "session_id": ctx.get("session_id"),
            "run_id": ctx.get("run_id"),
            "local_workspace": ctx.get("local_workspace"),
            "readback": {"valid": False},
            "capabilities": {"status": "NA-NOT-PROBED"},
            "network": getattr(exc, "network", None) or {"status": "NA-NETCHECK-NOT-RUN"},
            "workspace_sync": getattr(args, "_workspace_sync_report", {"status": "NA-NOT-RUN", "ok": None}),
            "blockers": [error],
            "errors": [error["code"]],
            "error": error,
            "started_at": started_at,
            "finished_at": util.now_display(),
            "updated_at": util.now_display(),
        }
    )
    path = _write_receipt(args, ctx, receipt) if getattr(args, "apply", False) else None
    payload: dict[str, Any] = {"ok": False, **receipt}
    if path is not None:
        payload["receipt_path"] = str(path)
    util.emit(payload)
    return util.EXIT_FAIL


def run(args: argparse.Namespace) -> int:
    started_at = util.now_display()
    try:
        ctx = resolve_context(args)
        index_uri = (
            _arg(args, "index_uri")
            or os.environ.get("ARK_INDEX_URI")
            or DEFAULT_INDEX
        )
        index, index_sha256 = agent_sync.load_index_with_sha(index_uri, args.timeout)
        runtime_mod.write_index_snapshot(index, index_uri, index_sha256)
        index_lock = runtime_mod.index_lock_report(index)
        if getattr(args, "apply", False) is True and not index_lock.get("ok", True):
            raise EnsureError(
                str(index_lock.get("code") or runtime_mod.CODE_CLIENT_STALE),
                "; ".join(index_lock.get("problems") or ["runtime lock mismatch"]),
                stage="runtime_lock",
            )
        session_key = session_guard.resolve_key(ctx)
        sync_contract = index.get("agent_instruction_sync") or {}
        session_state = session_guard.adopt(
            session_key,
            str(index.get("version") or ""),
            requires_new_session=bool(sync_contract.get("requires_new_session_after_update")),
            source="agent-ensure",
        )
        ctx = {**ctx, "index_lock": index_lock, "session_state": session_state}
        contract = load_contract(index)
        layers = agent_sync.load_layers(index_uri, contract["sync"], args.timeout, args.retries)
        network = netcheck.check(
            storage_api=_arg(args, "storage_url") or None,
            knowledge_api=_arg(args, "knowledge_url") or None,
            timeout=min(3.0, float(args.timeout)),
            services=("storage", "knowledge"),
        )
        try:
            netcheck.assert_ready(network)
        except netcheck.NetcheckError as exc:
            failure = EnsureError(
                exc.code,
                exc.detail,
                stage="netcheck",
                target=_arg(args, "node") or None,
            )
            failure.network = exc.result
            raise failure from exc
        ctx = {**ctx, "network": network}
        if ctx["context_kind"] == "local_session":
            return _ensure_local(args, ctx, index, contract, layers)
        return _ensure_platform(args, ctx, index, contract, layers)
    except (
        EnsureError,
        agent_sync.SyncError,
        context_mod.ContextError,
        agent_sync.bootstrap.BootstrapError,
    ) as exc:
        return _fail(args, exc, started_at)
