from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import migrate_agents  # noqa: E402


def agent(agent_id: str, name: str, instructions: str, description: str = "") -> dict:
    return {
        "id": agent_id,
        "name": name,
        "instructions": instructions,
        "description": description,
    }


class MigrateAgentsTests(unittest.TestCase):
    def run_main(self, agents: list[dict], *extra: str) -> dict:
        with tempfile.TemporaryDirectory() as raw:
            report_dir = Path(raw) / "reports"
            with mock.patch.object(migrate_agents, "list_agents", return_value=agents):
                with mock.patch.object(
                    migrate_agents,
                    "sync_one",
                    return_value={
                        "ok": True,
                        "changed": True,
                        "index_version": "2.9.5",
                        "before_sha256": "a" * 64,
                        "after_sha256": "b" * 64,
                    },
                ):
                    with mock.patch("builtins.print"):
                        code = migrate_agents.main(
                            [
                                "--workspace-id",
                                "ws",
                                "--multica-bin",
                                "multica",
                                "--report-dir",
                                str(report_dir),
                                *extra,
                            ]
                        )
            self.assertEqual(code, 0)
            report_path = sorted(report_dir.glob("agent-migration-*.json"))[-1]
            return json.loads(report_path.read_text(encoding="utf-8"))

    def test_markerless_noahsark_agent_is_auto_migrated(self) -> None:
        report = self.run_main(
            [agent("a1", "mika", "NoahsArk index.md role")]
        )
        self.assertEqual(len(report["agents"]), 1)
        self.assertTrue(report["agents"][0]["legacy_adopted"])

    def test_plain_assistant_is_not_auto_migrated(self) -> None:
        report = self.run_main(
            [agent("a2", "assistant", "do one fixed task, no system reference")]
        )
        self.assertEqual(report["agents"], [])

    def test_include_legacy_adopts_markerless_agent(self) -> None:
        report = self.run_main(
            [agent("a1", "mika", "NoahsArk 体系最新契约（index 2.5.7）\nrole")],
            "--include-legacy",
        )
        self.assertEqual(len(report["agents"]), 1)
        entry = report["agents"][0]
        self.assertTrue(entry["legacy_adopted"])
        self.assertEqual(entry["status"], "NEEDS_UPDATE")

    def test_explicit_agent_id_with_include_legacy_handles_unmarked_agent(self) -> None:
        report = self.run_main(
            [agent("custom", "普通助手", "只做一件固定事情")],
            "--include-legacy",
            "--agent-id",
            "custom",
        )
        self.assertEqual(len(report["agents"]), 1)
        self.assertTrue(report["agents"][0]["legacy_adopted"])

    def test_legacy_candidate_requires_nonempty_instructions(self) -> None:
        self.assertFalse(migrate_agents.legacy_candidate(agent("a1", "mika", "")))
        self.assertTrue(
            migrate_agents.legacy_candidate(
                agent("a1", "mika", "NoahsArk 体系最新契约（index 2.5.7）")
            )
        )


if __name__ == "__main__":
    unittest.main()
