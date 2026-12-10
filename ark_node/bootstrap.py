from __future__ import annotations

import argparse
import hashlib
import json
import re
import urllib.request
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from . import identity, util

SCHEMA_BOOTSTRAP = "ark.agent-bootstrap.v1"
SCHEMA_SYNC = "ark.agent-instruction-sync.v1"
SCHEMA_SESSION = "ark.local-session.v1"
SCHEMA_RECEIPT = "ark.agent-sync-receipt.v1"
REMOTE_SCHEMES = ("http://", "https://", "file://")
LAYER_MARKERS = {
    "l1": ("L1_ROLE:BEGIN", "L1_ROLE:END"),
    "l2": ("L2_BASE:BEGIN", "L2_BASE:END"),
    "l3": ("L3_SYSTEM:BEGIN", "L3_SYSTEM:END"),
}


class BootstrapError(RuntimeError):
    def __init__(
        self,
        detail: str,
        *,
        code: str = "FAILED_LOCAL_BOOTSTRAP",
        stage: str = "bootstrap",
    ) -> None:
        super().__init__(detail)
        self.code = code
        self.stage = stage
        self.detail = detail
        self.rollback = None


def _read_uri(uri: str, timeout: float = 20.0) -> bytes:
    value = str(uri or "").strip()
    if not value:
        raise BootstrapError("empty URI")
    if value.startswith(("http://", "https://", "file://")):
        try:
            with urllib.request.urlopen(value, timeout=timeout) as response:
                return response.read()
        except Exception as exc:
            raise BootstrapError(f"read failed: {value}: {type(exc).__name__}") from exc
    path = Path(value).expanduser()
    try:
        return path.read_bytes()
    except OSError as exc:
        raise BootstrapError(f"read failed: {path}: {exc}") from exc


def _strip_duplicate_prefix(value_parts: list[str], base_parts: list[str]) -> list[str]:
    """去掉 value 开头与 base 目录尾部重复的路径段，避免 noahsark/noahsark 双前缀。"""
    limit = min(len(value_parts), len(base_parts))
    for size in range(limit, 0, -1):
        if value_parts[:size] == base_parts[-size:]:
            return value_parts[size:]
    return list(value_parts)


def _resolve_uri(raw: str, base_uri: str) -> str:
    value = str(raw or "").strip()
    if not value:
        raise BootstrapError("empty URI")
    if value.startswith(REMOTE_SCHEMES):
        return value
    base = str(base_uri or "").strip()
    if not base:
        raise BootstrapError("empty base URI")
    if base.startswith(REMOTE_SCHEMES):
        base_dir = base.rsplit("/", 1)[0] + "/"
        if value.startswith("/"):
            return urljoin(base_dir, value)
        base_parts = [part for part in urlsplit(base_dir).path.split("/") if part]
        value_parts = [part for part in value.split("/") if part]
        return urljoin(base_dir, "/".join(_strip_duplicate_prefix(value_parts, base_parts)))
    base_path = Path(base).expanduser()
    base_dir = base_path if base.endswith(("/", "\\")) else base_path.parent
    value_path = Path(value)
    if value_path.is_absolute():
        return str(value_path.resolve())
    value_parts = list(value_path.parts)
    base_parts = [part for part in base_dir.parts if part not in ("/", "\\")]
    joined = Path(*_strip_duplicate_prefix(value_parts, base_parts)) if value_parts else Path()
    return str((base_dir / joined).resolve())


def _json_uri(raw: str, timeout: float = 20.0) -> tuple[dict[str, Any], str]:
    data = _read_uri(raw, timeout)
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BootstrapError(f"invalid JSON: {raw}") from exc
    if not isinstance(payload, dict):
        raise BootstrapError(f"JSON object required: {raw}")
    return payload, raw


def _index_json_uri(index_uri: str) -> str:
    if index_uri.endswith("index.md"):
        return index_uri[:-len("index.md")] + "index.json"
    return index_uri


def _verify_blob(data: bytes, spec: dict[str, Any], name: str) -> None:
    expected = str(spec.get("sha256") or "").lower()
    if expected and hashlib.sha256(data).hexdigest() != expected:
        raise BootstrapError(f"{name} sha256 mismatch")
    if spec.get("bytes") is not None and len(data) != int(spec["bytes"]):
        raise BootstrapError(f"{name} byte count mismatch")


def _extract_layer(text: str, layer: str) -> str:
    begin, end = LAYER_MARKERS[layer]
    pattern = re.compile(
        rf"<!--\s*{re.escape(begin)}\s*-->.*?<!--\s*{re.escape(end)}\s*-->\s*",
        re.DOTALL,
    )
    match = pattern.search(text)
    if match:
        body = text[match.start():match.end()]
        first = body.find("-->")
        last = body.rfind("<!--")
        return body[first + 3:last].strip("\n")
    return text.strip("\n")


def _has_layer(document: str, layer: str) -> bool:
    begin, end = LAYER_MARKERS[layer]
    pattern = re.compile(
        rf"<!--\s*{re.escape(begin)}\s*-->.*?<!--\s*{re.escape(end)}\s*-->",
        re.DOTALL,
    )
    return pattern.search(document) is not None


def _wrap(layer: str, text: str) -> str:
    begin, end = LAYER_MARKERS[layer]
    return f"<!-- {begin} -->\n{text.strip()}\n<!-- {end} -->"


def _wrap_marker(name: str, text: str) -> str:
    return f"<!-- {name}:BEGIN -->\n{text.strip()}\n<!-- {name}:END -->"


def _marker_pattern(name: str) -> re.Pattern[str]:
    return re.compile(
        rf"<!--\s*{re.escape(name)}:BEGIN\s*-->.*?<!--\s*{re.escape(name)}:END\s*-->\s*",
        re.DOTALL,
    )


def _legacy_l1(text: str) -> str:
    """旧 agent.md 没有 L1 标记时，只取 L2/L3 之前的内容，避免把旧层包进 L1。"""
    positions = []
    for layer in ("l2", "l3"):
        begin, _ = LAYER_MARKERS[layer]
        match = re.search(rf"<!--\s*{re.escape(begin)}\s*-->", text)
        if match:
            positions.append(match.start())
    return text[: min(positions)].strip() if positions else text.strip()


def _replace_layer(document: str, layer: str, body: str) -> str:
    begin, end = LAYER_MARKERS[layer]
    block = _wrap(layer, body)
    pattern = re.compile(
        rf"<!--\s*{re.escape(begin)}\s*-->.*?<!--\s*{re.escape(end)}\s*-->\s*",
        re.DOTALL,
    )
    if pattern.search(document):
        return pattern.sub(block + "\n", document, count=1).rstrip() + "\n"
    return document.rstrip() + "\n\n" + block + "\n"


def _initial_l1(context: dict[str, Any]) -> str:
    return "\n".join(
        [
            "# 第一层：当前执行与本地沉淀",
            f"- agent_role: {context['agent_role']}",
            f"- agent_name: {context['agent_name']}",
            f"- platform: {context['platform']}",
            f"- node: {context['node']}",
            f"- runtime: {context['runtime']}",
            "",
            "## 本地沉淀规则",
            "记录本节点差异、特化命令、参数结论和验证过的经验；",
            "写入日期、证据路径和验证状态；未验证内容不得写成结论。",
        ]
    )


def _context(args: argparse.Namespace) -> dict[str, Any]:
    node = str(args.node or identity.resolve().get("node_id") or "unknown-node")
    platform_name = str(args.platform or identity.detect_platform())
    created = str(args.session_created_at or util.now_display())
    name = str(args.session_name or f"{platform_name}-{node}")
    sid = str(args.session_id or uuid.uuid4())
    return {
        "context_kind": "local_session",
        "platform": platform_name,
        "session_name": name,
        "session_created_at": created,
        "session_id": sid,
        "agent_role": "jinyiwei",
        "agent_name": f"锦衣卫·{node}",
        "node": node,
        "runtime": str(args.runtime or f"{platform_name} ({node})"),
        "workspace_id": None,
    }


def run(args: argparse.Namespace) -> int:
    agent_dir = Path(args.agent_dir).expanduser().resolve()
    index_uri = str(args.index_uri)
    index_json, _ = _json_uri(_index_json_uri(index_uri), args.timeout)
    bootstrap = index_json.get("agent_bootstrap") or {}
    sync = index_json.get("agent_instruction_sync") or {}
    if not isinstance(bootstrap, dict) or bootstrap.get("schema") != SCHEMA_BOOTSTRAP:
        raise BootstrapError("index agent_bootstrap protocol missing")
    if not isinstance(sync, dict) or sync.get("schema") != SCHEMA_SYNC:
        raise BootstrapError("index agent_instruction_sync protocol missing")
    if sync.get("status") not in ("planned", "available"):
        raise BootstrapError(f"agent_instruction_sync status unsupported: {sync.get('status')}")
    manifest_raw = str(sync.get("manifest_uri") or "").strip()
    if not manifest_raw:
        raise BootstrapError("agent_instruction_sync manifest_uri missing")

    manifest_uri = _resolve_uri(manifest_raw, index_uri)
    manifest, _ = _json_uri(manifest_uri, args.timeout)
    layers = manifest.get("layers")
    if (
        not isinstance(layers, dict)
        or not isinstance(layers.get("l2"), dict)
        or not isinstance(layers.get("l3"), dict)
    ):
        raise BootstrapError("manifest must contain l2 and l3")

    blobs: dict[str, str] = {}
    for layer in ("l2", "l3"):
        spec = layers[layer]
        raw_uri = spec.get("url") or spec.get("uri") or spec.get("key")
        if not raw_uri:
            raise BootstrapError(f"manifest {layer} uri missing")
        uri = _resolve_uri(str(raw_uri), manifest_uri)
        data = _read_uri(uri, args.timeout)
        _verify_blob(data, spec, layer)
        blobs[layer] = data.decode("utf-8")

    overlays: dict[str, str] = {}
    for name, spec in sorted((manifest.get("overlays") or {}).items()):
        if not isinstance(spec, dict):
            raise BootstrapError(f"manifest overlay invalid: {name}")
        raw_uri = spec.get("url") or spec.get("uri") or spec.get("key")
        if not raw_uri:
            raise BootstrapError(f"manifest overlay uri missing: {name}")
        uri = _resolve_uri(str(raw_uri), manifest_uri)
        data = _read_uri(uri, args.timeout)
        _verify_blob(data, spec, name)
        overlays[str(name)] = data.decode("utf-8")

    ctx = _context(args)
    session_path = agent_dir / "session.json"
    receipt_path = agent_dir / "sync-receipt.json"
    agent_path = agent_dir / "agent.md"
    old = agent_path.read_text(encoding="utf-8") if agent_path.exists() else ""
    if old:
        if _has_layer(old, "l1"):
            l1 = _extract_layer(old, "l1")
            document = old
        else:
            l1 = _legacy_l1(old)
            document = _wrap("l1", l1)
        l1_sha256 = hashlib.sha256(_wrap("l1", l1).encode()).hexdigest()
    else:
        l1 = _initial_l1(ctx)
        l1_sha256 = hashlib.sha256(_wrap("l1", l1).encode()).hexdigest()
        document = _wrap("l1", l1)
    document = _replace_layer(document, "l2", blobs["l2"])
    document = _replace_layer(document, "l3", blobs["l3"])
    document = re.sub(r"<!--\s*OVERLAY_[A-Z0-9_]+:BEGIN\s*-->.*?<!--\s*OVERLAY_[A-Z0-9_]+:END\s*-->\s*", "", document, flags=re.DOTALL)
    for name, text in sorted(overlays.items()):
        document = document.rstrip() + "\n\n" + _wrap_marker(f"OVERLAY_{name.upper()}", text) + "\n"
    l1_preserved = bool(old) and l1_sha256 == hashlib.sha256(
        _wrap("l1", _extract_layer(document, "l1")).encode()
    ).hexdigest()

    session = {
        "schema": SCHEMA_SESSION,
        **ctx,
        "index_version": index_json.get("version"),
        "l2_version": manifest.get("layers", {}).get("l2", {}).get("version"),
        "l3_version": manifest.get("layers", {}).get("l3", {}).get("version"),
        "overlays": {
            name: str((manifest.get("overlays") or {}).get(name, {}).get("version") or "")
            for name in overlays
        },
    }
    receipt = {
        "schema": SCHEMA_RECEIPT,
        "index_uri": index_uri,
        "index_version": index_json.get("version"),
        "manifest_uri": manifest_uri,
        "l1_preserved": l1_preserved,
        "l1_sha256": l1_sha256,
        "l2_sha256": hashlib.sha256(blobs["l2"].encode()).hexdigest(),
        "l3_sha256": hashlib.sha256(blobs["l3"].encode()).hexdigest(),
        "overlays": {
            name: hashlib.sha256(text.encode("utf-8")).hexdigest()
            for name, text in overlays.items()
        },
        "context_kind": ctx["context_kind"],
        "session_id": ctx["session_id"],
        "updated_at": util.now_display(),
    }
    if args.dry_run:
        util.emit({"ok": True, "dry_run": True, "agent_dir": str(agent_dir), "session": session, "receipt": receipt})
        return util.EXIT_OK

    agent_dir.mkdir(parents=True, exist_ok=True)
    targets = (agent_path, session_path, receipt_path)
    before = {
        path: path.read_text(encoding="utf-8") if path.is_file() else None
        for path in targets
    }
    try:
        util.atomic_write(agent_path, document, 0o600)
        util.atomic_write_json(session_path, session, 0o600)
        util.atomic_write_json(receipt_path, receipt, 0o600)
        if agent_path.read_text(encoding="utf-8") != document:
            raise BootstrapError(
                "local agent.md readback differs after write",
                code="LOCAL_READBACK_MISMATCH",
                stage="local_readback",
            )
        if util.read_json(session_path) != session:
            raise BootstrapError(
                "local session.json readback differs after write",
                code="LOCAL_READBACK_MISMATCH",
                stage="local_readback",
            )
        if util.read_json(receipt_path) != receipt:
            raise BootstrapError(
                "local sync-receipt.json readback differs after write",
                code="LOCAL_READBACK_MISMATCH",
                stage="local_readback",
            )
    except Exception as exc:
        rollback_targets = [str(path) for path in targets]
        try:
            for path, original in before.items():
                if original is None:
                    path.unlink(missing_ok=True)
                else:
                    util.atomic_write(path, original, 0o600)
            restored = all(
                (not path.exists() if original is None else path.is_file() and path.read_text(encoding="utf-8") == original)
                for path, original in before.items()
            )
        except Exception as rollback_exc:
            failure = BootstrapError(
                "local sync failed and rollback could not be completed",
                code="ROLLBACK_FAILED",
                stage="rollback",
            )
            failure.rollback = {
                "attempted": True,
                "status": "FAILED",
                "targets": rollback_targets,
                "error": str(rollback_exc),
            }
            raise failure from rollback_exc
        if not restored:
            failure = BootstrapError(
                "local sync failed and rollback verification failed",
                code="ROLLBACK_FAILED",
                stage="rollback",
            )
            failure.rollback = {
                "attempted": True,
                "status": "FAILED",
                "targets": rollback_targets,
                "error": "restored bytes do not match the pre-write snapshot",
            }
            raise failure from exc
        rollback = {
            "attempted": True,
            "status": "RESTORED",
            "targets": rollback_targets,
        }
        if isinstance(exc, BootstrapError):
            exc.rollback = rollback
            raise
        failure = BootstrapError(
            f"local sync failed: {type(exc).__name__}: {exc}",
            stage="bootstrap",
        )
        failure.rollback = rollback
        raise failure from exc
    util.emit({"ok": True, "dry_run": False, "agent": str(agent_path), "session": str(session_path), "receipt": receipt})
    return util.EXIT_OK
