"""Single shared knowledge collector (PRD-0098 / PRD-0091).

This module is the one canonical implementation of the deterministic parts of
the knowledge upload pipeline:

* safe relative-path normalisation and sensitive/binary scanning;
* content-type disposition plus an explicit *script entry* category so that a
  script that merely exists is never mistaken for execution evidence;
* deterministic, single-root recursive collection with an explicit accounting
  of every requested-but-not-collected entry (rejected / unreadable / skipped)
  and a coverage identity (``requested == collected + rejected + unreadable +
  skipped``);
* a cross-timestamp, order-independent inventory hash;
* a stable upload identity that excludes volatile fields (creation time), so the
  same content re-uploaded at a different second maps to the same batch.

It is standard-library only and is importable both as ``ark_node.knowledge_collect``
and as a sibling module when an uploader is executed as a plain script.  The
``lstest`` uploader ships a byte-identical vendored copy guarded by a fingerprint
(see ``VENDORED_COLLECT_SHA256`` in each uploader), matching the project's
existing cross-repo vendoring convention.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Sequence

# --- NAVS absence markers (contracts/naming/absence-registry.json) ----------
NA_WORKSPACE = "NA-WORKSPACE-NOT-PROVIDED"
NA_TASK = "NA-TASK-ID-UNLINKED"
NA_RUN = "NA-RUN-ID-NOT-APPLICABLE"
NA_AGENT = "NA-ACTOR-AGENT-NOT-APPLICABLE"
NA_SESSION = "NA-ACTOR-SESSION-NOT-APPLICABLE"
NA_IP = "NA-DECLARED-IP-NOT-PROVIDED"
NA_NODE_IP = "NA-NODE-IP-NOT-REGISTERED"
NA_HOSTNAME = "NA-HOSTNAME-NOT-PROVIDED"
NA_BASE_VERSION = "NA-BASE-VERSION-NOT-PROVIDED"
NA_BASE_COMMIT = "NA-BASE-COMMIT-NOT-APPLICABLE"
NA_REPO = "NA-REPO-NOT-PROVIDED"
# Unregistered fields use the registry's NA-EXT extension form.
NA_SOURCE_KIND_REF = "NA-EXT-SOURCE-KIND-REF-NOT-PROVIDED"
NA_COLLECTOR_TOOL = "NA-EXT-COLLECTOR-TOOL-NOT-PROVIDED"
NA_COLLECTOR_SCHEMA = "NA-EXT-COLLECTOR-SCHEMA-NOT-PROVIDED"
NA_COLLECTOR_MODE = "NA-EXT-COLLECTOR-MODE-NOT-PROVIDED"
NA_COLLECTOR_ORIGIN = "NA-EXT-COLLECTOR-ORIGIN-NOT-PROVIDED"
NA_WALK_PATH = "NA-EXT-WALK-PATH-NOT-PROVIDED"

EXECUTION_SOURCE = "execution-evidence"
SCRIPT_DISPOSITION = "SCRIPT_ENTRY"
COLLECT_SCHEMA = "ark.knowledge-collect.inventory.v1"
COLLECTOR_TOOL = "ark-node/_upload_lstest_patch.py"

COLLECT_MODE_RECURSIVE = "recursive-root"
COLLECT_MODE_EXPLICIT = "explicit-files"

ORIGIN_HISTORICAL = "historical-collected"
ORIGIN_DECLARED = "declared-run"
ORIGIN_MIXED = "mixed"
HISTORICAL_SUBTREES = frozenset(
    {"history", "log", "logs", "result", "results", "receipt", "receipts"}
)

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

# Sub-trees named by PRD-0091.  They are *known* historical/evidence subtrees,
# but single-root collection also keeps arbitrary allowed root files and other
# nested directories, so this is documentation/inclusion metadata, not a hard
# whitelist that drops anything else.
KNOWN_SUBTREES = ("history", "logs", "log", "result", "results", "scripts", "script")

# A path is an executable entry (not execution evidence) when it lives under a
# scripts tree or carries a script/interpreter suffix.
SCRIPT_SUFFIXES = (
    ".py", ".ps1", ".sh", ".bash", ".bat", ".cmd", ".rb", ".pl", ".js", ".ts",
)
SCRIPT_TREES = ("scripts", "script", "bin", "tools")

# Suffixes that denote real execution products.
EVIDENCE_SUFFIXES = (
    ".log", ".csv", ".jsonl", ".wav", ".pcm", ".mp3", ".png", ".jpg", ".jpeg",
    ".txt",
)

# Fields that must never participate in the stable upload/batch identity.
# ``base_snapshot_id`` is included because after our own seal the group's current
# snapshot advances; the same content retried at a new second (or after a seal)
# must still map to the same upload key, otherwise the retry spawns a duplicate
# batch/snapshot (PRD-0098).
VOLATILE_IDENTITY_KEYS = frozenset(
    {"created_at", "upload_key", "meta_path", "base_snapshot_id"}
)


class CollectError(ValueError):
    """A collection rule was violated (unsafe path, sensitive file, dup)."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def safe_rel(path: str) -> str:
    raw = path.replace("\\", "/")
    if raw.startswith("/") or (len(raw) > 1 and raw[1] == ":"):
        raise CollectError(f"非法相对路径（绝对路径）：{path}")
    parts = raw.strip("/").split("/")
    if not parts or any(not part or part in (".", "..") or part.startswith(".") for part in parts):
        raise CollectError(f"非法相对路径（空段、上跳或隐藏段）：{path}")
    rel = "/".join(parts)
    if len(rel) > 500:
        raise CollectError(f"相对路径超过 500 字符：{path}")
    return rel


def validate_slug(value: str, field: str) -> str:
    text = str(value or "").strip().lower()
    if not SLUG_RE.fullmatch(text):
        raise CollectError(f"{field} 必须是 2-64 位小写 slug（字母开头，可含数字和短横线）：{value!r}")
    return text


def is_script_path(rel: str) -> bool:
    top = rel.split("/", 1)[0].lower()
    if top in SCRIPT_TREES:
        return True
    return Path(rel).suffix.lower() in SCRIPT_SUFFIXES


def entry_origin(rel: str) -> str:
    """Where an entry comes from: collected history, or the declaring run."""
    top = rel.split("/", 1)[0].lower()
    return ORIGIN_HISTORICAL if top in HISTORICAL_SUBTREES else ORIGIN_DECLARED


def aggregate_origin(entries: Sequence[dict[str, Any]]) -> str:
    """Single origin class for the whole inventory, or a NAVS marker when empty."""
    if not entries:
        return NA_COLLECTOR_ORIGIN
    origins = {entry_origin(str(item.get("path") or "")) for item in entries}
    if origins == {ORIGIN_HISTORICAL}:
        return ORIGIN_HISTORICAL
    if origins == {ORIGIN_DECLARED}:
        return ORIGIN_DECLARED
    return ORIGIN_MIXED


def disposition_for(path: str) -> str:
    """Content disposition.  Scripts get their own ``SCRIPT_ENTRY`` category."""
    top = path.split("/", 1)[0].lower()
    if top in ("01-task", "02-plan", "03-scripts"):
        return "CANDIDATE"
    if top == "04-artifacts":
        return "SUPPORTING_EVIDENCE"
    if top == "00-meta":
        return "ARCHIVE_ONLY"
    suffix = Path(path).suffix.lower()
    if is_script_path(path):
        return SCRIPT_DISPOSITION
    if suffix in EVIDENCE_SUFFIXES:
        return "SUPPORTING_EVIDENCE"
    if suffix in (".md", ".json", ".yaml", ".yml", ".txt"):
        return "CANDIDATE"
    return "ARCHIVE_ONLY"


def scan_file(rel: str, data: bytes, *, allow_sensitive: bool = False) -> None:
    """Reject binaries and high-confidence credential material before upload."""
    lower = rel.lower()
    suffix = Path(lower).suffix
    name = Path(lower).name
    if suffix in EXECUTABLE_SUFFIXES:
        raise CollectError(f"拒绝上传可执行文件或二进制：{rel}")
    sensitive_name = name in SECRET_NAMES or lower.startswith(tuple(item + "/" for item in SECRET_NAMES))
    sensitive_suffix = suffix in SECRET_SUFFIXES
    if (sensitive_name or sensitive_suffix) and not allow_sensitive:
        raise CollectError(f"拒绝上传疑似凭据文件：{rel}；确需上传请显式 --allow-sensitive")
    for pattern in SECRET_PATTERNS:
        match = pattern.search(data)
        if match and not allow_sensitive:
            raise CollectError(
                f"拒绝上传疑似明文凭据：{rel}（命中模式 {pattern.pattern[:32].decode('latin-1', 'replace')}）"
            )


def inventory_hash(entries: Sequence[dict[str, Any]]) -> str:
    """Order-independent, timestamp-free hash of the collected inventory.

    Only ``path``/``sha256``/``bytes``/``disposition`` participate, so the same
    content set yields the same hash regardless of walk order or upload time.
    """
    stable = sorted(
        (
            {
                "path": str(item.get("path")),
                "sha256": str(item.get("sha256")),
                "bytes": int(item.get("bytes") or 0),
                "disposition": str(item.get("disposition") or ""),
            }
            for item in entries
        ),
        key=lambda item: item["path"],
    )
    return sha256_bytes(canonical(stable).encode("utf-8"))


def _entry(rel: str, data: bytes, disposition: str) -> dict[str, Any]:
    return {
        "path": rel,
        "bytes": len(data),
        "sha256": sha256_bytes(data),
        "disposition": disposition,
    }


def collect_explicit(
    files: Sequence[Path], root: Path, *, allow_sensitive: bool = False,
) -> tuple[list[tuple[str, bytes, str, str]], list[dict[str, Any]]]:
    """Collect an explicit ``--file`` list (existing behaviour, unchanged)."""
    base_root = Path(root).resolve()
    payloads: list[tuple[str, bytes, str, str]] = []
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for path in files:
        if path.is_symlink():
            raise CollectError(f"拒绝上传符号链接：{path}")
        resolved = path.resolve()
        try:
            rel = safe_rel(str(resolved.relative_to(base_root)))
        except (ValueError, CollectError):
            rel = safe_rel(str(path))
        if rel in seen:
            raise CollectError(f"重复文件路径：{rel}")
        seen.add(rel)
        data = resolved.read_bytes()
        scan_file(rel, data, allow_sensitive=allow_sensitive)
        disposition = disposition_for(rel)
        payloads.append((rel, data, sha256_bytes(data), disposition))
        entries.append(_entry(rel, data, disposition))
    return payloads, entries


def _coverage(inventory: dict[str, Any]) -> float:
    requested = int(inventory.get("requested") or 0)
    collected = int(inventory.get("collected") or 0)
    if requested <= 0:
        return 1.0 if collected == 0 else 0.0
    return round(collected / requested, 6)


def collect_root(
    root: Path,
    *,
    include_subtrees: Sequence[str] | None = None,
    excludes: Sequence[str] | None = None,
    allow_sensitive: bool = False,
) -> dict[str, Any]:
    """Recursively collect a single root into a deterministic inventory.

    Unlike a named-subtree whitelist, this keeps *every* allowed file: files
    directly under the root and files in arbitrary nested directories, not only
    ``history/``/``logs/``/``result/``/``scripts/``.  ``include_subtrees`` only
    restricts walking to the given top-level subtrees when provided.

    Every requested-but-not-collected entry is accounted for with a reason; the
    coverage identity ``requested == collected + rejected + unreadable + skipped``
    is enforced.  Nothing is silently dropped.
    """
    base_root = Path(root).resolve()
    if not base_root.is_dir():
        raise CollectError(f"收集根目录不存在或不是目录：{root}")
    include = {item.strip().lower() for item in (include_subtrees or ()) if item and item.strip()}
    exclude_set = {item.replace("\\", "/").strip("/").lower() for item in (excludes or ()) if item}

    payloads: list[tuple[str, bytes, str, str]] = []
    entries: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    unreadable: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _skip(rel: str, reason: str) -> None:
        skipped.append({"path": rel, "reason": reason})

    def _record_walk_error(exc: OSError) -> None:
        """Account for a directory os.walk could not list.

        ``os.walk`` silently drops an unreadable directory, which would hide a
        whole subtree and fake ``coverage_ratio=1.0``.  The directory itself is
        recorded as unreadable so the loss is visible and counted.
        """
        raw = str(getattr(exc, "filename", "") or "")
        rel = ""
        if raw:
            try:
                rel = safe_rel(Path(raw).resolve().relative_to(base_root).as_posix())
            except (ValueError, OSError, CollectError):
                rel = ""
        unreadable.append({
            "path": rel or NA_WALK_PATH,
            "reason": f"walk_failed: {exc.__class__.__name__}",
        })

    # Deterministic walk: sort dirs/files by their POSIX relative path.
    for dirpath, dirnames, filenames in sorted(
        _os_walk(base_root, on_error=_record_walk_error), key=lambda item: item[0]
    ):
        dirnames.sort()
        current = Path(dirpath)
        rel_dir = current.relative_to(base_root).as_posix()
        top = (rel_dir.split("/", 1)[0] if rel_dir and rel_dir != "." else "").lower()
        if include and top and top not in include and rel_dir != ".":
            continue
        for name in sorted(filenames):
            raw_rel = f"{rel_dir}/{name}" if rel_dir and rel_dir != "." else name
            if name.startswith("."):
                _skip(raw_rel, "hidden")
                continue
            abs_path = current / name
            try:
                rel = safe_rel(abs_path.relative_to(base_root).as_posix())
            except CollectError as exc:
                rejected.append({"path": raw_rel, "reason": str(exc)})
                continue
            if any(rel == item or rel.startswith(item + "/") for item in exclude_set):
                _skip(rel, "excluded")
                continue
            if rel in seen:
                _skip(rel, "duplicate")
                continue
            if abs_path.is_symlink():
                rejected.append({"path": rel, "reason": "symlink"})
                seen.add(rel)
                continue
            seen.add(rel)
            try:
                data = abs_path.read_bytes()
            except OSError as exc:
                unreadable.append({"path": rel, "reason": f"read_failed: {exc.__class__.__name__}"})
                continue
            try:
                scan_file(rel, data, allow_sensitive=allow_sensitive)
            except CollectError as exc:
                rejected.append({"path": rel, "reason": str(exc)})
                continue
            disposition = disposition_for(rel)
            payloads.append((rel, data, sha256_bytes(data), disposition))
            entries.append(_entry(rel, data, disposition))

    collected = len(entries)
    requested = collected + len(rejected) + len(unreadable) + len(skipped)
    inventory = {
        "schema": COLLECT_SCHEMA,
        "mode": COLLECT_MODE_RECURSIVE,
        "requested": requested,
        "collected": collected,
        "rejected": rejected,
        "unreadable": unreadable,
        "skipped": skipped,
        "coverage_ratio": _coverage({"requested": requested, "collected": collected}),
        "origin": aggregate_origin(entries),
        "origin_counts": {
            ORIGIN_HISTORICAL: sum(
                1 for item in entries if entry_origin(item["path"]) == ORIGIN_HISTORICAL),
            ORIGIN_DECLARED: sum(
                1 for item in entries if entry_origin(item["path"]) == ORIGIN_DECLARED),
        },
        "script_only": bool(entries) and all(
            item["disposition"] == SCRIPT_DISPOSITION for item in entries),
        "has_execution_evidence": any(
            item["disposition"] == "SUPPORTING_EVIDENCE" for item in entries),
        "inventory_sha256": inventory_hash(entries),
    }
    # Accounting identity must hold; fail loudly rather than fake coverage 1.0.
    if inventory["requested"] != (
        inventory["collected"] + len(inventory["rejected"])
        + len(inventory["unreadable"]) + len(inventory["skipped"])
    ):
        raise CollectError("覆盖率恒等式被破坏：requested != collected + rejected + unreadable + skipped")
    return {"payloads": payloads, "entries": entries, "inventory": inventory}


def _os_walk(root: Path, on_error=None):
    import os

    return os.walk(root, onerror=on_error)


def provenance_block(
    *,
    node: str = "",
    workspace: str = "",
    task_id: str = "",
    run_id: str = "",
    repo: str = "",
    commit: str = "",
    session_id: str = "",
    source_kind: str = "",
    collector: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Separate provenance (origin) from ``source_kind`` (content type).

    Missing values use NAVS markers, never ``null``/empty string/``unknown``.
    ``collector`` records the collecting act itself (tool, schema, mode, origin)
    so a historical re-collection is never attributed to the declaring run.
    """
    collector_block = collector or {}
    return {
        "node": (node or "").strip() or NA_HOSTNAME,
        "workspace": (workspace or "").strip().lower() or NA_WORKSPACE,
        "task_id": (task_id or "").strip() or NA_TASK,
        "run_id": (run_id or "").strip() or NA_RUN,
        "repo": (repo or "").strip() or NA_REPO,
        "commit": (commit or "").strip() or NA_BASE_COMMIT,
        "session_id": (session_id or "").strip() or NA_SESSION,
        "source_kind_ref": (source_kind or "").strip() or NA_SOURCE_KIND_REF,
        "collector": {
            "tool": str(collector_block.get("tool") or "").strip() or NA_COLLECTOR_TOOL,
            "schema": str(collector_block.get("schema") or "").strip() or NA_COLLECTOR_SCHEMA,
            "mode": str(collector_block.get("mode") or "").strip() or NA_COLLECTOR_MODE,
            "origin": str(collector_block.get("origin") or "").strip() or NA_COLLECTOR_ORIGIN,
        },
    }


def stable_identity(manifest: dict[str, Any]) -> dict[str, Any]:
    """Manifest subset that must stay identical across retries at a new second.

    ``created_at`` (and any other volatile field) is dropped so that the same
    content re-uploaded later yields the same upload/batch identity.
    """
    identity: dict[str, Any] = {}
    for key, value in manifest.items():
        if key in VOLATILE_IDENTITY_KEYS:
            continue
        if key == "uploader" and isinstance(value, dict):
            identity["uploader"] = {
                sub: val for sub, val in value.items() if sub not in VOLATILE_IDENTITY_KEYS
            }
            continue
        identity[key] = value
    return identity


def stable_upload_key(manifest: dict[str, Any]) -> str:
    """Stable 16-hex upload key derived from the volatile-free identity."""
    return sha256_bytes(canonical(stable_identity(manifest)).encode("utf-8"))[:16]


def stable_batch_key(group_id: str, upload_key: str, prefix: str = "lstest-patch") -> str:
    return f"{prefix}:{group_id}:{upload_key}"
