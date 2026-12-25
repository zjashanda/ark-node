from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ark_node import discovery


def _fixture(root: Path) -> None:
    (root / "work").mkdir(parents=True)
    (root / "tools").mkdir(parents=True)
    (root / "logs").mkdir(parents=True)
    (root / "assets").mkdir(parents=True)
    (root / "config").mkdir(parents=True)
    (root / "work" / "run_t2b.py").write_text(
        "from lstest import runner\nBURNER = 'burner.exe'\n", encoding="utf-8"
    )
    (root / "tools" / "burner.exe").write_bytes(b"MZ-burner")
    (root / "logs" / "t2b-serial.log").write_text("wake ok\n", encoding="utf-8")
    (root / "config" / "ota-t2b.json").write_text('{"baud": 921600}\n', encoding="utf-8")
    (root / "assets" / "empty.bin").write_bytes(b"")


class DiscoveryTests(unittest.TestCase):
    def test_scan_classifies_and_keeps_everything_pending_review(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _fixture(root)
            report = discovery.discover(root, task_id="T-1", reuse=False)
        self.assertTrue(report["ok"])
        self.assertEqual(report["schema"], "ark.knowledge-discovery.v1")
        kinds = {item["path"]: item["kind"] for item in report["candidates"]}
        self.assertEqual(kinds["work/run_t2b.py"], "script")
        self.assertEqual(kinds["tools/burner.exe"], "tool")
        self.assertEqual(kinds["logs/t2b-serial.log"], "log")
        self.assertEqual(kinds["config/ota-t2b.json"], "config")
        for candidate in report["candidates"]:
            self.assertTrue(candidate["pending_review"])
            self.assertEqual(candidate["status"], "pending_review")
            self.assertTrue(candidate["sha256"])
            self.assertEqual(candidate["source_refs"][0]["sha256"], candidate["sha256"])
        empty = next(item for item in report["candidates"] if item["path"] == "assets/empty.bin")
        self.assertIn("EMPTY_FILE", empty["extraction_gaps"])
        self.assertEqual(report["writes"], {"knowledge_entries": 0, "promotions": 0, "review_state_changes": 0})

    def test_relations_point_back_to_task_and_files(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _fixture(root)
            report = discovery.discover(root, task_id="T-2", reuse=False)
        self.assertTrue(any(
            item["from"] == "task:T-2" and item["type"] == "contains"
            for item in report["relations"]
        ))
        references = [item for item in report["relations"] if item["type"] == "references"]
        self.assertTrue(references)
        self.assertTrue(all(item["evidence"] for item in references))

    def test_unavailable_service_degrades_to_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _fixture(root)
            report = discovery.discover(
                root, task_id="T-3", knowledge_api="http://127.0.0.1:1", reuse=True, timeout=0.5
            )
        self.assertEqual(report["service"]["status"], "unavailable")
        self.assertTrue(any(
            "REUSE_LOOKUP_UNAVAILABLE" in item["extraction_gaps"] for item in report["candidates"]
        ))
        self.assertEqual(report["writes"]["knowledge_entries"], 0)

    def test_known_hits_are_recorded_without_writing(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _fixture(root)
            hits = {"ok": True, "hits": [{"id": "kb-1", "title": "burner tool", "status": "active"}]}
            with mock.patch.object(discovery, "_search", return_value=hits):
                report = discovery.discover(root, task_id="T-4", knowledge_api="http://example.invalid", reuse=True)
        known = [item for item in report["candidates"] if item["reuse"]["status"] == "known"]
        self.assertTrue(known)
        self.assertGreaterEqual(report["reuse"]["counts"]["known"], 1)
        self.assertEqual(report["writes"]["promotions"], 0)


if __name__ == "__main__":
    unittest.main()
