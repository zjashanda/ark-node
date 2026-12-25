from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ark_node import runtime, session_guard, task_gate, workspace_sync


def _index(lock=None):
    payload = {"version": "9.9.9", "git": {"commit": "c" * 40}}
    if lock is not None:
        payload["runtime_lock"] = lock
    return payload


def _lock(**overrides):
    payload = {
        "uri": "https://example.invalid/tools/runtime.lock.json",
        "bytes": 100,
        "sha256": "a" * 64,
        "runtime_version": "runtime-test",
        "requirements_sha256": "b" * 64,
    }
    payload.update(overrides)
    return payload


def _current(**overrides):
    payload = {
        "schema": "ark.runtime.current.v1",
        "runtime_version": "runtime-test",
        "lock_sha256": "a" * 64,
        "requirements_sha256": "b" * 64,
    }
    payload.update(overrides)
    return payload


class IndexLockTests(unittest.TestCase):
    def test_legacy_index_without_runtime_lock_is_allowed(self) -> None:
        report = runtime.index_lock_report(_index(None), current=_current())
        self.assertTrue(report["ok"])
        self.assertTrue(report["legacy"])
        self.assertEqual(report["code"], "LEGACY_INDEX_NO_RUNTIME_LOCK")

    def test_matching_runtime_lock_is_fresh(self) -> None:
        report = runtime.index_lock_report(_index(_lock()), current=_current())
        self.assertTrue(report["ok"], report["problems"])
        self.assertEqual(report["code"], "OK")

    def test_runtime_version_mismatch_blocks_client(self) -> None:
        report = runtime.index_lock_report(
            _index(_lock()), current=_current(runtime_version="runtime-old")
        )
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "BLOCKED_CLIENT_STALE")
        self.assertTrue(report["problems"])

    def test_lock_sha_mismatch_blocks_client(self) -> None:
        report = runtime.index_lock_report(
            _index(_lock(sha256="c" * 64)), current=_current()
        )
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "BLOCKED_CLIENT_STALE")
        self.assertIn("lock_sha256", " ".join(report["problems"]))

    def test_requirements_sha_mismatch_blocks_client(self) -> None:
        report = runtime.index_lock_report(
            _index(_lock(requirements_sha256="c" * 64)), current=_current()
        )
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "BLOCKED_CLIENT_STALE")

    def test_missing_current_blocks_client(self) -> None:
        report = runtime.index_lock_report(_index(_lock()), current={})
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "BLOCKED_CLIENT_STALE")

    def test_snapshot_roundtrip_drives_client_freshness(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            with mock.patch.dict(os.environ, {"HOME": raw}):
                index = _index(_lock())
                path = runtime.write_index_snapshot(index, "file:///index.json", "d" * 64)
                self.assertTrue(path.is_file())
                snapshot = runtime.read_index_snapshot()
                self.assertEqual(snapshot["schema"], "ark.index-snapshot.v1")
                self.assertEqual(snapshot["index"]["version"], "9.9.9")
                with mock.patch.object(runtime, "read_current", return_value=_current()):
                    report = runtime.client_freshness()
                self.assertEqual(report["status"], "FRESH")
                self.assertTrue(report["ok"])

    def test_client_freshness_reports_stale_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            with mock.patch.dict(os.environ, {"HOME": raw}):
                runtime.write_index_snapshot(_index(_lock()), "file:///index.json", "d" * 64)
                with mock.patch.object(runtime, "read_current", return_value=_current(runtime_version="old")):
                    report = runtime.client_freshness()
                self.assertEqual(report["status"], "STALE")
                self.assertFalse(report["ok"])
                self.assertEqual(report["code"], "BLOCKED_CLIENT_STALE")

    def test_client_freshness_unknown_without_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            with mock.patch.dict(os.environ, {"HOME": raw}):
                report = runtime.client_freshness()
                self.assertEqual(report["status"], "UNKNOWN")
                self.assertTrue(report["ok"])


class SessionGuardTests(unittest.TestCase):
    def test_resolve_key_prefers_session_then_run_then_agent(self) -> None:
        self.assertEqual(
            session_guard.resolve_key({"session_id": "s", "run_id": "r", "workspace_id": "w", "agent_id": "a"}),
            "s",
        )
        self.assertEqual(
            session_guard.resolve_key({"run_id": "r", "workspace_id": "w", "agent_id": "a"}),
            "r",
        )
        self.assertEqual(
            session_guard.resolve_key({"workspace_id": "w", "agent_id": "a"}),
            "w/a",
        )
        self.assertEqual(session_guard.resolve_key({}), "")

    def test_new_session_is_registered_and_current(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            with mock.patch.dict(os.environ, {"HOME": raw}):
                first = session_guard.adopt("session-a", "2.9.39", requires_new_session=True)
                self.assertTrue(first["ok"])
                self.assertEqual(first["code"], "SESSION_REGISTERED")
                again = session_guard.adopt("session-a", "2.9.39", requires_new_session=True)
                self.assertEqual(again["code"], "SESSION_CURRENT")
                self.assertTrue(session_guard.check("session-a")["ok"])

    def test_version_change_marks_old_session_stale(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            with mock.patch.dict(os.environ, {"HOME": raw}):
                session_guard.adopt("session-b", "2.9.39", requires_new_session=True)
                report = session_guard.adopt("session-b", "2.9.40", requires_new_session=True)
                self.assertFalse(report["ok"])
                self.assertEqual(report["code"], "BLOCKED_SESSION_STALE")
                check = session_guard.check("session-b")
                self.assertFalse(check["ok"])
                self.assertTrue(check["stale"])

    def test_version_change_without_requirement_adopts(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            with mock.patch.dict(os.environ, {"HOME": raw}):
                session_guard.adopt("session-c", "2.9.39", requires_new_session=False)
                report = session_guard.adopt("session-c", "2.9.40", requires_new_session=False)
                self.assertTrue(report["ok"])
                self.assertEqual(report["code"], "SESSION_ADOPTED")
                self.assertTrue(session_guard.check("session-c")["ok"])


class DirtyWorktreeTests(unittest.TestCase):
    def _git(self, cwd: Path, *args: str) -> None:
        subprocess.run(
            ["git", "-C", str(cwd), *args],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def test_sync_blocks_dirty_repo_without_touching_files(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            repos = root / "repos"
            target = repos / "lstest"
            target.mkdir(parents=True)
            self._git(target, "init")
            self._git(target, "config", "user.email", "test@example.invalid")
            self._git(target, "config", "user.name", "test")
            tracked = target / "tracked.txt"
            tracked.write_text("base\n", encoding="utf-8")
            self._git(target, "add", "tracked.txt")
            self._git(target, "commit", "-m", "base")
            tracked.write_text("local change\n", encoding="utf-8")

            meta = {
                "commit": "e" * 40,
                "tarball": "lstest.tar.gz",
                "tarball_sha256": "f" * 64,
            }
            with mock.patch.object(workspace_sync, "_http_json", return_value=meta):
                report = workspace_sync.sync_one(
                    "lstest",
                    repos_root=repos,
                    repo_base="https://example.invalid/noahsark/repos",
                    timeout=1.0,
                    apply=True,
                    force=True,
                )
            self.assertEqual(report["code"], "BLOCKED_LOCAL_DIRTY")
            self.assertFalse(report["ok"])
            self.assertEqual(tracked.read_text(encoding="utf-8"), "local change\n")


class TaskFreshnessGateTests(unittest.TestCase):
    def test_platform_task_blocks_stale_client(self) -> None:
        stale = {
            "schema": "ark.client-freshness.v1",
            "ok": False,
            "status": "STALE",
            "code": "BLOCKED_CLIENT_STALE",
            "problems": ["runtime_version mismatch"],
            "blockers": [],
        }
        with tempfile.TemporaryDirectory() as raw:
            with mock.patch.object(task_gate, "client_freshness", return_value=stale):
                with self.assertRaises(task_gate.TaskGateError) as caught:
                    task_gate.create_task(
                        "T-STALE", root=raw, issue_id="T-STALE", context="platform_agent"
                    )
        self.assertEqual(caught.exception.code, "BLOCKED_CLIENT_STALE")

    def test_platform_task_blocks_stale_session(self) -> None:
        fresh = {
            "schema": "ark.client-freshness.v1",
            "ok": True,
            "status": "FRESH",
            "code": "OK",
            "problems": [],
            "blockers": [],
        }
        stale_session = {
            "schema": "ark.session-state.v1",
            "ok": False,
            "code": "BLOCKED_SESSION_STALE",
            "stale": True,
            "detail": "会话在体系更新前启动",
        }
        with tempfile.TemporaryDirectory() as raw:
            with mock.patch.object(task_gate, "client_freshness", return_value=fresh), \
                    mock.patch.object(task_gate, "_session_state", return_value=stale_session):
                with self.assertRaises(task_gate.TaskGateError) as caught:
                    task_gate.create_task(
                        "T-SESSION", root=raw, issue_id="T-SESSION", context="platform_agent"
                    )
        self.assertEqual(caught.exception.code, "BLOCKED_SESSION_STALE")

    def test_local_task_records_freshness_without_blocking(self) -> None:
        unknown = {
            "schema": "ark.client-freshness.v1",
            "ok": True,
            "status": "UNKNOWN",
            "code": "NA-INDEX-SNAPSHOT",
            "problems": [],
            "blockers": [],
        }
        with tempfile.TemporaryDirectory() as raw:
            with mock.patch.object(task_gate, "client_freshness", return_value=unknown):
                result = task_gate.create_task("T-LOCAL", root=raw, issue_id="T-LOCAL")
            record = json.loads((Path(result["task_dir"]) / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(record["client_freshness"]["status"], "UNKNOWN")
        self.assertEqual(result["task"]["status"], "CREATED")


if __name__ == "__main__":
    unittest.main()
