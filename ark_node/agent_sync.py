"""智能体说明同步器。

平台模式：读取 Multica agent instructions，保留 TIER1，替换 ARK_RULES。
本地模式：复用 bootstrap 写 agent.md。
默认只读；--apply 才写平台或本地文件。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import bootstrap, context as context_mod, identity, util

SCHEMA_RECEIPT = "ark.agent-sync-receipt.v1"
DEFAULT_INDEX = "https://listenai-test-internal.oss-cn-beijing.aliyuncs.com/noahsark/index.json"
CORE_REPOS = ("ark-kb", "ark-node", "lstest", "burner")

TIER1_RE = re.compile(r"<!--\s*TIER1:BEGIN\s*-->.*?<!--\s*TIER1:END\s*-->", re.DOTALL)
ARK_RE = re.compile(r"<!--\s*ARK_RULES:BEGIN\s*-->.*?<!--\s*ARK_RULES:END\s*-->", re.DOTALL)
RULESET_RE = re.compile(r"<!--\s*ruleset\s+(\S+)([^>]*)-->")
ATTR_RE = re.compile(r"([A-Za-z0-9_]+)=([^\s>]+)")
LEGACY_PRESERVE_MARKERS = ("ARK_LOCAL", "ARK_ENDPOINTS")
LEGACY_SELF_SYNC_HEADING_RE = re.compile(r"(?m)^##[ \t]+自更新[ \t]*\r?$")
SECTION_HEADING_RE = re.compile(r"(?m)^##[ \t]+")
AGENT_RULES_TOKEN = "agent-rules.json"
DESCRIPTION_RULESET_RE = re.compile(r"\u4f53\u7cfb\u89c4\u5219\u96c6\s+([^\s\uff0c,\u3002;\uff1b\uff08\uff09)]+)")
DESCRIPTION_INDEX_RE = re.compile(r"\bindex\s+([0-9]+(?:\.[0-9]+)*)", re.IGNORECASE)
DESCRIPTION_RULESET_TOKEN = "\u4f53\u7cfb\u89c4\u5219\u96c6"
LEGACY_SELF_SYNC_END = "<!-- TIER1:END -->"


class SyncError(RuntimeError):
    def __init__(
        self,
        code: str,
        detail: str,
        *,
        stage: str = "preflight",
        target: str | None = None,
        expected: Any = None,
        actual: Any = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.stage = stage
        self.target = target
        self.expected = expected
        self.actual = actual
        self.retryable = retryable

    def as_dict(self, attempts: int = 1) -> dict[str, Any]:
        return {
            "code": self.code,
            "stage": self.stage,
            "target": self.target,
            "expected": self.expected,
            "actual": self.actual,
            "retryable": self.retryable,
            "attempts": attempts,
            "detail": self.detail,
        }


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def render_description(current: str, version: str, agent_name: str = "") -> tuple[str, dict[str, Any]]:
    """Return a canonical description and metadata without deleting identity text."""
    original = (current or "").strip()
    text = original
    has_ruleset = bool(DESCRIPTION_RULESET_RE.search(text))
    has_index = bool(DESCRIPTION_INDEX_RE.search(text))
    if not text:
        text = (
            f"{agent_name or 'NoahsArk agent'}\uff1b"
            f"{DESCRIPTION_RULESET_TOKEN} {version}\uff08index {version}\uff09\u3002"
        )
    else:
        if has_ruleset:
            text = DESCRIPTION_RULESET_RE.sub(
                f"{DESCRIPTION_RULESET_TOKEN} {version}", text, count=1
            )
        if has_index:
            text = DESCRIPTION_INDEX_RE.sub(f"index {version}", text, count=1)
        if not has_ruleset and not has_index:
            text = text.rstrip("\u3002.;\uff1b ") + (
                f"\uff1b{DESCRIPTION_RULESET_TOKEN} {version}\uff08index {version}\uff09\u3002"
            )
        elif has_ruleset and not has_index:
            text = DESCRIPTION_RULESET_RE.sub(
                f"{DESCRIPTION_RULESET_TOKEN} {version}\uff08index {version}\uff09",
                text,
                count=1,
            )
        elif not has_ruleset and has_index:
            text = text.rstrip("\u3002.;\uff1b ") + f"\uff1b{DESCRIPTION_RULESET_TOKEN} {version}\u3002"
    meta = {
        "changed": text != original,
        "has_ruleset": has_ruleset,
        "has_index": has_index,
        "original": original,
        "rendered": text,
    }
    return text, meta


def extract_block(text: str, marker: str) -> str | None:
    pattern = TIER1_RE if marker == "TIER1" else ARK_RE
    match = pattern.search(text)
    return match.group(0) if match else None


def wrap_block(marker: str, body: str) -> str:
    return f"<!-- {marker}:BEGIN -->\n{body.strip()}\n<!-- {marker}:END -->"


def replace_block(text: str, marker: str, block: str) -> str:
    pattern = TIER1_RE if marker == "TIER1" else ARK_RE
    if pattern.search(text):
        return pattern.sub(lambda _: block, text, count=1)
    return text.rstrip() + "\n\n" + block + "\n"


def parse_ruleset(block: str | None) -> tuple[str | None, dict[str, str]]:
    if not block:
        return None, {}
    match = RULESET_RE.search(block)
    if not match:
        return None, {}
    return match.group(1), dict(ATTR_RE.findall(match.group(2)))


def preserved_region(text: str) -> tuple[str | None, str | None]:
    """Return (kind, exact preserved text).

    New templates mark the per-agent area with TIER1. Existing platform agents
    predate that marker and instead carry ARK_RULES plus ARK_LOCAL /
    ARK_ENDPOINTS. In that case everything outside ARK_RULES is the preserved
    per-agent area, byte for byte.
    """
    tier1 = extract_block(text, "TIER1")
    if tier1:
        return "TIER1", tier1
    if extract_block(text, "ARK_RULES"):
        return "OUTSIDE_ARK_RULES", ARK_RE.sub("", text, count=1)
    return None, None


def legacy_self_sync_sections(block: str) -> list[dict[str, Any]]:
    """Locate ``## 自更新`` sections inside a TIER1 block.

    Only the legacy section that actually references ``agent-rules.json`` is
    removed later. Other ``##`` sections are left byte-for-byte untouched.
    """
    sections: list[dict[str, Any]] = []
    for match in LEGACY_SELF_SYNC_HEADING_RE.finditer(block):
        line_end = block.find("\n", match.end())
        search_from = len(block) if line_end == -1 else line_end + 1
        next_heading = SECTION_HEADING_RE.search(block, search_from)
        if next_heading:
            end = next_heading.start()
        else:
            marker = block.find(LEGACY_SELF_SYNC_END, search_from)
            end = marker if marker != -1 else len(block)
        sections.append(
            {
                "heading": match.group(0).strip(),
                "start": match.start(),
                "end": end,
                "mentions_agent_rules": AGENT_RULES_TOKEN in block[match.start():end],
            }
        )
    return sections


def apply_legacy_self_sync_migration(text: str, *, enabled: bool) -> tuple[str, dict[str, Any]]:
    """Detect and optionally remove the deprecated TIER1 self-sync section.

    The old platform template carried a ``## 自更新`` block that told every
    agent to poll ``noahsark/agent-rules.json``. The unified contract now lives
    in ``index.json#agent_instruction_sync``. Removing exactly that block keeps
    the rest of TIER1 byte-stable and avoids a chicken-and-egg bootstrap.
    """
    tier1 = extract_block(text, "TIER1")
    sections = legacy_self_sync_sections(tier1) if tier1 else []
    removed_sections: list[dict[str, Any]] = []
    if tier1 and enabled:
        removable = [item for item in sections if item["mentions_agent_rules"]]
        for item in sorted(removable, key=lambda value: value["start"], reverse=True):
            tier1 = tier1[: item["start"]] + tier1[item["end"] :]
            removed_sections.append(item)
            item["removed"] = True
        if removed_sections:
            text = TIER1_RE.sub(lambda _: tier1, text, count=1)

    for item in sections:
        item.setdefault("removed", False)

    old_ark = extract_block(text, "ARK_RULES") or ""
    ark_legacy = AGENT_RULES_TOKEN in old_ark
    pending = any(
        item["mentions_agent_rules"] and not item["removed"] for item in sections
    )
    info = {
        "legacy_self_sync_present": bool(sections) or ark_legacy,
        "legacy_self_sync_removed": bool(removed_sections) or ark_legacy,
        "legacy_self_sync_pending": pending,
        "legacy_self_sync_sections": sections,
    }
    return text, info


def render_instructions(
    current: str,
    *,
    version: str,
    l2: str,
    l3: str,
    l2_sha256: str,
    l3_sha256: str,
    overlays: dict[str, tuple[str, str]] | None = None,
    allow_repair: bool = False,
    allow_adopt: bool = False,
    agent_name: str = "",
    migrate_legacy_self_sync: bool = False,
) -> tuple[str, dict[str, Any]]:
    current, legacy_meta = apply_legacy_self_sync_migration(
        current, enabled=migrate_legacy_self_sync
    )
    preserved_kind, preserved = preserved_region(current)
    adopted = False
    generic = False
    if preserved is None:
        if current.strip() and not allow_adopt:
            raise SyncError(
                "UNSUPPORTED_AGENT_TEMPLATE",
                "instructions contain neither ARK_RULES nor TIER1; use --adopt-existing to adopt",
                stage="template",
            )
        if not allow_adopt:
            raise SyncError(
                "EMPTY_AGENT_TEMPLATE",
                "instructions are empty; use --adopt-existing to create a generic scaffold",
                stage="template",
            )
        if current.strip():
            current = wrap_block("TIER1", current) + "\n\n"
            adopted = True
            preserved_kind = "ADOPTED_TIER1"
        else:
            name = (agent_name or "NoahsArk Agent").strip()
            current = (
                wrap_block("TIER1", f"# {name}\n\n<!-- tier1_source=generic -->")
                + "\n\n"
            )
            generic = True
            preserved_kind = "GENERIC_TIER1"
        preserved = extract_block(current, "TIER1")
        if not preserved:
            raise SyncError("UNSUPPORTED_AGENT_TEMPLATE", "failed to build preserved region", stage="template")

    overlay_parts: list[str] = []
    domains: list[str] = []
    for name, (text, _digest) in sorted((overlays or {}).items()):
        domains.append(name)
        overlay_parts.append(wrap_block(f"OVERLAY_{name.upper()}", text))

    header = (
        f"<!-- ruleset {version} domains={','.join(domains) or 'generic'} "
        f"l2={l2_sha256[:12]} l3={l3_sha256[:12]} -->"
    )
    body = "\n\n".join(
        [header, wrap_block("L2_BASE", l2), wrap_block("L3_SYSTEM", l3), *overlay_parts]
    )
    new_ark = wrap_block("ARK_RULES", body)

    old_ark = extract_block(current, "ARK_RULES")
    old_version, _ = parse_ruleset(old_ark)
    if old_ark and old_version == version and old_ark != new_ark and not allow_repair:
        raise SyncError(
            "VERSION_COLLISION",
            "same release version but different ARK_RULES",
            stage="template",
            expected=sha256_text(old_ark),
            actual=sha256_text(new_ark),
        )

    rendered = replace_block(current, "ARK_RULES", new_ark)
    after_kind, after_preserved = preserved_region(rendered)
    if after_preserved != preserved:
        raise SyncError("PRESERVED_REGION_MUTATED", "preserved region changed during render", stage="template")
    return rendered, {
        "tier1_sha256": sha256_text(preserved),
        "tier1_preserved": True,
        "preserved_kind": preserved_kind,
        "preserved_sha256": sha256_text(preserved),
        "adopted_existing": adopted,
        "generic_scaffold": generic,
        "old_ruleset": old_version,
        **legacy_meta,
    }


def load_index(index_uri: str, timeout: float) -> dict[str, Any]:
    payload, _ = bootstrap._json_uri(bootstrap._index_json_uri(index_uri), timeout)
    return payload


def load_layers(index_uri: str, sync: dict[str, Any], timeout: float, retries: int = 3) -> dict[str, Any]:
    manifest_raw = str(sync.get("manifest_uri") or "").strip()
    if not manifest_raw:
        raise SyncError("BLOCKED_STALE_AGENT_LAYERS", "manifest_uri missing", stage="layers")
    manifest_uri = bootstrap._resolve_uri(manifest_raw, index_uri)
    manifest = _fetch_json(manifest_uri, timeout, retries)
    layers = manifest.get("layers")
    if not isinstance(layers, dict) or not isinstance(layers.get("l2"), dict) or not isinstance(layers.get("l3"), dict):
        raise SyncError("BLOCKED_STALE_AGENT_LAYERS", "manifest must contain l2 and l3", stage="layers")

    blobs: dict[str, str] = {}
    digests: dict[str, str] = {}
    for name in ("l2", "l3"):
        spec = layers[name]
        raw = spec.get("url") or spec.get("uri") or spec.get("key")
        if not raw:
            raise SyncError("BLOCKED_STALE_AGENT_LAYERS", f"{name} uri missing", stage="layers")
        uri = bootstrap._resolve_uri(str(raw), manifest_uri)
        data = _fetch_bytes(uri, timeout, retries)
        try:
            bootstrap._verify_blob(data, spec, name)
        except bootstrap.BootstrapError as exc:
            raise SyncError(
                "BLOCKED_STALE_AGENT_LAYERS",
                str(exc),
                stage="layers",
                target=name,
                expected=spec.get("sha256"),
                actual=hashlib.sha256(data).hexdigest(),
            ) from exc
        blobs[name] = data.decode("utf-8")
        digests[name] = hashlib.sha256(data).hexdigest()

    overlays: dict[str, tuple[str, str]] = {}
    for name, spec in sorted((manifest.get("overlays") or {}).items()):
        if not isinstance(spec, dict):
            raise SyncError("BLOCKED_STALE_AGENT_LAYERS", f"overlay {name} invalid", stage="layers")
        raw = spec.get("url") or spec.get("uri") or spec.get("key")
        if not raw:
            raise SyncError("BLOCKED_STALE_AGENT_LAYERS", f"overlay {name} uri missing", stage="layers")
        uri = bootstrap._resolve_uri(str(raw), manifest_uri)
        data = _fetch_bytes(uri, timeout, retries)
        try:
            bootstrap._verify_blob(data, spec, name)
        except bootstrap.BootstrapError as exc:
            raise SyncError("BLOCKED_STALE_AGENT_LAYERS", str(exc), stage="layers", target=name) from exc
        overlays[name] = (data.decode("utf-8"), hashlib.sha256(data).hexdigest())

    return {
        "manifest_uri": manifest_uri,
        "manifest": manifest,
        "l2": blobs["l2"],
        "l3": blobs["l3"],
        "l2_sha256": digests["l2"],
        "l3_sha256": digests["l3"],
        "overlays": overlays,
        "version": str(manifest.get("version") or ""),
    }


def _fetch_bytes(uri: str, timeout: float, retries: int) -> bytes:
    return _retry(lambda: bootstrap._read_uri(uri, timeout), retries, f"read {uri}")


def _fetch_json(uri: str, timeout: float, retries: int) -> dict[str, Any]:
    return _retry(lambda: bootstrap._json_uri(uri, timeout)[0], retries, f"read {uri}")


def _retry(fn: Callable[[], Any], retries: int, label: str) -> Any:
    attempts = max(1, int(retries))
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except SyncError as exc:
            if not exc.retryable:
                raise
            last = exc
            if attempt == attempts:
                break
            time.sleep(min(10.0, 2.0 * attempt))
        except Exception as exc:  # noqa: BLE001 - 网络类错误统一重试
            last = exc
            if attempt == attempts:
                break
            time.sleep(min(10.0, 2.0 * attempt))
    raise SyncError(
        "FAILED_RETRY_EXHAUSTED",
        f"{label}: {type(last).__name__}: {last}",
        stage="network",
        retryable=True,
    ) from last


def collect_repo_pins(index: dict[str, Any]) -> dict[str, str]:
    pins: dict[str, str] = {}

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            ident = str(value.get("id") or "")
            if value.get("kind") == "git" or ident.startswith("git."):
                name = ident.split(".", 1)[1] if "." in ident else ident
                commit = value.get("commit") or value.get("source_commit")
                if name and commit:
                    pins[name] = str(commit)
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(index.get("items") or [])
    top = index.get("git") or {}
    repo = str(top.get("repo") or "")
    if repo and top.get("commit"):
        pins.setdefault(repo.rsplit("/", 1)[-1], str(top["commit"]))
    return pins


def repo_gate(
    index: dict[str, Any],
    repos_root: Path,
    required: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    pins = collect_repo_pins(index)
    wanted = list(required or CORE_REPOS)
    result: dict[str, Any] = {}
    blockers: list[dict[str, Any]] = []
    for name in wanted:
        pin = pins.get(name)
        if not pin:
            result[name] = {"pin": None, "path": str(repos_root / name), "before": None, "status": "UNPINNED"}
            blockers.append(
                SyncError(
                    "BLOCKED_REPO_UNPINNED",
                    f"{name} has no index pin",
                    stage="repo_gate",
                    target=name,
                ).as_dict()
            )
            continue
        path = repos_root / name
        item: dict[str, Any] = {"pin": pin, "path": str(path), "before": None, "status": "missing"}
        if (path / ".git").exists():
            proc = subprocess.run(
                ["git", "-C", str(path), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            head = proc.stdout.strip() if proc.returncode == 0 else None
            item["before"] = head
            if head and (head.startswith(pin) or pin.startswith(head)):
                item["status"] = "OK"
            else:
                item["status"] = "STALE"
        if item["status"] != "OK":
            blockers.append(
                SyncError(
                    "BLOCKED_STALE_REPO",
                    f"{name} not aligned to pin",
                    stage="repo_gate",
                    target=name,
                    expected=pin,
                    actual=item["before"],
                ).as_dict()
            )
        result[name] = item
    return {"pins": pins, "repos": result, "blockers": blockers}


def _transient(detail: str) -> bool:
    text = str(detail or "").lower()
    return any(
        token in text
        for token in ("timeout", "timed out", "connection", "temporarily", "429", "502", "503", "504", "reset by peer")
    )


def _multica_base(bin_path: str, workspace_id: str) -> list[str]:
    return [bin_path, "--workspace-id", workspace_id, "agent"]


def multica_get(bin_path: str, workspace_id: str, agent_id: str, timeout: float, retries: int) -> dict[str, Any]:
    def call() -> dict[str, Any]:
        result = subprocess.run(
            [*_multica_base(bin_path, workspace_id), "get", agent_id, "--output", "json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[:300]
            raise SyncError(
                "FAILED_PLATFORM_GET",
                detail,
                stage="platform_read",
                target=agent_id,
                retryable=_transient(detail),
            )
        payload = json.loads(result.stdout)
        agent = payload.get("agent", payload) if isinstance(payload, dict) else payload
        if not isinstance(agent, dict):
            raise SyncError("FAILED_PLATFORM_GET", "agent payload invalid", stage="platform_read")
        return agent

    agent = _retry(call, retries, f"multica get {agent_id}")
    if str(agent.get("id") or "") != agent_id:
        raise SyncError(
            "BLOCKED_CONTEXT_MISMATCH",
            "multica returned different agent id",
            stage="platform_read",
            expected=agent_id,
            actual=agent.get("id"),
        )
    return agent


def multica_update(
    bin_path: str,
    workspace_id: str,
    agent_id: str,
    instructions: str,
    timeout: float,
    retries: int,
    description: str | None = None,
) -> None:
    def call() -> None:
        command = [
            *_multica_base(bin_path, workspace_id),
            "update",
            agent_id,
            "--instructions",
            instructions,
        ]
        if description is not None:
            command.extend(["--description", description])
        command.extend(["--output", "json"])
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
            raise SyncError(
                "FAILED_PLATFORM_UPDATE",
                detail,
                stage="platform_write",
                target=agent_id,
                retryable=_transient(detail),
            )

    _retry(call, retries, f"multica update {agent_id}")


def agent_instructions(agent: dict[str, Any]) -> str:
    return str(agent.get("instructions") or agent.get("instruction") or "")


def _receipt_root(args: argparse.Namespace) -> Path:
    return Path(
        args.receipt_dir
        or os.environ.get("ARK_RECEIPT_DIR")
        or (Path.home() / ".ark" / "receipts")
    ).expanduser()


def _backup_root(args: argparse.Namespace) -> Path:
    return Path(
        args.backup_dir
        or os.environ.get("ARK_AGENT_BACKUP_DIR")
        or (Path.home() / ".ark" / "agent-backups")
    ).expanduser()


def write_receipt(args: argparse.Namespace, context: dict[str, Any], receipt: dict[str, Any]) -> Path:
    root = _receipt_root(args)
    ident = context.get("agent_id") or context.get("session_id") or "local"
    folder = root / str(context.get("workspace_id") or "local") / str(ident)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = folder / f"{stamp}-{os.getpid()}.json"
    util.atomic_write_json(path, receipt, 0o600)
    util.atomic_write_json(folder / "latest.json", receipt, 0o600)
    return path


def _service_status(index: dict[str, Any]) -> dict[str, Any]:
    services = index.get("services")
    if isinstance(services, dict):
        return services
    if isinstance(services, list):
        return {str(item.get("id") or i): item for i, item in enumerate(services)}
    return {}


def sync_platform(args: argparse.Namespace) -> int:
    env = dict(os.environ)
    if args.workspace_id:
        env["ARK_WORKSPACE_ID"] = args.workspace_id
    if args.agent_id:
        env["ARK_AGENT_ID"] = args.agent_id
    if args.run_id:
        env["ARK_RUN_ID"] = args.run_id
    context = context_mod.detect(explicit="platform", env=env)
    workspace_id = str(context["workspace_id"])
    agent_id = str(context["agent_id"])

    index_uri = str(args.index_uri or os.environ.get("ARK_INDEX_URI") or DEFAULT_INDEX)
    index = load_index(index_uri, args.timeout)
    sync = index.get("agent_instruction_sync") or {}
    if not isinstance(sync, dict) or sync.get("schema") != "ark.agent-instruction-sync.v1":
        raise SyncError("BLOCKED_SYNC_PROTOCOL", "agent_instruction_sync missing", stage="preflight")
    status = str(sync.get("status") or "")
    if args.apply and status != "available":
        raise SyncError(
            "BLOCKED_SYNC_PLANNED",
            f"agent_instruction_sync.status={status}; apply requires available",
            stage="preflight",
        )
    if args.apply and sync.get("enforce") is not True:
        raise SyncError(
            "BLOCKED_SYNC_NOT_ENFORCED",
            "agent_instruction_sync.enforce is not true; apply refused",
            stage="preflight",
        )

    layers = load_layers(index_uri, sync, args.timeout, args.retries)
    agent = multica_get(args.multica_bin, workspace_id, agent_id, args.timeout, args.retries)
    current = agent_instructions(agent)
    before_sha = sha256_text(current)
    rendered, meta = render_instructions(
        current,
        version=str(index.get("version") or ""),
        l2=layers["l2"],
        l3=layers["l3"],
        l2_sha256=layers["l2_sha256"],
        l3_sha256=layers["l3_sha256"],
        overlays=layers["overlays"],
        allow_repair=args.allow_repair,
        allow_adopt=bool(getattr(args, "adopt_existing", False)),
        agent_name=str(agent.get("name") or ""),
        migrate_legacy_self_sync=bool(getattr(args, "migrate_legacy_self_sync", False)),
    )
    after_sha = sha256_text(rendered)
    current_description = str(agent.get("description") or "")
    expected_description, description_meta = render_description(
        current_description,
        str(index.get("version") or ""),
        str(agent.get("name") or ""),
    )
    description_changed = expected_description != current_description

    if meta.get("legacy_self_sync_pending") and args.apply:
        raise SyncError(
            "BLOCKED_LEGACY_SELF_SYNC",
            "TIER1 still contains the deprecated agent-rules.json self-sync section; "
            "rerun with --migrate-legacy-self-sync",
            stage="template",
        )

    gate = {"repos": {}, "blockers": []}
    if not args.skip_repos:
        required = tuple(
            item.strip()
            for item in str(getattr(args, "required_repos", "") or "ark-kb,ark-node,lstest,burner").split(",")
            if item.strip()
        )
        gate = repo_gate(index, Path(args.repos_root).expanduser().resolve(), required)

    blockers = list(gate["blockers"])
    receipt = {
        "schema": SCHEMA_RECEIPT,
        "context_kind": context["context_kind"],
        "workspace_id": workspace_id,
        "agent_id": agent_id,
        "run_id": context.get("run_id"),
        "index_version": index.get("version"),
        "ruleset": str(index.get("version") or ""),
        "base_layers": {
            "version": layers["version"],
            "l2_sha256": layers["l2_sha256"],
            "l3_sha256": layers["l3_sha256"],
        },
        "overlays": {name: digest for name, (_text, digest) in layers["overlays"].items()},
        "instructions_before_sha256": before_sha,
        "instructions_after_sha256": after_sha,
        "description_before": current_description,
        "description_after": expected_description,
        "description_changed": description_changed,
        "description_has_version_marker": bool(
            description_meta["has_ruleset"] or description_meta["has_index"]
        ),
        "tier1_sha256": meta["tier1_sha256"],
        "tier1_preserved": meta["tier1_preserved"],
        "preserved_kind": meta["preserved_kind"],
        "preserved_sha256": meta["preserved_sha256"],
        "adopted_existing": meta["adopted_existing"],
        "generic_scaffold": meta["generic_scaffold"],
        "legacy_self_sync_present": meta["legacy_self_sync_present"],
        "legacy_self_sync_removed": meta["legacy_self_sync_removed"],
        "legacy_self_sync_pending": meta["legacy_self_sync_pending"],
        "legacy_self_sync_sections": meta["legacy_self_sync_sections"],
        "repos": gate["repos"],
        "services": _service_status(index),
        "attempts": 1,
        "status": "CHECK",
        "blockers": blockers,
        "updated_at": util.now_display(),
    }

    if blockers:
        receipt["status"] = "BLOCKED"
        if args.apply:
            path = write_receipt(args, context, receipt)
            util.emit({"ok": False, "mode": "apply", "receipt_path": str(path), **receipt})
            return util.EXIT_FAIL
        util.emit({"ok": False, "mode": "check", **receipt})
        return util.EXIT_FAIL

    if before_sha == after_sha and not description_changed:
        receipt["status"] = "PASS"
        receipt["description_updated"] = False
        util.emit({"ok": True, "skip": True, "reason": "already up to date", "receipt": receipt})
        return util.EXIT_OK

    if not args.apply:
        util.emit(
            {
                "ok": True,
                "mode": "check",
                "dry_run": True,
                "changed": True,
                "index_version": index.get("version"),
                "agent_id": agent_id,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
                "description_changed": description_changed,
                "description_after": expected_description,
                "repos": gate["repos"],
            }
        )
        return util.EXIT_OK

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_path = _backup_root(args) / workspace_id / agent_id / f"{stamp}-{os.getpid()}-before.md"
    util.atomic_write(backup_path, current, 0o600)

    attempts = 0
    baseline = current
    baseline_description = current_description
    target = rendered
    target_description = expected_description
    for attempts in range(1, args.retries + 1):
        live_agent = multica_get(args.multica_bin, workspace_id, agent_id, args.timeout, 1)
        live = agent_instructions(live_agent)
        live_description = str(live_agent.get("description") or "")
        if live != baseline or live_description != baseline_description:
            baseline = live
            baseline_description = live_description
            target, meta = render_instructions(
                live,
                version=str(index.get("version") or ""),
                l2=layers["l2"],
                l3=layers["l3"],
                l2_sha256=layers["l2_sha256"],
                l3_sha256=layers["l3_sha256"],
                overlays=layers["overlays"],
                allow_repair=args.allow_repair,
                allow_adopt=bool(getattr(args, "adopt_existing", False)),
                agent_name=str(agent.get("name") or ""),
                migrate_legacy_self_sync=bool(getattr(args, "migrate_legacy_self_sync", False)),
            )
            target_description, _ = render_description(
                live_description,
                str(index.get("version") or ""),
                str(agent.get("name") or ""),
            )
        multica_update(
            args.multica_bin,
            workspace_id,
            agent_id,
            target,
            args.timeout,
            1,
            description=target_description,
        )
        readback_agent = multica_get(args.multica_bin, workspace_id, agent_id, args.timeout, 1)
        readback = agent_instructions(readback_agent)
        readback_description = str(readback_agent.get("description") or "")
        if readback == target and readback_description == target_description:
            break
        if attempts < args.retries:
            time.sleep(min(5.0, 1.0 * attempts))
    else:
        multica_update(
            args.multica_bin,
            workspace_id,
            agent_id,
            current,
            args.timeout,
            1,
            description=current_description,
        )
        raise SyncError(
            "READBACK_MISMATCH",
            "instructions or description readback differs after update; rolled back",
            stage="readback",
            expected={
                "instructions_sha256": sha256_text(target),
                "description_sha256": sha256_text(target_description),
            },
            actual={
                "instructions_sha256": sha256_text(readback if 'readback' in locals() else ""),
                "description_sha256": sha256_text(
                    readback_description if 'readback_description' in locals() else ""
                ),
            },
        )

    receipt.update(
        {
            "status": "PASS",
            "attempts": attempts,
            "instructions_before_sha256": sha256_text(current),
            "instructions_after_sha256": sha256_text(readback),
            "description_before": current_description,
            "description_after": readback_description,
            "description_updated": readback_description != current_description,
            "backup_path": str(backup_path),
        }
    )
    path = write_receipt(args, context, receipt)
    util.emit({"ok": True, "mode": "apply", "receipt_path": str(path), **receipt})
    return util.EXIT_OK


def sync_local(args: argparse.Namespace) -> int:
    if not args.agent_dir:
        raise SyncError("BLOCKED_CONTEXT_MISSING", "--agent-dir required for local mode", stage="preflight")
    index_uri = str(args.index_uri or os.environ.get("ARK_INDEX_URI") or DEFAULT_INDEX)
    index = load_index(index_uri, args.timeout)
    sync = index.get("agent_instruction_sync") or {}
    if args.apply and str(sync.get("status") or "") != "available":
        raise SyncError(
            "BLOCKED_SYNC_PLANNED",
            f"agent_instruction_sync.status={sync.get('status')}; apply requires available",
            stage="preflight",
        )
    if args.apply and sync.get("enforce") is not True:
        raise SyncError(
            "BLOCKED_SYNC_NOT_ENFORCED",
            "agent_instruction_sync.enforce is not true; apply refused",
            stage="preflight",
        )
    gate = {"repos": {}, "blockers": []}
    if not args.skip_repos:
        required = tuple(
            item.strip()
            for item in str(getattr(args, "required_repos", "") or "ark-kb,ark-node,lstest,burner").split(",")
            if item.strip()
        )
        gate = repo_gate(index, Path(args.repos_root).expanduser().resolve(), required)
    if gate["blockers"] and args.apply:
        util.emit({"ok": False, "mode": "local", "status": "BLOCKED", "repos": gate["repos"], "blockers": gate["blockers"]})
        return util.EXIT_FAIL

    ns = argparse.Namespace(
        index_uri=index_uri,
        agent_dir=args.agent_dir,
        node=args.node,
        platform=args.local_platform or identity.detect_platform(),
        session_name=None,
        session_id=args.session_id,
        session_created_at=None,
        runtime=args.runtime,
        timeout=args.timeout,
        dry_run=not args.apply,
        json=True,
    )
    code = bootstrap.run(ns)
    if code == util.EXIT_OK and args.apply and not args.skip_receipt:
        receipt_path = Path(args.agent_dir).expanduser().resolve() / "sync-receipt.json"
        if receipt_path.is_file():
            receipt = util.read_json(receipt_path)
            if isinstance(receipt, dict):
                receipt["repos"] = gate["repos"]
                receipt["status"] = "PASS"
                receipt["blockers"] = []
                util.atomic_write_json(receipt_path, receipt, 0o600)
    return code


def run(args: argparse.Namespace) -> int:
    try:
        if args.mode == "platform":
            return sync_platform(args)
        return sync_local(args)
    except (SyncError, context_mod.ContextError, bootstrap.BootstrapError) as exc:
        if isinstance(exc, SyncError):
            payload = {"ok": False, **exc.as_dict()}
        else:
            payload = {"ok": False, "code": getattr(exc, "code", "FAILED"), "detail": str(exc)}
        util.emit(payload)
        return util.EXIT_FAIL
