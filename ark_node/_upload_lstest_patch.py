"""Upload a verified lstest patch as an immutable knowledge-group snapshot.

Flow:

    resolve knowledge group
      -> compare against the current snapshot
      -> upload only missing blobs
      -> create one immutable batch
      -> seal one complete snapshot

The uploader never creates candidates, never writes 8091 and never promotes
knowledge.  Those remain separate responsibilities.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Sequence


DEFAULT_API = os.environ.get("ARK_STORAGE_API", "http://10.11.63.24:8090")
CONTRACT_VERSION = "2.0.0"
CLIENT_VERSION = "2.0.0"
MAX_LOG_SAMPLE = 50

NA_WORKSPACE = "NA-WORKSPACE-NOT-PROVIDED"
NA_TASK = "NA-TASK-ID-UNLINKED"
NA_RUN = "NA-RUN-ID-NOT-APPLICABLE"
NA_NODE = "NA-NODE-ID-NOT-PROVIDED"
NA_HOSTNAME = "NA-HOSTNAME-NOT-PROVIDED"
NA_AGENT = "NA-ACTOR-AGENT-NOT-APPLICABLE"
NA_SESSION = "NA-ACTOR-SESSION-NOT-APPLICABLE"
NA_IP = "NA-DECLARED-IP-NOT-PROVIDED"
NA_NODE_IP = "NA-NODE-IP-NOT-REGISTERED"
NA_BASE_VERSION = "NA-BASE-VERSION-NOT-PROVIDED"
NA_BASE_COMMIT = "NA-BASE-COMMIT-NOT-APPLICABLE"
NA_LOG_NOTE = "NA-LOG-SAMPLE-NOTE-NOT-PROVIDED"
NA_BASE_SNAPSHOT = "NA-SNAPSHOT-ID-NOT-APPLICABLE"
DEFAULT_NODE = ((os.environ.get("COMPUTERNAME") or "").strip()
                or (socket.gethostname() or "").strip())

EXECUTION_SOURCE = "execution-evidence"
SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
SECRET_PATTERNS = (
    re.compile(rb"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----"),
    re.compile(rb"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(rb"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(rb"\bsk-[A-Za-z0-9]{20,}\b"),
    re.compile(rb"(?i)\b(?:password|passwd|secret|api[_-]?key)\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{16,}"),
)
SECRET_NAMES = (".env", "credentials", "credential", "id_rsa", "id_ed25519")
SECRET_SUFFIXES = (".pem", ".key", ".pfx", ".p12")
EXECUTABLE_SUFFIXES = (
    ".exe", ".dll", ".so", ".dylib", ".msi", ".com", ".scr", ".sys", ".drv",
)
MAX_SOURCE_KIND = 64


class UploadError(RuntimeError):
    def __init__(self, message: str, status: int = 0, code: str = "upload_error",
                 payload: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.payload = payload


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _safe_rel(path: str) -> str:
    raw = path.replace("\\", "/")
    if raw.startswith("/") or (len(raw) > 1 and raw[1] == ":"):
        raise ValueError(f"非法相对路径（绝对路径）：{path}")
    parts = raw.strip("/").split("/")
    if not parts or any(not part or part in (".", "..") or part.startswith(".") for part in parts):
        raise ValueError(f"非法相对路径（空段、上跳或隐藏段）：{path}")
    rel = "/".join(parts)
    if len(rel) > 500:
        raise ValueError(f"相对路径超过 500 字符：{path}")
    return rel


def _disposition_for(path: str) -> str:
    top = path.split("/", 1)[0].lower()
    if top in ("01-task", "02-plan", "03-scripts"):
        return "CANDIDATE"
    if top == "04-artifacts":
        return "SUPPORTING_EVIDENCE"
    if top == "00-meta":
        return "ARCHIVE_ONLY"
    suffix = Path(path).suffix.lower()
    if suffix in (".log", ".csv", ".jsonl", ".wav", ".pcm", ".mp3", ".png", ".jpg", ".jpeg"):
        return "SUPPORTING_EVIDENCE"
    if suffix in (".md", ".json", ".yaml", ".yml", ".py", ".ps1", ".sh", ".txt"):
        return "CANDIDATE"
    return "ARCHIVE_ONLY"


def _validate_slug(value: str, field: str) -> str:
    text = str(value or "").strip().lower()
    if not SLUG_RE.fullmatch(text):
        raise ValueError(f"{field} 必须是 2-64 位小写 slug（字母开头，可含数字和短横线）：{value!r}")
    return text


def _scan_file(rel: str, data: bytes, *, allow_sensitive: bool = False) -> None:
    """Reject binaries and high-confidence credential material before upload."""
    lower = rel.lower()
    suffix = Path(lower).suffix
    name = Path(lower).name
    if suffix in EXECUTABLE_SUFFIXES:
        raise ValueError(f"拒绝上传可执行文件或二进制：{rel}")
    sensitive_name = name in SECRET_NAMES or lower.startswith(tuple(item + "/" for item in SECRET_NAMES))
    sensitive_suffix = suffix in SECRET_SUFFIXES
    if (sensitive_name or sensitive_suffix) and not allow_sensitive:
        raise ValueError(f"拒绝上传疑似凭据文件：{rel}；确需上传请显式 --allow-sensitive")
    for pattern in SECRET_PATTERNS:
        match = pattern.search(data)
        if match and not allow_sensitive:
            raise ValueError(
                f"拒绝上传疑似明文凭据：{rel}（命中模式 {pattern.pattern[:32].decode('latin-1', 'replace')}）"
            )


def _read_log_sample(path: Path | None, inline: str | None) -> list[str]:
    if path is not None:
        lines = [line.rstrip("\n") for line in
                 path.read_text(encoding="utf-8", errors="replace").splitlines()]
    elif inline:
        lines = [line for line in inline.splitlines() if line.strip()]
    else:
        return []
    lines = [line for line in lines if line.strip()]
    if len(lines) > MAX_LOG_SAMPLE:
        raise ValueError(f"log_sample 超过 {MAX_LOG_SAMPLE} 行（当前 {len(lines)}）")
    return lines


def _session_identity(node: str, task: str, run: str, agent_id: str,
                      session_id: str, actor_type: str) -> tuple[str, str, str]:
    agent = agent_id.strip()
    session = session_id.strip()
    kind = actor_type.strip().lower()
    if kind not in ("", "agent", "session"):
        raise ValueError("actor_type 只能是 agent 或 session")
    if not kind:
        kind = "agent" if agent else "session"
    if kind == "agent":
        if not agent:
            raise ValueError("actor_type=agent 时必须提供 --agent-id")
        return kind, agent, session or NA_SESSION
    if agent:
        raise ValueError("actor_type=session 时不能把 agent_id 当作执行身份")
    if not session:
        # Stable per node/task/run so a retry with identical bytes keeps the
        # same batch key.  A caller that needs a truly unique local session can
        # pass --session-id explicitly.
        seed = f"{node}|{task or NA_TASK}|{run or NA_RUN}"
        session = "SESSION-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    return kind, NA_AGENT, session


def build_manifest(
    *, node: str, task: str, run: str, base_commit: str, base_version: str,
    hostname: str = "",
    files: Sequence[Path], checks: dict[str, Any], log_sample: list[str],
    log_sample_note: str, root: Path,
    workspace: str = "noahsark", topic: str = "test-plan",
    scope_type: str = "RUN", subject_key: str = "",
    agent_id: str = "", session_id: str = "", actor_type: str = "",
    declared_ip: str = "", source_kind: str = "execution-evidence",
    knowledge_form: str = "generic",
    sensitivity: str = "internal", language: str = "zh-CN",
    declared_verification: str = "to-validate",
    allow_sensitive: bool = False,
    extra: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[tuple[str, bytes, str, str]]]:
    kind_source = _validate_slug(source_kind or EXECUTION_SOURCE, "source_kind")
    form_value = _validate_slug(knowledge_form or "generic", "knowledge_form")
    sensitivity_value = str(sensitivity or "internal").strip().lower()
    if sensitivity_value not in ("public", "internal", "confidential", "restricted"):
        raise ValueError("sensitivity 必须是 public/internal/confidential/restricted")
    verification_value = str(declared_verification or "to-validate").strip().lower()
    if verification_value not in (
        "executed-verified", "executed-single-run", "reference-only",
        "to-validate", "evidence-gap", "deprecated",
    ):
        raise ValueError("declared_verification 取值不在受控枚举内")
    commit = base_commit.strip().lower()
    if kind_source == EXECUTION_SOURCE:
        if not (7 <= len(commit) <= 40) or any(ch not in "0123456789abcdef" for ch in commit):
            raise ValueError("execution-evidence 的 base_commit 必须是 7-40 位十六进制")
        if not checks:
            raise ValueError("execution-evidence 的 checks 不能为空：审核员需要适配校验结果")
        if not log_sample:
            raise ValueError("execution-evidence 缺少 log_sample：审核员需要最小复现样本")
    elif commit:
        if not (7 <= len(commit) <= 40) or any(ch not in "0123456789abcdef" for ch in commit):
            raise ValueError("base_commit 必须是 7-40 位十六进制或留空")
    else:
        commit = NA_BASE_COMMIT
    if not files:
        raise ValueError("至少提供一个 --file")
    node_value = node.strip() or NA_NODE
    workspace_value = (workspace or NA_WORKSPACE).strip().lower()
    topic_value = (topic or "general").strip().lower()
    scope = (scope_type or "RUN").strip().upper()
    if scope not in ("RUN", "TASK"):
        raise ValueError("scope_type 只能是 RUN 或 TASK")
    task_value = task.strip() or NA_TASK
    run_value = run.strip() or NA_RUN
    subject_value = subject_key.strip()
    if not subject_value:
        subject_value = (task_value if task_value != NA_TASK
                         else f"AUTO-{kind_source.upper().replace('-', '_')}-{topic_value.upper()}")
    kind, agent_value, session_value = _session_identity(
        node_value, task_value, run_value, agent_id, session_id, actor_type,
    )

    base_root = root.resolve()
    payloads: list[tuple[str, bytes, str, str]] = []
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for path in files:
        if path.is_symlink():
            raise ValueError(f"拒绝上传符号链接：{path}")
        resolved = path.resolve()
        try:
            rel = _safe_rel(str(resolved.relative_to(base_root)))
        except ValueError:
            rel = _safe_rel(str(path))
        if rel in seen:
            raise ValueError(f"重复文件路径：{rel}")
        seen.add(rel)
        data = resolved.read_bytes()
        _scan_file(rel, data, allow_sensitive=allow_sensitive)
        digest = _sha256(data)
        disposition = _disposition_for(rel)
        payloads.append((rel, data, digest, disposition))
        entries.append({
            "path": rel, "bytes": len(data), "sha256": digest,
            "disposition": disposition,
        })

    declared_ip_value = declared_ip.strip() or NA_IP
    node_ip_value = (declared_ip_value if declared_ip_value != NA_IP else NA_NODE_IP)
    manifest: dict[str, Any] = {
        "schema": "ark.knowledge-asset.v2",
        "legacy_schema": "lstest.patch-upload.v2",
        "node": node_value,
        "node_scope": node_value,
        "hostname": hostname.strip() or NA_HOSTNAME,
        "workspace": workspace_value,
        "task": task_value,
        "task_id": task_value,
        "run": run_value,
        "run_id": run_value,
        "scope_type": scope,
        "subject_key": subject_value,
        "topic": topic_value,
        "actor_type": kind,
        "agent_id": agent_value,
        "session_id": session_value,
        "declared_ip": declared_ip_value,
        "node_ip": node_ip_value,
        "base_commit": commit,
        "base_version": base_version.strip() or NA_BASE_VERSION,
        "source_kind": kind_source,
        "knowledge_form": form_value,
        "sensitivity": sensitivity_value,
        "language": str(language or "zh-CN").strip(),
        "format": "mixed",
        "declared_verification": verification_value,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "uploader": {
            "node": node_value,
            "hostname": hostname.strip() or NA_HOSTNAME,
            "agent_id": agent_value,
            "session_id": session_value,
        },
        "scope": {
            "chip": "NA-CHIP-NOT-PROVIDED",
            "device": "NA-DEVICE-NOT-PROVIDED",
            "project": "NA-PROJECT-NOT-PROVIDED",
            "firmware": "NA-FIRMWARE-NOT-PROVIDED",
            "platform": "NA-PLATFORM-NOT-PROVIDED",
        },
        "files": entries,
        "checks": checks,
        "checks_note": ("provided" if checks else "NA-CHECKS-NOT-APPLICABLE"),
        "log_sample": log_sample,
        "log_sample_note": log_sample_note.strip() or NA_LOG_NOTE,
    }
    if extra:
        manifest.update(extra)
    return manifest, payloads


def _headers(node: str, token: str) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "X-Ark-Node": node,
        "X-Ark-Contract-Version": CONTRACT_VERSION,
        "X-Ark-Client-Version": CLIENT_VERSION,
        "X-Ark-Client-Id": "ark-node",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    return headers


def _error_payload(raw: bytes) -> tuple[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return raw.decode("utf-8", "replace")[:500], None
    if isinstance(payload, dict):
        message = str(payload.get("message") or payload.get("error") or payload)
        code = str(payload.get("error") or payload.get("code") or "http_error")
        return message, payload
    return str(payload), payload


def _request_json(api: str, method: str, path: str, node: str, token: str = "",
                  payload: Any = None, timeout: int = 60) -> tuple[int, dict[str, Any]]:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = _headers(node, token)
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(api.rstrip("/") + path, data=data,
                                     method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise UploadError("8090 返回了非法 JSON", response.status,
                                  "invalid_json") from exc
            return response.status, body if isinstance(body, dict) else {"value": body}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        message, body = _error_payload(raw)
        code = (body or {}).get("error") if isinstance(body, dict) else None
        raise UploadError(message, exc.code, str(code or "http_error"), body) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise UploadError(f"连接 8090 失败：{exc}", 0, "network_error") from exc


def _blob_exists(api: str, node: str, token: str, workspace: str,
                 sha256: str, timeout: int = 30) -> bool:
    path = f"/storage/v1/blobs/{urllib.parse.quote(workspace, safe='')}/{sha256}"
    request = urllib.request.Request(api.rstrip("/") + path, method="HEAD",
                                     headers=_headers(node, token))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return 200 <= response.status < 300
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raw = exc.read()
        message, body = _error_payload(raw)
        code = (body or {}).get("error") if isinstance(body, dict) else None
        raise UploadError(message, exc.code, str(code or "blob_head_failed"), body) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise UploadError(f"检查 blob 失败：{exc}", 0, "network_error") from exc


def _put_blob(api: str, node: str, token: str, workspace: str,
              sha256: str, data: bytes) -> tuple[int, dict[str, Any]]:
    query = urllib.parse.urlencode({"workspace": workspace})
    path = f"/storage/v1/blobs/{sha256}?{query}"
    headers = _headers(node, token)
    headers.update({
        "X-Expected-SHA256": sha256,
        "X-Ark-Workspace": workspace,
        "Content-Type": "application/octet-stream",
    })
    request = urllib.request.Request(api.rstrip("/") + path, data=data,
                                     method="PUT", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            raw = response.read()
            body = json.loads(raw.decode("utf-8")) if raw else {}
            return response.status, body if isinstance(body, dict) else {"value": body}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        message, body = _error_payload(raw)
        code = (body or {}).get("error") if isinstance(body, dict) else None
        raise UploadError(message, exc.code, str(code or "blob_put_failed"), body) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise UploadError(f"上传 blob 失败：{exc}", 0, "network_error") from exc


def _resolve_group(api: str, node: str, token: str, manifest: dict[str, Any],
                   group_id: str = "", timeout: int = 30) -> tuple[dict[str, Any], dict[str, Any] | None]:
    if group_id:
        status, body = _request_json(
            api, "GET", f"/storage/v1/knowledge-groups/{urllib.parse.quote(group_id)}",
            node, token, timeout=timeout,
        )
        group = body.get("group") or {}
        if not group.get("group_id"):
            raise UploadError("知识包响应缺少 group_id", status, "invalid_group_response", body)
        return group, body.get("snapshot")
    request = {
        "workspace": manifest["workspace"],
        "task_id": manifest["task_id"],
        "run_id": manifest["run_id"],
        "scope_type": manifest["scope_type"],
        "topic": manifest["topic"],
        "node_scope": manifest["node_scope"],
        "subject_key": manifest["subject_key"] or None,
    }
    request = {key: value for key, value in request.items() if value is not None}
    status, body = _request_json(api, "POST", "/storage/v1/knowledge-groups/resolve",
                                 node, token, request, timeout=timeout)
    group = body.get("group") or {}
    if not group.get("group_id"):
        raise UploadError("知识包响应缺少 group_id", status, "invalid_group_response", body)
    snapshot = None
    current = str(group.get("current_snapshot_id") or "").strip()
    if current == NA_BASE_SNAPSHOT:
        current = ""
    if current:
        _, snap_body = _request_json(
            api, "GET", f"/storage/v1/knowledge-groups/{group['group_id']}/snapshots/current",
            node, token, timeout=timeout,
        )
        snapshot = snap_body.get("snapshot")
    return group, snapshot


def _get_batch(api: str, node: str, token: str, batch_id: str) -> dict[str, Any] | None:
    try:
        _, body = _request_json(api, "GET", f"/storage/v1/batches/{batch_id}", node, token)
    except UploadError as exc:
        if exc.status == 404:
            return None
        raise
    return body.get("batch")


def _snapshot_file_map(snapshot: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    return {
        str(item.get("path")): item
        for item in ((snapshot or {}).get("files") or [])
        if isinstance(item, dict) and item.get("path")
    }


def _plan_changes(payloads: Sequence[tuple[str, bytes, str, str]],
                  current: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    changes: list[dict[str, Any]] = []
    counts = {"add": 0, "replace": 0, "reuse": 0}
    for rel, data, digest, disposition in payloads:
        prior = current.get(rel)
        if prior and prior.get("sha256") == digest and int(prior.get("bytes") or -1) == len(data):
            action = "reuse"
        elif prior:
            action = "replace"
        else:
            action = "add"
        counts[action] += 1
        changes.append({
            "action": action, "path": rel, "sha256": digest,
            "bytes": len(data), "disposition": disposition,
        })
    return changes, counts


def upload_group(
    *, api: str, node: str, token: str, manifest: dict[str, Any],
    payloads: Sequence[tuple[str, bytes, str, str]], group_id: str = "",
    base_snapshot_id: str = "", batch_key: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    group, current_snapshot = _resolve_group(api, node, token, manifest, group_id=group_id)
    current_id = str(group.get("current_snapshot_id") or "").strip()
    if current_id == NA_BASE_SNAPSHOT:
        current_id = ""
    requested_base = base_snapshot_id.strip()
    if requested_base and current_id and requested_base != current_id:
        raise UploadError(
            f"base_snapshot_id={requested_base} 不是当前快照 {current_id}；请刷新后重试",
            409, "stale_base_snapshot",
        )
    base = requested_base or current_id

    premanifest = dict(manifest)
    premanifest.update({
        "group_id": group["group_id"],
        "group_key": group.get("group_key"),
        "base_snapshot_id": base or NA_BASE_SNAPSHOT,
    })
    upload_key = _sha256(_canonical(premanifest).encode("utf-8"))[:16]
    meta_path = f"00-meta/uploads/{upload_key}/upload-manifest.json"
    final_manifest = dict(premanifest)
    final_manifest.update({"upload_key": upload_key, "meta_path": meta_path})
    meta_bytes = json.dumps(final_manifest, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    all_payloads = list(payloads) + [(meta_path, meta_bytes, _sha256(meta_bytes), "ARCHIVE_ONLY")]

    current_files = _snapshot_file_map(current_snapshot)
    changes, action_counts = _plan_changes(all_payloads, current_files)
    blob_stats = {"uploaded": 0, "already_present": 0, "repaired": 0}
    for change, (rel, data, digest, _disposition) in zip(changes, all_payloads):
        exists = _blob_exists(api, node, token, group["workspace"], digest)
        if exists:
            blob_stats["already_present"] += 1
            continue
        _put_blob(api, node, token, group["workspace"], digest, data)
        if change["action"] == "reuse":
            blob_stats["repaired"] += 1
        else:
            blob_stats["uploaded"] += 1

    key = batch_key.strip() or f"lstest-patch:{group['group_id']}:{upload_key}"
    trace_id = "trc-" + _sha256(key.encode("utf-8"))[:24]
    expected_batch_id = "bat-" + _sha256(key.encode("utf-8"))[:24]
    existing = _get_batch(api, node, token, expected_batch_id)
    if existing and existing.get("state") == "SEALED":
        snapshot_id = existing.get("snapshot_id")
        if not snapshot_id:
            raise UploadError("已封存 batch 缺少 snapshot_id", 409, "invalid_batch")
        _, snap_body = _request_json(
            api, "GET",
            f"/storage/v1/knowledge-groups/{group['group_id']}/snapshots/{snapshot_id}",
            node, token,
        )
        return {
            "ok": True, "state": "already_sealed", "group": group,
            "snapshot": snap_body.get("snapshot"), "batch": existing,
            "manifest": final_manifest, "counts": action_counts, "blobs": blob_stats,
            "base_snapshot_id": existing.get("base_snapshot_id") or NA_BASE_SNAPSHOT,
        }, final_manifest
    if existing:
        existing_base = existing.get("base_snapshot_id") or ""
        if existing_base and existing_base != NA_BASE_SNAPSHOT:
            base = existing_base

    request = {
        "batch_key": key,
        "trace_id": trace_id,
        "source_kind": manifest.get("source_kind") or "execution-evidence",
        "knowledge_form": manifest.get("knowledge_form") or "generic",
        "node": node,
        "base_snapshot_id": base or None,
        "changes": changes,
        "execution_context": {
            "node": node,
            "node_ip": manifest.get("node_ip") or NA_NODE_IP,
            "workspace": manifest["workspace"],
            "task_id": manifest["task_id"],
            "run_id": manifest["run_id"],
            "topic": manifest["topic"],
            "actor_type": manifest["actor_type"],
            "agent_id": manifest["agent_id"],
            "session_id": manifest["session_id"],
            "upload_key": upload_key,
        },
    }
    request = {field: value for field, value in request.items() if value is not None}
    _, batch_body = _request_json(
        api, "POST",
        f"/storage/v1/knowledge-groups/{group['group_id']}/batches",
        node, token, request,
    )
    batch = batch_body.get("batch") or {}
    batch_id = batch.get("batch_id")
    if not batch_id:
        raise UploadError("创建 batch 后响应缺少 batch_id", 500, "invalid_batch_response", batch_body)
    _, seal_body = _request_json(
        api, "POST", f"/storage/v1/batches/{batch_id}/seal",
        node, token, {"base_snapshot_id": base or None},
    )
    snapshot = seal_body.get("snapshot") or {}
    if not snapshot.get("snapshot_id"):
        raise UploadError("封存后响应缺少 snapshot_id", 500, "invalid_snapshot_response", seal_body)
    return {
        "ok": True, "state": seal_body.get("state") or "sealed",
        "group": group, "batch": seal_body.get("batch") or batch,
        "snapshot": snapshot, "manifest": final_manifest,
        "counts": action_counts, "blobs": blob_stats,
        "base_snapshot_id": base or NA_BASE_SNAPSHOT,
    }, final_manifest


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="上传验证过的 lstest 修改到 8090 知识包")
    parser.add_argument("--api", default=DEFAULT_API)
    parser.add_argument("--node", default=DEFAULT_NODE or NA_NODE)
    parser.add_argument("--hostname", default=DEFAULT_NODE)
    parser.add_argument("--token", default=os.environ.get("ARK_STORAGE_TOKEN", ""))
    parser.add_argument("--workspace", default="noahsark")
    parser.add_argument("--task", default="")
    parser.add_argument("--run", default="")
    parser.add_argument("--scope-type", default="RUN", choices=("RUN", "TASK"))
    parser.add_argument("--subject-key", default="")
    parser.add_argument("--topic", default="test-plan")
    parser.add_argument("--group-id", default="")
    parser.add_argument("--base-snapshot-id", default="")
    parser.add_argument("--batch-key", default="")
    parser.add_argument("--actor-type", default="", choices=("", "agent", "session"))
    parser.add_argument("--agent-id", default="")
    parser.add_argument("--session-id", default="")
    parser.add_argument("--ip", default="")
    parser.add_argument("--source-kind", default="execution-evidence", help="合法 slug；未注册类型由服务端归档")
    parser.add_argument("--knowledge-form", default="generic", help="知识语义形态 slug；未知形态保留 generic")
    parser.add_argument("--sensitivity", default="internal")
    parser.add_argument("--language", default="zh-CN")
    parser.add_argument("--declared-verification", default="to-validate")
    parser.add_argument("--allow-sensitive", action="store_true")
    parser.add_argument("--base-commit", default="")
    parser.add_argument("--base-version", default="")
    parser.add_argument("--file", action="append", default=[], dest="files")
    parser.add_argument("--checks", default="{}", help="适配校验结果 JSON")
    parser.add_argument("--log-sample", default=None, help="样本文件路径")
    parser.add_argument("--log-sample-note", default="")
    parser.add_argument("--source-ref", default="", help="文档/Skill 的来源 URI 或仓库路径")
    parser.add_argument("--skill-name", default="", help="Skill 名称（source_kind=skill）")
    parser.add_argument("--root", default=".", help="相对路径基准目录")
    parser.add_argument("--dry-run", action="store_true", help="只生成清单，不上传")
    parser.add_argument("--out", default=None, help="最终清单输出路径")
    args = parser.parse_args(argv)

    try:
        checks = json.loads(args.checks) if args.checks.strip() else {}
        if not isinstance(checks, dict):
            raise ValueError("checks 必须是 JSON 对象")
        log_sample = _read_log_sample(Path(args.log_sample) if args.log_sample else None, None)
        extra = {}
        if args.source_ref.strip():
            extra["source_ref"] = args.source_ref.strip()
        if args.skill_name.strip():
            extra["skill_name"] = args.skill_name.strip()
        manifest, payloads = build_manifest(
            node=args.node, hostname=args.hostname, task=args.task, run=args.run,
            base_commit=args.base_commit, base_version=args.base_version,
            files=[Path(item) for item in args.files], checks=checks,
            log_sample=log_sample, log_sample_note=args.log_sample_note,
            root=Path(args.root), workspace=args.workspace, topic=args.topic,
            scope_type=args.scope_type, subject_key=args.subject_key,
            agent_id=args.agent_id, session_id=args.session_id,
            actor_type=args.actor_type, declared_ip=args.ip,
            source_kind=args.source_kind, knowledge_form=args.knowledge_form,
            sensitivity=args.sensitivity, language=args.language,
            declared_verification=args.declared_verification,
            allow_sensitive=args.allow_sensitive,
            extra=extra or None,
        )
    except (ValueError, OSError) as exc:
        print(f"拒绝上传：{exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        text = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True)
        if args.out:
            Path(args.out).write_text(text + "\n", encoding="utf-8")
            print(f"清单已写入 {args.out}", file=sys.stderr)
        else:
            print(text)
        print("dry-run：未上传", file=sys.stderr)
        return 0

    try:
        summary, final_manifest = upload_group(
            api=args.api, node=args.node, token=args.token,
            manifest=manifest, payloads=payloads, group_id=args.group_id,
            base_snapshot_id=args.base_snapshot_id, batch_key=args.batch_key,
        )
    except UploadError as exc:
        print(f"上传失败[{exc.status} {exc.code}]：{exc}", file=sys.stderr)
        if exc.payload:
            print(json.dumps(exc.payload, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print(f"上传失败：{exc}", file=sys.stderr)
        return 1

    if args.out:
        Path(args.out).write_text(
            json.dumps(final_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    group = summary["group"]
    batch = summary.get("batch") or {}
    snapshot = summary.get("snapshot") or {}
    counts = summary.get("counts") or {}
    blobs = summary.get("blobs") or {}
    print(json.dumps({
        "ok": True,
        "state": summary.get("state"),
        "group_id": group.get("group_id"),
        "group_key": group.get("group_key"),
        "workspace": group.get("workspace"),
        "task_id": group.get("task_id"),
        "topic": group.get("topic"),
        "node_scope": group.get("node_scope"),
        "batch_id": batch.get("batch_id"),
        "trace_id": batch.get("trace_id"),
        "snapshot_id": snapshot.get("snapshot_id"),
        "snapshot_sha256": snapshot.get("snapshot_sha256"),
        "file_count": snapshot.get("total_files"),
        "total_bytes": snapshot.get("total_bytes"),
        "changes": counts,
        "blobs": blobs,
        "manifest": summary["manifest"].get("meta_path"),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
