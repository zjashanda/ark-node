from __future__ import annotations

import json
import io
import contextlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ark_node import runtime, task_gate, workspace_sync


GOOD_EVIDENCE = {
    "schema": "ark.runtime.evidence.v1",
    "ok": True,
    "code": "OK",
    "interpreter": {"path": "ark-python", "matches_current": True},
    "runtime": {"runtime_version": "test"},
    "dependencies": {"ark_node": "OK"},
    "blockers": [],
}
BAD_EVIDENCE = {
    "schema": "ark.runtime.evidence.v1",
    "ok": False,
    "code": "BLOCKED_RUNTIME_ENV",
    "interpreter": {"path": "C:/Python311/python.exe", "matches_current": False},
    "runtime": {"runtime_version": "NA-RUNTIME-NOT-READY"},
    "dependencies": {},
    "blockers": [{"code": "BLOCKED_RUNTIME_ENV", "detail": "当前解释器不是 current.json 指向的运行时"}],
}


class TaskGateTests(unittest.TestCase):
    def test_create_and_check_local_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = task_gate.create_task("T-100", root=tmp, issue_id="T-100")
            task_dir = Path(result["task_dir"])
            report = task_gate.check_task(task_dir)
            self.assertTrue(report["ok"], report["problems"])
            self.assertEqual(report["task"]["execution_framework"], "lstest")
            self.assertTrue((task_dir / "plan.md").is_file())

    def test_missing_task_json_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task_dir = Path(tmp) / "T-101"
            for name in task_gate.REQUIRED_DIRS:
                (task_dir / name).mkdir(parents=True, exist_ok=True)
            (task_dir / "plan.md").write_text("plan", encoding="utf-8")
            report = task_gate.check_task(task_dir)
        self.assertFalse(report["ok"])
        self.assertTrue(any("task.json" in item for item in report["problems"]))

    def test_non_lstest_framework_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = task_gate.create_task("T-102", root=tmp, issue_id="T-102")
            task_dir = Path(result["task_dir"])
            payload = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
            payload["execution_framework"] = "manual"
            (task_dir / "task.json").write_text(json.dumps(payload), encoding="utf-8")
            report = task_gate.check_task(task_dir)
        self.assertFalse(report["ok"])
        self.assertTrue(any("lstest" in item for item in report["problems"]))

    def test_platform_task_requires_issue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(task_gate.TaskGateError) as caught:
                task_gate.create_task("T-103", root=tmp, context="platform_agent")
        self.assertEqual(caught.exception.code, "BLOCKED_TASK_ISSUE_MISSING")

    def test_task_create_command_runs_and_records_workspace_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = mock.Mock(
                task_id="T-104", root=tmp, issue_id="T-104", context="local_session",
                title="", execution_framework="lstest", force=False,
                repos_root=str(Path(tmp) / "repos"), repos="ark-node,lstest,burner",
                workspace_sync_timeout=1.0, no_workspace_sync=False,
            )
            report = {"ok": True, "code": "OK", "repos": {"ark-node": {"ok": True}}}
            output = io.StringIO()
            with mock.patch.object(workspace_sync, "sync_many", return_value=report), \
                    contextlib.redirect_stdout(output):
                code = task_gate.task_create_command(args)
            payload = json.loads(output.getvalue())
            task_dir = Path(payload["task_dir"])
            self.assertEqual(code, 0)
            self.assertTrue((task_dir / "receipts" / "workspace-sync.json").is_file())
            record = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
            self.assertTrue(record["workspace_sync"]["ok"])

    def test_task_create_command_blocks_on_workspace_sync_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = mock.Mock(
                task_id="T-105", root=tmp, issue_id="T-105", context="local_session",
                title="", execution_framework="lstest", force=False,
                repos_root=str(Path(tmp) / "repos"), repos="ark-node",
                workspace_sync_timeout=1.0, no_workspace_sync=False,
            )
            report = {"ok": False, "code": "BLOCKED_WORKSPACE_SYNC", "repos": {}}
            output = io.StringIO()
            with mock.patch.object(workspace_sync, "sync_many", return_value=report), \
                    contextlib.redirect_stdout(output):
                code = task_gate.task_create_command(args)
            payload = json.loads(output.getvalue())
            self.assertEqual(code, 1)
            self.assertEqual(payload["code"], "BLOCKED_WORKSPACE_SYNC")
            report_after = task_gate.check_task(payload["task_dir"])
            self.assertFalse(report_after["ok"])

    def test_task_guard_blocks_task_local_serial(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = task_gate.create_task("T-106", root=tmp, issue_id="T-106")
            task_dir = Path(result["task_dir"])
            (task_dir / "work" / "run.py").write_text(
                "import serial\nserial.Serial('/dev/ttyACM0')\n", encoding="utf-8")
            report = task_gate.check_task(task_dir)
        self.assertFalse(report["ok"])
        self.assertTrue(any("TASK_LOCAL_SERIAL" in item for item in report["problems"]))

    def test_platform_task_records_good_runtime_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(runtime, "evidence", return_value=dict(GOOD_EVIDENCE)):
                result = task_gate.create_task(
                    "T-107", root=tmp, issue_id="T-107", context="platform_agent")
            task_dir = Path(result["task_dir"])
            record = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
            self.assertTrue(record["runtime_env_required"])
            self.assertTrue(record["runtime_env"]["ok"])
            report = task_gate.check_task(task_dir)
        self.assertTrue(report["ok"], report["problems"])

    def test_platform_task_with_system_python_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(runtime, "evidence", return_value=dict(BAD_EVIDENCE)):
                result = task_gate.create_task(
                    "T-108", root=tmp, issue_id="T-108", context="platform_agent")
            report = task_gate.check_task(result["task_dir"])
        self.assertFalse(report["ok"])
        self.assertTrue(any("BLOCKED_RUNTIME_ENV" in item for item in report["problems"]))

    def test_task_create_command_blocks_bad_runtime_for_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = mock.Mock(
                task_id="T-109", root=tmp, issue_id="T-109", context="platform_agent",
                title="", execution_framework="lstest", force=False, no_workspace_sync=True,
            )
            output = io.StringIO()
            with mock.patch.object(runtime, "evidence", return_value=dict(BAD_EVIDENCE)), \
                    contextlib.redirect_stdout(output):
                code = task_gate.task_create_command(args)
            payload = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual(payload["code"], "BLOCKED_RUNTIME_ENV")


if __name__ == "__main__":
    unittest.main()
