from __future__ import annotations

import hashlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import verify_agents  # noqa: E402
from ark_node.agent_sync import render_description  # noqa: E402


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def standard_text() -> tuple[str, str]:
    description, _ = render_description("", "2.9.21", "jinyiwei-test")
    text = f"""<!-- ruleset 2.9.21 -->
<!-- TIER1:BEGIN -->
role body
<!-- TIER1:END -->
<!-- L2_BASE:BEGIN -->
l2
<!-- L2_BASE:END -->
<!-- L3_SYSTEM:BEGIN -->
l3
<!-- L3_SYSTEM:END -->
<!-- ARK_RULES:BEGIN -->
## lstest \u5f3a\u5236\u6267\u884c\u95e8\u7981
serial_logs/ burn_logs/ tool.log cases.csv results.csv task.json
finish_gate result audit verify_evidence gate.json --task-dir BLOCKED_LSTEST_GATE
<!-- ARK_RULES:END -->
"""
    return text, description


class VerifyAgentsTests(unittest.TestCase):
    def test_default_workspaces_cover_all_noahsark_instruction_scopes(self) -> None:
        self.assertEqual(
            (
                "66f56c0f-69cd-43ef-b7c6-c582889dd600",
                "05d2ea55-8a23-4395-9723-82ed5715cc8e",
                "39823102-50e8-4209-9ee4-494ac5e8d215",
                "269e1904-c613-45bf-ba6b-0ea20ce16c59",
            ),
            verify_agents.DEFAULT_WORKSPACES,
        )

    def test_markerless_noahsark_agent_is_unmanaged_failure(self) -> None:
        result = verify_agents.audit_agent(
            {"name": "mika", "instructions": "NoahsArk index.md role"},
            "2.9.21",
            digest("l2"),
            digest("l3"),
        )
        self.assertIsNotNone(result)
        self.assertFalse(result["managed"])
        self.assertFalse(result["standard"])

    def test_bszheng_markerless_agent_is_unmanaged_failure(self) -> None:
        result = verify_agents.audit_agent(
            {
                "name": "bszheng-win005-csk6+hisi烧录压测",
                "description": "win005 烧录与 hisi 压测执行",
                "instructions": "执行本节点烧录与压测任务。",
            },
            "2.9.21",
            digest("l2"),
            digest("l3"),
        )
        self.assertIsNotNone(result)
        self.assertFalse(result["managed"])
        self.assertFalse(result["standard"])

    def test_legacy_visible_version_is_flagged(self) -> None:
        text, description = standard_text()
        text = text.replace("role body", "role body" + chr(10) + "按 NoahsArk 2.9.0 / Template 1.8.4 下执行。")
        result = verify_agents.audit_agent(
            {"name": "jinyiwei-test", "description": description, "instructions": text},
            "2.9.21",
            digest("l2"),
            digest("l3"),
        )
        self.assertFalse(result["standard"])
        self.assertTrue(any("legacy visible version declaration" in item for item in result["problems"]))

    def test_plain_assistant_is_ignored(self) -> None:
        result = verify_agents.audit_agent(
            {"name": "assistant", "instructions": "one fixed task"},
            "2.9.21",
            digest("l2"),
            digest("l3"),
        )
        self.assertIsNone(result)

    def test_standard_agent_requires_lstest_gate(self) -> None:
        text, description = standard_text()
        text = text.replace("gate.json", "")
        result = verify_agents.audit_agent(
            {"name": "jinyiwei-test", "description": description, "instructions": text},
            "2.9.21",
            digest("l2"),
            digest("l3"),
        )
        self.assertFalse(result["standard"])
        self.assertTrue(any("lstest gate missing" in item for item in result["problems"]))

    def test_standard_agent_with_gate_passes(self) -> None:
        text, description = standard_text()
        result = verify_agents.audit_agent(
            {"name": "jinyiwei-test", "description": description, "instructions": text},
            "2.9.21",
            digest("l2"),
            digest("l3"),
        )
        self.assertTrue(result["standard"], result["problems"])


if __name__ == "__main__":
    unittest.main()
