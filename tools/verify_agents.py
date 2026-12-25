#!/usr/bin/env python3
"""Read back all managed platform agents and verify the unified sync contract."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ark_node.agent_sync import render_description  # noqa: E402

DEFAULT_INDEX = "https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/noahsark/index.json"
DEFAULT_SERVER = "https://lsagents.listenai.com"
DEFAULT_WORKSPACES = (
    "66f56c0f-69cd-43ef-b7c6-c582889dd600",  # NoahsArk
    "05d2ea55-8a23-4395-9723-82ed5715cc8e",  # Halley
    "39823102-50e8-4209-9ee4-494ac5e8d215",  # 聆思测试
    "269e1904-c613-45bf-ba6b-0ea20ce16c59",  # Stella
)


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


LEGACY_DEPT_TOKENS = ("工部", "户部", "兵部", "礼部")
LEGACY_VERSION_RE = re.compile(r"(?:NoahsArk|Template)\s+\d+\.\d+(?:\.\d+)?")
LSTEST_GATE_TOKENS = (
    "lstest 强制执行门禁",
    "serial_logs/",
    "burn_logs/",
    "tool.log",
    "cases.csv",
    "results.csv",
    "task.json",
    "finish_gate",
    "result audit",
    "verify_evidence",
    "gate.json",
    "--task-dir",
    "BLOCKED_LSTEST_GATE",
)


def legacy_candidate(agent: dict[str, Any]) -> bool:
    """Recognize NoahsArk agents created before ARK_RULES/TIER1.

    New agents are often created by copying a role description and do not yet
    carry the generated markers. They must not be skipped silently: the
    standard audit treats them as unmanaged failures until agent-sync adopts
    them and writes the standard layers.
    """
    text = str(agent.get("instructions") or "")
    if not text.strip():
        return False
    name = str(agent.get("name") or "").strip().lower()
    if name in ("mika", "mikark") or name.startswith(("锦衣卫", "翰林院", "bszheng-")):
        return True
    if any(token in name for token in LEGACY_DEPT_TOKENS):
        return True
    lowered = text.lower()
    return "noahsark" in lowered and (
        "index.md" in lowered or "体系" in text or "锦衣卫" in text
    )


def audit_agent(
    agent: dict[str, Any],
    index_version: str,
    expected_l2: str,
    expected_l3: str,
) -> dict[str, Any] | None:
    text = str(agent.get("instructions") or "")
    managed = "ARK_RULES:BEGIN" in text or "TIER1:BEGIN" in text
    if not managed:
        if not legacy_candidate(agent):
            return None
        return {
            "managed": False,
            "standard": False,
            "ruleset": "",
            "problems": ["missing ARK_RULES/TIER1 markers"],
        }

    marker = "<!-- ruleset "
    start = text.find(marker)
    actual_ruleset = text[start + len(marker) :].split()[0] if start != -1 else ""
    problems: list[str] = []
    if actual_ruleset != index_version:
        problems.append(f"ruleset={actual_ruleset}")
    current_description = str(agent.get("description") or "")
    expected_description, _ = render_description(
        current_description,
        index_version,
        str(agent.get("name") or ""),
    )
    if expected_description.strip() != current_description.strip():
        problems.append("description version stale")
    preserved = preserved_text(text)
    if "agent-rules.json" in preserved:
        problems.append("agent-rules.json referenced")
    if "## 自更新" in preserved:
        problems.append("legacy self-sync section present")
    legacy_versions = sorted({match.group(0) for match in LEGACY_VERSION_RE.finditer(preserved)})
    if legacy_versions:
        problems.append("legacy visible version declaration: " + ", ".join(legacy_versions))
    for name in ("l2", "l3"):
        actual = digest(
            block_body(text, f"{name.upper()}_" + ("BASE" if name == "l2" else "SYSTEM"))
        )
        expected = expected_l2 if name == "l2" else expected_l3
        if actual != expected:
            problems.append(f"{name} sha mismatch")
    missing_gate = [token for token in LSTEST_GATE_TOKENS if token not in text]
    if missing_gate:
        problems.append("lstest gate missing: " + ", ".join(missing_gate))
    return {
        "managed": True,
        "standard": not problems,
        "ruleset": actual_ruleset,
        "problems": problems,
    }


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

    workspaces = args.workspace_id or list(DEFAULT_WORKSPACES)
    failures = []
    checked = 0
    unmanaged = 0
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
            result = audit_agent(
                agent,
                str(index.get("version") or ""),
                expected["l2"],
                expected["l3"],
            )
            if result is None:
                continue
            if result["managed"]:
                checked += 1
            else:
                unmanaged += 1
            status = "PASS" if result["standard"] else "FAIL"
            print(
                f"{status:<4} {workspace_id[:8]} {agent.get('name')} "
                f"ruleset={result['ruleset']} managed={result['managed']}"
            )
            if not result["standard"]:
                failures.append(
                    {
                        "workspace_id": workspace_id,
                        "agent_id": agent.get("id"),
                        "agent_name": agent.get("name"),
                        "unmanaged": not result["managed"],
                        "problems": result["problems"],
                    }
                )
    print(json.dumps(
        {"ok": not failures, "checked": checked, "unmanaged": unmanaged, "failures": failures},
        ensure_ascii=False,
    ))
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
