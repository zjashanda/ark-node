#!/usr/bin/env python3
"""Migrate NoahsArk platform agents to index.json#agent_instruction_sync.

This tool is intentionally explicit:

* default is read-only (``--apply`` is required to write);
* markers define managed agents, but markerless NoahsArk-looking agents are
  included by default so a newly created agent cannot be skipped silently;
* each candidate is synced through ``python -m ark_node agent-sync``, never by
  string-replacing version numbers;
* dry-run prints the affected list before anything is changed.

Examples::

    python tools/migrate_agents.py
    python tools/migrate_agents.py --workspace-id 66f56c0f-69cd-43ef-b7c6-c582889dd600
    python tools/migrate_agents.py --apply
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ark_node.agent_sync import render_description  # noqa: E402

DEFAULT_SERVER = "https://lsagents.listenai.com"
DEFAULT_INDEX = "https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/noahsark/index.json"


def run_multica(bin_path: str, workspace_id: str | None, argv: list[str], timeout: float) -> Any:
    command = [bin_path]
    if workspace_id:
        command += ["--workspace-id", workspace_id]
    command += argv
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=os.environ.copy(),
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[:500]
        raise RuntimeError(f"multica {' '.join(argv[:3])} failed: {detail}")
    raw = (result.stdout or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"multica returned non-JSON: {raw[:200]}") from exc


def list_workspaces(bin_path: str, timeout: float) -> list[dict[str, Any]]:
    payload = run_multica(bin_path, None, ["workspace", "list", "--output", "json"], timeout)
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    for key in ("workspaces", "items", "data"):
        value = payload.get(key) if isinstance(payload, dict) else None
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    raise RuntimeError("workspace list payload is not a list")


def list_agents(bin_path: str, workspace_id: str, timeout: float) -> list[dict[str, Any]]:
    payload = run_multica(bin_path, workspace_id, ["agent", "list", "--output", "json"], timeout)
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    for key in ("agents", "items", "data"):
        value = payload.get(key) if isinstance(payload, dict) else None
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    raise RuntimeError(f"agent list payload is not a list for {workspace_id}")


def managed(agent: dict[str, Any]) -> bool:
    text = str(agent.get("instructions") or "")
    if "ARK_RULES:BEGIN" not in text and "TIER1:BEGIN" not in text:
        return False
    lowered = text.lower()
    return any(token in lowered for token in ("noahsark", "jinyiwei", "ark_rules", "锦衣卫"))


def legacy_candidate(agent: dict[str, Any]) -> bool:
    """Recognize NoahsArk agents created before ARK_RULES/TIER1.

    This is only used when the operator explicitly passes ``--include-legacy``;
    it never broadens the default batch migration.
    """
    text = str(agent.get("instructions") or "")
    name = str(agent.get("name") or "").strip().lower()
    if not text.strip():
        return False
    if name in ("mika", "mikark") or name.startswith(("锦衣卫", "翰林院", "bszheng-")):
        return True
    if any(token in name for token in ("工部", "户部", "兵部", "礼部")):
        return True
    lowered = text.lower()
    return "noahsark" in lowered and (
        "index.md" in lowered or "体系" in text or "锦衣卫" in text
    )


def legacy_section_present(agent: dict[str, Any]) -> bool:
    text = str(agent.get("instructions") or "")
    if "TIER1:BEGIN" in text:
        begin = text.find("<!-- TIER1:BEGIN -->")
        end = text.find("<!-- TIER1:END -->")
        shell = text[begin:end] if begin != -1 and end > begin else text
    else:
        begin = text.find("<!-- ARK_RULES:BEGIN -->")
        end = text.find("<!-- ARK_RULES:END -->")
        shell = (text[:begin] + text[end + len("<!-- ARK_RULES:END -->"):]
                 if begin != -1 and end != -1 else text)
    return "## 自更新" in shell and "agent-rules.json" in shell


def ruleset(agent: dict[str, Any]) -> str:
    text = str(agent.get("instructions") or "")
    marker = "<!-- ruleset "
    start = text.find(marker)
    if start == -1:
        return ""
    rest = text[start + len(marker) :]
    return rest.split()[0] if rest.split() else ""


def sync_one(
    *,
    bin_path: str,
    server_url: str,
    index_uri: str,
    workspace_id: str,
    agent_id: str,
    apply: bool,
    migrate_legacy: bool,
    allow_repair: bool,
    timeout: float,
    retries: int,
) -> dict[str, Any]:
    command = [
        sys.executable,
        "-m",
        "ark_node",
        "agent-sync",
        "--mode",
        "platform",
        "--workspace-id",
        workspace_id,
        "--agent-id",
        agent_id,
        "--index-uri",
        index_uri,
        "--multica-bin",
        bin_path,
        "--skip-repos",
        "--timeout",
        str(timeout),
        "--retries",
        str(retries),
    ]
    if apply:
        command.append("--apply")
    if migrate_legacy:
        command.append("--migrate-legacy-self-sync")
    if allow_repair:
        command.append("--allow-repair")
    env = os.environ.copy()
    env["MULTICA_SERVER_URL"] = server_url
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    result = subprocess.run(
        command,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(timeout * 4, 60.0),
        env=env,
    )
    payload: dict[str, Any] | None = None
    raw = (result.stdout or "").strip()
    if raw:
        try:
            candidate = json.loads(raw)
            if isinstance(candidate, dict):
                payload = candidate
        except json.JSONDecodeError:
            start = raw.find("{")
            end = raw.rfind("}")
            if start != -1 and end > start:
                try:
                    candidate = json.loads(raw[start : end + 1])
                    if isinstance(candidate, dict):
                        payload = candidate
                except json.JSONDecodeError:
                    payload = None
    if payload is None:
        payload = {
            "ok": False,
            "status": "PARSE_ERROR",
            "detail": ((result.stdout or "") + (result.stderr or ""))[-600:],
        }
    payload["returncode"] = result.returncode
    return payload


def update_description(
    *,
    bin_path: str,
    workspace_id: str,
    agent: dict[str, Any],
    version: str,
    timeout: float,
    apply: bool,
) -> str | None:
    description = str(agent.get("description") or "")
    if not version:
        return None
    new_description, meta = render_description(
        description,
        version,
        str(agent.get("name") or ""),
    )
    if not meta["changed"]:
        return None
    if not apply:
        return new_description
    run_multica(
        bin_path,
        workspace_id,
        ["agent", "update", str(agent["id"]), "--description", new_description, "--output", "json"],
        timeout,
    )
    return new_description

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Migrate NoahsArk platform agents to agent-sync")
    parser.add_argument("--apply", action="store_true", help="write changes; default is dry-run")
    parser.add_argument("--workspace-id", action="append", default=[], help="workspace id; repeatable")
    parser.add_argument("--agent-id", action="append", default=[], help="agent id filter; repeatable")
    parser.add_argument("--multica-bin", default="multica")
    parser.add_argument("--server-url", default=os.environ.get("MULTICA_SERVER_URL", DEFAULT_SERVER))
    parser.add_argument("--index-uri", default=DEFAULT_INDEX)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument("--include-unmanaged", action="store_true")
    parser.add_argument(
        "--include-legacy",
        action="store_true",
        help="compatibility alias; markerless NoahsArk agents are included by default",
    )
    parser.add_argument("--keep-legacy-self-sync", action="store_true",
                        help="do not remove the old TIER1 ## 自更新 section")
    parser.add_argument(
        "--allow-repair",
        action="store_true",
        help="allow rewriting ARK_RULES when a republished release keeps its version but changes layer content",
    )
    parser.add_argument("--report-dir", default=str(ROOT / "reports"))
    args = parser.parse_args(argv)

    os.environ["MULTICA_SERVER_URL"] = args.server_url
    workspaces = (
        [{"id": item, "name": item} for item in args.workspace_id]
        if args.workspace_id
        else list_workspaces(args.multica_bin, args.timeout)
    )
    selected = set(args.agent_id)
    report: dict[str, Any] = {
        "schema": "ark.agent-migration-report.v1",
        "dry_run": not args.apply,
        "server_url": args.server_url,
        "index_uri": args.index_uri,
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "workspaces": [],
        "agents": [],
    }

    for workspace in workspaces:
        workspace_id = str(workspace.get("id") or "")
        if not workspace_id:
            continue
        try:
            agents = list_agents(args.multica_bin, workspace_id, args.timeout)
        except Exception as exc:  # noqa: BLE001 - report and continue other workspaces
            report["workspaces"].append(
                {"id": workspace_id, "name": workspace.get("name"), "error": str(exc)}
            )
            continue
        report["workspaces"].append(
            {"id": workspace_id, "name": workspace.get("name"), "agents": len(agents)}
        )
        for agent in agents:
            agent_id = str(agent.get("id") or "")
            if not agent_id or (selected and agent_id not in selected):
                continue
            if agent.get("archived_at"):
                continue
            explicitly_selected = bool(selected and agent_id in selected)
            is_managed = managed(agent)
            is_legacy = legacy_candidate(agent) or explicitly_selected
            if not args.include_unmanaged and not is_managed and not is_legacy:
                continue
            entry: dict[str, Any] = {
                "workspace_id": workspace_id,
                "workspace_name": workspace.get("name"),
                "agent_id": agent_id,
                "agent_name": agent.get("name"),
                "old_ruleset": ruleset(agent),
                "legacy_self_sync": legacy_section_present(agent),
                "legacy_adopted": bool(is_legacy),
                "status": "CHECK",
            }
            try:
                check = sync_one(
                    bin_path=args.multica_bin,
                    server_url=args.server_url,
                    index_uri=args.index_uri,
                    workspace_id=workspace_id,
                    agent_id=agent_id,
                    apply=False,
                    migrate_legacy=not args.keep_legacy_self_sync,
                    allow_repair=args.allow_repair,
                    timeout=args.timeout,
                    retries=args.retries,
                )
                entry["check"] = {
                    "ok": check.get("ok"),
                    "changed": check.get("changed"),
                    "index_version": check.get("index_version"),
                    "before_sha256": check.get("before_sha256"),
                    "after_sha256": check.get("after_sha256"),
                    "code": check.get("code"),
                    "detail": check.get("detail"),
                }
                if not check.get("ok") and check.get("changed") is None:
                    entry["status"] = "BLOCKED"
                    entry["error"] = check.get("detail") or check.get("code")
                else:
                    entry["status"] = "NEEDS_UPDATE" if check.get("changed") else "UP_TO_DATE"
                if args.apply and check.get("changed"):
                    applied = sync_one(
                        bin_path=args.multica_bin,
                        server_url=args.server_url,
                        index_uri=args.index_uri,
                        workspace_id=workspace_id,
                        agent_id=agent_id,
                        apply=True,
                        migrate_legacy=not args.keep_legacy_self_sync,
                        allow_repair=args.allow_repair,
                        timeout=args.timeout,
                        retries=args.retries,
                    )
                    entry["apply"] = {
                        "ok": applied.get("ok"),
                        "status": applied.get("status"),
                        "index_version": applied.get("index_version"),
                        "ruleset": applied.get("ruleset"),
                        "legacy_self_sync_removed": applied.get("legacy_self_sync_removed"),
                        "instructions_after_sha256": applied.get("instructions_after_sha256"),
                        "code": applied.get("code"),
                        "detail": applied.get("detail"),
                    }
                    if not applied.get("ok"):
                        entry["status"] = "APPLY_FAILED"
                    else:
                        entry["status"] = "APPLIED"
                        verify = sync_one(
                            bin_path=args.multica_bin,
                            server_url=args.server_url,
                            index_uri=args.index_uri,
                            workspace_id=workspace_id,
                            agent_id=agent_id,
                            apply=False,
                            migrate_legacy=not args.keep_legacy_self_sync,
                            allow_repair=args.allow_repair,
                            timeout=args.timeout,
                            retries=args.retries,
                        )
                        entry["verify"] = {
                            "ok": verify.get("ok"),
                            "changed": verify.get("changed"),
                            "skip": verify.get("skip"),
                            "code": verify.get("code"),
                            "detail": verify.get("detail"),
                        }
                        unchanged = verify.get("changed") is False or verify.get("skip") is True
                        if verify.get("ok") is not True or not unchanged:
                            entry["status"] = "VERIFY_FAILED"
                version = str(entry.get("check", {}).get("index_version") or "")
                description = update_description(
                    bin_path=args.multica_bin,
                    workspace_id=workspace_id,
                    agent=agent,
                    version=version,
                    timeout=args.timeout,
                    apply=args.apply,
                )
                if description:
                    entry["description_updated"] = description
            except Exception as exc:  # noqa: BLE001 - one agent must not stop the batch
                entry["status"] = "ERROR"
                entry["error"] = f"{type(exc).__name__}: {exc}"
            report["agents"].append(entry)
            print(
                f"{entry['status']:<14} {entry.get('workspace_name') or workspace_id} / "
                f"{entry.get('agent_name') or agent_id}  {entry.get('old_ruleset') or '-'}"
            )

    report["finished_at"] = datetime.now().isoformat(timespec="seconds")
    counts: dict[str, int] = {}
    for item in report["agents"]:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    report["counts"] = counts
    report_dir = Path(args.report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    report_path = report_dir / f"agent-migration-{stamp}.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": True, "dry_run": not args.apply, "counts": counts, "report": str(report_path)}, ensure_ascii=False))
    failed = any(item["status"] in {"BLOCKED", "ERROR", "APPLY_FAILED", "VERIFY_FAILED"} for item in report["agents"])
    return 1 if failed and args.apply else 0


if __name__ == "__main__":
    raise SystemExit(main())
