"""Read-only knowledge discovery and reuse analysis (PRD-0066).

The tool scans a task directory for tools, scripts, configs, logs and
attachments, computes their SHA-256, and produces review candidates together
with a flat relation graph and reuse statistics.

Hard boundaries:

* every candidate is ``pending_review``; nothing is written to 8091/ark-kb;
* reuse lookup only performs ``GET /v1/search``;
* a missing knowledge service degrades to ``unknown`` and keeps an
  ``extraction_gap`` instead of inventing a reuse result.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable, Optional

SCHEMA = "ark.knowledge-discovery.v1"
STATUS_PENDING = "pending_review"
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".mypy_cache", ".pytest_cache"}
SCRIPT_EXT = {".py", ".ps1", ".sh", ".bat", ".cmd", ".js", ".ts"}
CONFIG_EXT = {".json", ".yaml", ".yml", ".ini", ".toml", ".cfg", ".conf", ".env"}
LOG_EXT = {".log", ".out", ".err"}
TOOL_EXT = {".exe", ".bin", ".zip", ".tar", ".tgz", ".gz", ".7z", ".msi", ".deb", ".rpm", ".xz"}
TEXT_EXT = SCRIPT_EXT | CONFIG_EXT | LOG_EXT | {".md", ".txt", ".csv"}
PROJECT_TOKENS = {
    "arcs": ("arcs", "csk6012"),
    "dooya": ("dooya", "杜亚"),
    "venus": ("venus", "venusws63"),
    "mars": ("mars", "csk3022"),
    "t2a": ("t2a",),
    "t2b": ("t2b",),
    "csk7": ("csk7", "csk6007"),
    "telink": ("telink",),
}
TOOL_TOKENS = ("burn", "burner", "cskburn", "uart_burn", "ott", "ota", "lstest", "usbtree", "usb-tree")


class DiscoveryError(RuntimeError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail

    def as_dict(self) -> dict[str, Any]:
        return {"ok": False, "code": self.code, "detail": self.detail}


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _classify(path: Path, relative: str) -> str:
    suffix = path.suffix.lower()
    parts = {item.lower() for item in Path(relative).parts[:-1]}
    if suffix in SCRIPT_EXT:
        return "script"
    if suffix in CONFIG_EXT:
        return "config"
    if suffix in LOG_EXT:
        return "log"
    if suffix in TOOL_EXT or "tools" in parts or "bin" in parts:
        return "tool"
    return "attachment"


def _base_confidence(kind: str, size: int) -> float:
    base = {"tool": 0.8, "script": 0.6, "config": 0.6, "log": 0.4, "attachment": 0.4}.get(kind, 0.3)
    if size <= 0:
        base = min(base, 0.2)
    return base


def _tokens(text: str) -> set[str]:
    return {token for token in re.split(r"[^0-9A-Za-z_\-\.]+", text.lower()) if token}


def _suggest(relative: str, text_sample: str) -> tuple[dict[str, Any], list[str]]:
    haystack = f"{relative} {text_sample}".lower()
    projects = sorted(name for name, tokens in PROJECT_TOKENS.items() if any(token in haystack for token in tokens))
    tools = sorted({name for name in TOOL_TOKENS if name in haystack})
    gaps: list[str] = []
    suggested = {
        "project": projects[0] if len(projects) == 1 else None,
        "projects": projects,
        "tools": tools,
        "device": next((item for item in ("t2a", "t2b") if item in projects), None),
    }
    if not projects:
        gaps.append("PROJECT_UNKNOWN")
    elif len(projects) > 1:
        gaps.append("PROJECT_AMBIGUOUS")
    if not tools and any(token in haystack for token in ("tool", "burn", "flash", "串口")):
        gaps.append("TOOL_NAME_UNCONFIRMED")
    return suggested, gaps


def _read_sample(path: Path, size: int) -> str:
    if path.suffix.lower() not in TEXT_EXT or size > 2 * 1024 * 1024:
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:4000]
    except OSError:
        return ""


def _search(
    knowledge_api: str,
    query: str,
    *,
    timeout: float,
    top: int = 3,
) -> dict[str, Any]:
    endpoint = knowledge_api.rstrip("/") + "/v1/search?" + urllib.parse.urlencode({"q": query, "top": top})
    request = urllib.request.Request(
        endpoint,
        headers={
            "x-ark-contract-version": "2.0.0",
            "x-ark-client-version": "2.0.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return {"ok": False, "code": "REUSE_LOOKUP_UNAVAILABLE", "detail": f"{type(exc).__name__}: {exc}"}
    if not isinstance(payload, dict):
        return {"ok": False, "code": "REUSE_LOOKUP_UNAVAILABLE", "detail": "search response is not an object"}
    hits = payload.get("hits") if isinstance(payload.get("hits"), list) else []
    return {
        "ok": True,
        "freshness": payload.get("freshness"),
        "hits": [
            {
                "id": hit.get("id"),
                "title": hit.get("title"),
                "status": hit.get("status"),
                "validation_status": hit.get("validation_status"),
                "score": hit.get("score"),
            }
            for hit in hits
            if isinstance(hit, dict)
        ],
    }


def _walk(root: Path) -> Iterable[Path]:
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(item for item in dirs if item not in SKIP_DIRS)
        for name in sorted(files):
            path = Path(current) / name
            yield path


def discover(
    root: str | Path,
    *,
    task_id: str = "",
    knowledge_api: str = "",
    reuse: bool = True,
    reuse_limit: int = 20,
    timeout: float = 5.0,
) -> dict[str, Any]:
    base = Path(root).expanduser().resolve()
    if not base.is_dir():
        raise DiscoveryError("BLOCKED_DISCOVERY_ROOT", f"目录不存在：{base}")
    task = str(task_id or base.name)
    candidates: list[dict[str, Any]] = []
    relations: list[dict[str, Any]] = []
    samples: dict[str, str] = {}
    file_count = 0
    for path in _walk(base):
        if path.name in ("discovery.json",) and path.parent.name == "result":
            continue
        try:
            size = path.stat().st_size
            digest = _sha256(path)
        except OSError:
            continue
        relative = path.relative_to(base).as_posix()
        kind = _classify(path, relative)
        sample = _read_sample(path, size)
        suggested, gaps = _suggest(relative, sample)
        candidate = {
            "id": f"disc-{digest[:12]}-{re.sub(r'[^a-z0-9]+', '-', path.stem.lower()).strip('-')[:32]}",
            "kind": kind,
            "name": path.name,
            "path": relative,
            "sha256": digest,
            "bytes": size,
            "confidence": _base_confidence(kind, size),
            "pending_review": True,
            "status": STATUS_PENDING,
            "source_refs": [
                {"type": "file", "path": relative, "sha256": digest, "bytes": size}
            ],
            "suggested": suggested,
            "extraction_gaps": gaps,
        }
        if size <= 0:
            candidate["extraction_gaps"] = sorted(set(gaps + ["EMPTY_FILE"]))
        candidates.append(candidate)
        samples[candidate["id"]] = sample
        relations.append(
            {
                "from": f"task:{task}",
                "to": f"candidate:{candidate['id']}",
                "type": "contains",
                "evidence": [{"path": relative, "sha256": digest}],
            }
        )
        file_count += 1

    by_name = {item["name"].lower(): item["id"] for item in candidates}
    for candidate in candidates:
        sample = samples.get(candidate["id"], "")
        if not sample:
            continue
        for name, target_id in by_name.items():
            if name == candidate["name"].lower() or len(name) < 4:
                continue
            if name in sample.lower():
                relations.append(
                    {
                        "from": f"candidate:{candidate['id']}",
                        "to": f"candidate:{target_id}",
                        "type": "references",
                        "evidence": [{"path": candidate["path"], "sha256": candidate["sha256"]}],
                    }
                )

    service = {"url": knowledge_api, "status": "NA-NOT-CONFIGURED" if not knowledge_api else "ok", "code": "NA"}
    lookups: dict[str, dict[str, Any]] = {}
    if reuse and knowledge_api:
        targets = [item for item in candidates if item["kind"] in ("tool", "script", "config")]
        for candidate in targets[: max(0, reuse_limit)]:
            query = Path(candidate["name"]).stem
            if len(query) < 3:
                continue
            if query not in lookups:
                lookups[query] = _search(knowledge_api, query, timeout=timeout)
            found = lookups[query]
            if not found.get("ok"):
                candidate["reuse"] = {"status": "unknown", "code": found.get("code"), "detail": found.get("detail")}
                candidate["extraction_gaps"] = sorted(set(candidate["extraction_gaps"] + ["REUSE_LOOKUP_UNAVAILABLE"]))
                service.update({"status": "unavailable", "code": found.get("code")})
                continue
            hits = list(found.get("hits") or [])
            status = "known" if hits else "new"
            candidate["reuse"] = {"status": status, "hits": hits, "query": query}
    for candidate in candidates:
        if "reuse" not in candidate:
            candidate["reuse"] = {"status": "unknown", "code": "REUSE_NOT_CHECKED"}

    reuse_counts = {"known": 0, "new": 0, "unknown": 0}
    pending_gaps = 0
    for candidate in candidates:
        status = str((candidate.get("reuse") or {}).get("status") or "unknown")
        reuse_counts[status if status in reuse_counts else "unknown"] += 1
        if candidate.get("extraction_gaps"):
            pending_gaps += 1
    if lookups and all(item.get("ok") for item in lookups.values()):
        service.update({"status": "ok", "code": "OK", "queries": len(lookups)})

    return {
        "schema": SCHEMA,
        "ok": True,
        "generated_at": _now(),
        "task_id": task,
        "root": str(base),
        "service": service,
        "summary": {
            "files": file_count,
            "candidates": len(candidates),
            "pending_review": len(candidates),
            "with_gaps": pending_gaps,
            "reuse": reuse_counts,
        },
        "candidates": candidates,
        "relations": relations,
        "reuse": {"counts": reuse_counts, "queries": len(lookups)},
        "writes": {"knowledge_entries": 0, "promotions": 0, "review_state_changes": 0},
        "boundaries": [
            "read-only: discovery never uploads, promotes or edits ark-kb",
            "every candidate requires human review before any knowledge write",
            "unknown service or missing metadata stays as extraction_gaps",
        ],
    }


def run(args: Any) -> int:
    from . import util
    try:
        root = getattr(args, "task_dir", None) or getattr(args, "root", None)
        report = discover(
            root,
            task_id=str(getattr(args, "task_id", "") or ""),
            knowledge_api=str(getattr(args, "knowledge_api", "") or os.environ.get("ARK_KNOWLEDGE_API", "")),
            reuse=not bool(getattr(args, "no_reuse", False)),
            reuse_limit=int(getattr(args, "reuse_limit", 20)),
            timeout=float(getattr(args, "timeout", 5.0)),
        )
    except DiscoveryError as exc:
        util.emit(exc.as_dict())
        return util.EXIT_FAIL
    out = getattr(args, "out", None)
    if out:
        util.atomic_write_json(Path(out).expanduser(), report)
    util.emit(report)
    return util.EXIT_OK
