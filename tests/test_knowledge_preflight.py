from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ark_node import knowledge_preflight, task_gate


HEALTH_FRESH = {
    "status": "ok",
    "freshness": "fresh",
    "commit": "a" * 40,
    "version": "1.9.14",
    "entries": 304,
    "degraded": [],
}
HEALTH_STALE = {**HEALTH_FRESH, "freshness": "stale"}
SEARCH_HIT = {
    "hits": [{"id": "kb-run-1", "citation": "kb:kb-run-1@" + "a" * 12}],
    "count": 1,
    "freshness": "fresh",
    "indexed_commit": "a" * 40,
}
SEARCH_EMPTY = {"hits": [], "count": 0, "freshness": "fresh", "indexed_commit": "a" * 40}


def fake_get_json(health, search):
    def _fake(url, timeout, token):
        if url.endswith("/healthz"):
            return 200, dict(health)
        return 200, dict(search)
    return _fake


class KnowledgePreflightTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.task = task_gate.create_task("NOAH-1", root=self.root, issue_id="NOAH-1")["task_dir"]

    def tearDown(self):
        self._tmp.cleanup()

    def test_pass_with_hits_writes_snapshot_and_receipt(self):
        with mock.patch.object(knowledge_preflight, "_get_json", fake_get_json(HEALTH_FRESH, SEARCH_HIT)):
            result = knowledge_preflight.run(self.task, [{"q": "cskburn"}])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "PASS")
        record = json.loads((Path(self.task) / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(record["knowledge_snapshot"]["entry_ids"], ["kb-run-1"])
        self.assertEqual(record["knowledge_snapshot"]["service"]["freshness"], "fresh")
        self.assertTrue((Path(self.task) / "receipts" / "knowledge-preflight.json").is_file())

    def test_no_hits_is_allowed_and_recorded(self):
        with mock.patch.object(knowledge_preflight, "_get_json", fake_get_json(HEALTH_FRESH, SEARCH_EMPTY)):
            result = knowledge_preflight.run(self.task, [{"q": "unknown-topic"}])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "NO_KNOWLEDGE_HIT")
        self.assertEqual(result["snapshot"]["entry_ids"], [])

    def test_stale_blocks_by_default(self):
        with mock.patch.object(knowledge_preflight, "_get_json", fake_get_json(HEALTH_STALE, SEARCH_HIT)):
            with self.assertRaises(knowledge_preflight.PreflightError) as ctx:
                knowledge_preflight.run(self.task, [{"q": "cskburn"}])
        self.assertEqual(ctx.exception.code, "BLOCKED_KB_STALE")

    def test_stale_allowed_with_warning(self):
        with mock.patch.object(knowledge_preflight, "_get_json", fake_get_json(HEALTH_STALE, SEARCH_HIT)):
            result = knowledge_preflight.run(self.task, [{"q": "cskburn"}], require_fresh=False)
        self.assertTrue(result["ok"], result)
        self.assertIn("KB_STALE_ALLOWED:stale", result["snapshot"]["warnings"])

    def test_unavailable_blocks(self):
        def _raise(url, timeout, token):
            raise knowledge_preflight.PreflightError("BLOCKED_KB_UNAVAILABLE", "down")

        with mock.patch.object(knowledge_preflight, "_get_json", _raise):
            with self.assertRaises(knowledge_preflight.PreflightError) as ctx:
                knowledge_preflight.run(self.task, [{"q": "cskburn"}])
        self.assertEqual(ctx.exception.code, "BLOCKED_KB_UNAVAILABLE")

    def test_missing_query_blocks(self):
        with self.assertRaises(knowledge_preflight.PreflightError) as ctx:
            knowledge_preflight.run(self.task, [])
        self.assertEqual(ctx.exception.code, "BLOCKED_KNOWLEDGE_PREFLIGHT")

    def test_task_guard_blocks_missing_snapshot(self):
        from lstest.scripts import task_guard

        report = task_guard.run(Path(self.task), require_knowledge=True)
        codes = {item["code"] for item in report["errors"]}
        self.assertIn("BLOCKED_KNOWLEDGE_PREFLIGHT", codes)

    def test_task_guard_passes_after_preflight(self):
        from lstest.scripts import task_guard

        with mock.patch.object(knowledge_preflight, "_get_json", fake_get_json(HEALTH_FRESH, SEARCH_HIT)):
            knowledge_preflight.run(self.task, [{"q": "cskburn"}])
        report = task_guard.run(Path(self.task), require_knowledge=True)
        self.assertTrue(report["ok"], report["errors"])

    def test_finish_gate_blocks_missing_snapshot(self):
        from lstest.scripts import finish_gate

        gate = finish_gate.Gate()
        finish_gate.check_knowledge_preflight(gate, Path(self.task))
        codes = {item["code"] for item in gate.errors}
        self.assertIn("BLOCKED_KNOWLEDGE_PREFLIGHT", codes)

    def test_finish_gate_passes_after_preflight(self):
        from lstest.scripts import finish_gate

        with mock.patch.object(knowledge_preflight, "_get_json", fake_get_json(HEALTH_FRESH, SEARCH_HIT)):
            knowledge_preflight.run(self.task, [{"q": "cskburn"}])
        gate = finish_gate.Gate()
        finish_gate.check_knowledge_preflight(gate, Path(self.task))
        self.assertEqual(gate.errors, [])


if __name__ == "__main__":
    unittest.main()