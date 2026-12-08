#!/usr/bin/env python3
"""Read back all managed platform agents and verify the unified sync contract."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ark_node.agent_sync import render_description  # noqa: E402

DEFAULT_INDEX = "https://listenai-test-internal.oss-cn-beijing.aliyuncs.com/noahsark/index.json"
DEFAULT_SERVER = "https://lsagents.listenai.com"


def http_json(url: str) -> dict[str, Any]:
    import urllib.request

    with urllib.request.urlopen(url, timeout=40) as response:
        return json.loads(response.read().decode("utf-8"))


def http_bytes(url: str) -> bytes:
    import urllib.request

    with urllib.request.urlopen(url, timeout=40) as response:
        return response.read()


def run_json(command: list[str], timeout: float) -> Any:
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
        raise RuntimeError((result.stderr or result.stdout).strip()[:500])
    return json.loads(result.stdout or "null")


def block_body(text: str, marker: str) -> str:
    begin = f"<!-- {marker}:BEGIN -->"
    end = f"<!-- {marker}:END -->"
    start = text.find(begin)
    finish = text.find(end)
    if start == -1 or finish == -1 or finish <= start:
        return ""
    return text[start + len(begin) : finish].strip()


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def preserved_text(text: str) -> str:
    """Text outside ARK_RULES; TIER1 when present, otherwise the whole shell."""
    if "TIER1:BEGIN" in text:
        return block_body(text, "TIER1")
    begin = "<!-- ARK_RULES:BEGIN -->"
    end = "<!-- ARK_RULES:END -->"
    start = text.find(begin)
    finish = text.find(end)
    if start == -1 or finish == -1:
        return text
    return text[:start] + text[finish + len(end) :]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify managed agents against online v1.0.2 layers")
    parser.add_argument("--workspace-id", action="append", default=[])
    parser.add_argument("--multica-bin", default="multica")
    parser.add_argument("--server-url", default=os.environ.get("MULTICA_SERVER_URL", DEFAULT_SERVER))
    parser.add_argument("--index-uri", default=DEFAULT_INDEX)
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args(argv)
    os.environ["MULTICA_SERVER_URL"] = args.server_url

    index = http_json(args.index_uri)
    sync = index.get("agent_instruction_sync") or {}
    manifest = http_json(str(sync.get("manifest_uri") or ""))
    base = str(sync.get("manifest_uri") or "").rsplit("/", 1)[0]
    expected = {}
    for name in ("l2", "l3"):
        spec = manifest["layers"][name]
        expected[name] = digest(http_bytes(f"{base}/{spec['uri']}").decode("utf-8").strip())

    workspaces = args.workspace_id or ["66f56c0f-69cd-43ef-b7c6-c582889dd600",
                                        "05d2ea55-8a23-4395-9723-82ed5715cc8e"]
    failures = []
    checked = 0
    for workspace_id in workspaces:
        agents = run_json(
            [args.multica_bin, "--workspace-id", workspace_id, "agent", "list", "--output", "json"],
            args.timeout,
        )
        if isinstance(agents, dict):
            agents = agents.get("agents") or agents.get("items") or []
        for agent in agents:
            if not isinstance(agent, dict) or agent.get("archived_at"):
                continue
            text = str(agent.get("instructions") or "")
            if "ARK_RULES:BEGIN" not in text and "TIER1:BEGIN" not in text:
                continue
            checked += 1
            marker = "<!-- ruleset "
            start = text.find(marker)
            actual_ruleset = text[start + len(marker) :].split()[0] if start != -1 else ""
            problems = []
            if actual_ruleset != str(index.get("version")):
                problems.append(f"ruleset={actual_ruleset}")
            current_description = str(agent.get("description") or "")
            expected_description, _ = render_description(
                current_description,
                str(index.get("version") or ""),
                str(agent.get("name") or ""),
            )
            if expected_description.strip() != current_description.strip():
                problems.append("description version stale")
            preserved = preserved_text(text)
            if "agent-rules.json" in preserved:
                problems.append("agent-rules.json referenced")
            if "## 自更新" in preserved:
                problems.append("legacy self-sync section present")
            for name in ("l2", "l3"):
                actual = digest(block_body(text, f"{name.upper()}_" + ("BASE" if name == "l2" else "SYSTEM")))
                if actual != expected[name]:
                    problems.append(f"{name} sha mismatch")
            status = "PASS" if not problems else "FAIL"
            print(f"{status:<4} {workspace_id[:8]} {agent.get('name')} ruleset={actual_ruleset}")
            if problems:
                failures.append(
                    {"workspace_id": workspace_id, "agent_id": agent.get("id"),
                     "agent_name": agent.get("name"), "problems": problems}
                )
    print(json.dumps({"ok": not failures, "checked": checked, "failures": failures}, ensure_ascii=False))
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
