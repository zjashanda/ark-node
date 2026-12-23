# Task-start knowledge preflight for executor agents.
#
# The preflight records what knowledge the node could see at task start, not
# what the agent claims it read.  A missing preflight blocks execution; an
# empty result is allowed but must be recorded as NO_KNOWLEDGE_HIT.

from __future__ import annotations

import argparse
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from . import util

SCHEMA = "ark.knowledge-preflight.v1"
RECEIPT_NAME = "knowledge-preflight.json"
CONTRACT_VERSION = "2.0.0"
CLIENT_VERSION = "2.0.0"
DEFAULT_API = os.environ.get("ARK_KNOWLEDGE_API", "http://10.11.63.42:8091")
QUERY_FIELDS = ("q", "project", "device", "firmware", "chip", "capability", "skill", "type")


class PreflightError(RuntimeError):
    def __init__(self, code: str, detail: str, payload: Any = None) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.payload = payload

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"ok": False, "code": self.code, "detail": self.detail}
        if self.payload is not None:
            result["payload"] = self.payload
        return result


def _now() -> str:
    return datetime.now().astimezone().replace(microsecond=0).isoformat()


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write(chr(10))
    os.replace(tmp, path)


def resolve_token(explicit: Optional[str] = None, token_file: Optional[str] = None) -> str:
    if explicit:
        return explicit.strip()
    env = str(os.environ.get("ARK_KNOWLEDGE_TOKEN") or "").strip()
    if env:
        return env
    path = token_file or os.environ.get("ARK_KNOWLEDGE_TOKEN_FILE")
    if path:
        try:
            return Path(path).expanduser().read_text(encoding="utf-8-sig").strip()
        except OSError as exc:
            raise PreflightError("BLOCKED_KB_UNAVAILABLE", "读取知识 token 失败: " + str(path)) from exc
    return ""


def _get_json(url: str, timeout: float, token: str) -> tuple[int, Any]:
    headers = {
        "Accept": "application/json",
        "X-Ark-Contract-Version": CONTRACT_VERSION,
        "X-Ark-Client-Version": CLIENT_VERSION,
        "X-Ark-Client-Id": "ark-node",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            raw = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read()
    except Exception as exc:  # noqa: BLE001
        raise PreflightError("BLOCKED_KB_UNAVAILABLE", "知识服务不可达: " + url) from exc
    try:
        return status, json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PreflightError("BLOCKED_KB_UNAVAILABLE", "知识服务响应不是 JSON: " + url) from exc


def _normalize_queries(queries: list[dict[str, Any]], filters: dict[str, str]) -> list[dict[str, str]]:
    normalized: list[dict[str, str]] = []
    clean_filters = {key: str(value).strip() for key, value in filters.items() if str(value or "").strip()}
    for item in queries:
        query = {key: str(value).strip() for key, value in item.items() if key in QUERY_FIELDS and str(value or "").strip()}
        if not query and clean_filters:
            query = dict(clean_filters)
        elif query and clean_filters:
            for key, value in clean_filters.items():
                query.setdefault(key, value)
        if query:
            normalized.append(query)
    if not normalized and clean_filters:
        normalized.append(dict(clean_filters))
    if not normalized:
        raise PreflightError("BLOCKED_KNOWLEDGE_PREFLIGHT", "至少需要一个查询条件")
    return normalized


def _hits(payload: dict[str, Any]) -> list[dict[str, Any]]:
    hits = payload.get("hits")
    return [item for item in hits if isinstance(item, dict)] if isinstance(hits, list) else []


def run(
    task_dir: str | Path,
    queries: list[dict[str, Any]],
    *,
    filters: Optional[dict[str, str]] = None,
    knowledge_api: Optional[str] = None,
    token: Optional[str] = None,
    token_file: Optional[str] = None,
    timeout: float = 15.0,
    require_fresh: bool = True,
    write: bool = True,
) -> dict[str, Any]:
    task = Path(task_dir).expanduser().resolve()
    if not task.is_dir():
        raise PreflightError("BLOCKED_WORKDIR_POLICY", "任务目录不存在: " + str(task))
    task_json = task / "task.json"
    if not task_json.is_file():
        raise PreflightError("TASK_JSON_MISSING", "缺少 task.json: " + str(task_json))

    normalized = _normalize_queries(queries, filters or {})
    api = (knowledge_api or DEFAULT_API).rstrip("/")
    resolved_token = resolve_token(token, token_file)

    status, health = _get_json(api + "/healthz", timeout, resolved_token)
    if status >= 400 or not isinstance(health, dict):
        raise PreflightError("BLOCKED_KB_UNAVAILABLE", "8091 healthz 返回 HTTP " + str(status), health)
    service_status = str(health.get("status") or "").strip().lower()
    if service_status not in ("ok", "degraded"):
        raise PreflightError("BLOCKED_KB_UNAVAILABLE", "8091 healthz status=" + (service_status or "unset"), health)

    freshness = str(health.get("freshness") or "unknown").strip().lower()
    warnings: list[str] = []
    if freshness != "fresh":
        if require_fresh:
            raise PreflightError("BLOCKED_KB_STALE", "知识库 freshness=" + freshness, health)
        warnings.append("KB_STALE_ALLOWED:" + freshness)
    degraded = health.get("degraded") or []
    if degraded:
        warnings.append("KB_DEGRADED:" + ",".join(str(item) for item in degraded))

    results: list[dict[str, Any]] = []
    entry_ids: list[str] = []
    citations: list[str] = []
    for query in normalized:
        params = dict(query)
        params.setdefault("top", "10")
        url = api + "/v1/search?" + urllib.parse.urlencode(params)
        search_status, payload = _get_json(url, timeout, resolved_token)
        if search_status >= 400 or not isinstance(payload, dict):
            code = "BLOCKED_KNOWLEDGE_PREFLIGHT" if search_status == 400 else "BLOCKED_KB_UNAVAILABLE"
            raise PreflightError(code, "8091 search 返回 HTTP " + str(search_status) + ": " + url, payload)
        hits = _hits(payload)
        ids = [str(hit.get("id")) for hit in hits if hit.get("id")]
        cites = [str(hit.get("citation")) for hit in hits if hit.get("citation")]
        if not cites:
            commit = str(payload.get("indexed_commit") or payload.get("commit") or "")[:12]
            cites = [("kb:" + entry + "@" + commit) if commit else ("kb:" + entry) for entry in ids]
        for entry in ids:
            if entry not in entry_ids:
                entry_ids.append(entry)
        for cite in cites:
            if cite not in citations:
                citations.append(cite)
        results.append(
            {
                "query": query,
                "hit": bool(ids),
                "count": int(payload.get("count") or len(hits)),
                "entry_ids": ids,
                "citations": cites,
                "freshness": payload.get("freshness") or freshness,
                "indexed_commit": payload.get("indexed_commit") or health.get("commit") or "",
            }
        )

    snapshot = {
        "schema": SCHEMA,
        "checked_at": _now(),
        "service": {
            "version": health.get("version") or "",
            "status": service_status,
            "freshness": freshness,
            "source_commit": health.get("source_commit") or health.get("commit") or "",
            "indexed_commit": health.get("indexed_commit") or health.get("commit") or "",
            "degraded": degraded,
            "entries": health.get("entries"),
        },
        "require_fresh": require_fresh,
        "queries": results,
        "entry_ids": entry_ids,
        "citations": citations,
        "status": "PASS" if entry_ids else "NO_KNOWLEDGE_HIT",
        "warnings": warnings,
    }

    receipt = task / "receipts" / RECEIPT_NAME
    if write:
        try:
            record = json.loads(task_json.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PreflightError("BAD_TASK_JSON", "task.json 无法读取") from exc
        record["knowledge_snapshot"] = snapshot
        record["updated_at"] = snapshot["checked_at"]
        _write_json(task_json, record)
        _write_json(receipt, snapshot)

    return {
        "ok": True,
        "schema": SCHEMA,
        "status": snapshot["status"],
        "task_dir": str(task),
        "receipt": str(receipt) if write else "",
        "snapshot": snapshot,
    }


def run_cli(args: argparse.Namespace) -> int:
    filters = {
        "project": getattr(args, "project", "") or "",
        "device": getattr(args, "device", "") or "",
        "firmware": getattr(args, "firmware", "") or "",
        "chip": getattr(args, "chip", "") or "",
        "capability": getattr(args, "capability", "") or "",
        "skill": getattr(args, "skill", "") or "",
        "type": getattr(args, "type", "") or "",
    }
    queries = [{"q": text} for text in (getattr(args, "queries", None) or []) if str(text).strip()]
    try:
        result = run(
            args.task_dir,
            queries,
            filters=filters,
            knowledge_api=args.knowledge_api,
            token=args.knowledge_token,
            token_file=args.knowledge_token_file,
            timeout=args.timeout,
            require_fresh=not args.allow_stale,
            write=not args.dry_run,
        )
    except PreflightError as exc:
        result = exc.as_dict()
        util.emit(result)
        return util.EXIT_FAIL
    if args.json:
        util.emit(result)
    else:
        print(result["status"] + " " + result["task_dir"] + " receipt=" + result["receipt"])
    return util.EXIT_OK