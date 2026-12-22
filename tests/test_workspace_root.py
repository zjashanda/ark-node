import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ark_node import util


def _env(**overrides: str) -> dict:
    env = dict(os.environ)
    env.pop("ARK_WORKSPACE_ROOT", None)
    env.update(overrides)
    return env


class WorkspaceRootTests(unittest.TestCase):
    def test_env_override_wins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, _env(ARK_WORKSPACE_ROOT=tmp), clear=True):
                self.assertEqual(util.workspace_root(), Path(tmp).resolve())
                self.assertEqual(util.workspace_root_source(), "env")

    def test_posix_default_is_home_workspace(self) -> None:
        env = _env()
        env.pop("ARK_NODE_HOME", None)
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(util, "is_windows", return_value=False):
                self.assertEqual(
                    util.workspace_root(),
                    (Path.home() / "workspace").resolve(),
                )
                self.assertEqual(util.workspace_root_source(), "platform-default")

    def test_node_config_wins_over_platform_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            target = home / "ws"
            (home / "workspace.json").write_text(
                json.dumps({"schema": "ark.node-workspace.v1", "workspace_root": str(target)}),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, _env(ARK_NODE_HOME=str(home)), clear=True):
                with mock.patch.object(util, "is_windows", return_value=False):
                    self.assertEqual(util.workspace_root(), target.resolve())
                    self.assertEqual(util.workspace_root_source(), "config")

    def test_env_wins_over_node_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "workspace.json").write_text(
                json.dumps({"workspace_root": str(home / "ignored")}), encoding="utf-8"
            )
            env = _env(ARK_NODE_HOME=str(home), ARK_WORKSPACE_ROOT=str(home / "from-env"))
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(util.workspace_root(), (home / "from-env").resolve())
                self.assertEqual(util.workspace_root_source(), "env")

    def test_windows_uses_fixed_d_drive_and_creates_later(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.dict(os.environ, _env(ARK_NODE_HOME=str(home)), clear=True):
                with mock.patch.object(util, "is_windows", return_value=True), \
                     mock.patch.object(util, "windows_d_drive_is_fixed", return_value=True):
                    self.assertEqual(util.workspace_root(), Path(r"D:\zhsh\workspace").resolve())
                    self.assertEqual(util.workspace_root_source(), "legacy")

    def test_windows_without_d_drive_uses_userprofile_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.dict(os.environ, _env(ARK_NODE_HOME=str(home)), clear=True):
                with mock.patch.object(util, "is_windows", return_value=True), \
                     mock.patch.object(util, "windows_d_drive_is_fixed", return_value=False), \
                     mock.patch.object(Path, "home", return_value=home):
                    self.assertEqual(util.workspace_root(), (home / "workspace").resolve())
                    self.assertEqual(util.workspace_root_source(), "platform-default")

    def test_path_summary_exposes_repos_and_task_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, _env(ARK_WORKSPACE_ROOT=tmp), clear=True):
                summary = util.path_summary()
            root = Path(tmp).resolve()
            self.assertEqual(summary["workspace_root"], str(root))
            self.assertEqual(summary["repos_root"], str((root / "repos").resolve()))
            self.assertEqual(summary["task_root"], str((root / "tasks").resolve()))
            self.assertTrue(summary["writable"]["workspace_root"])
            self.assertEqual(summary["workspace_root_source"], "env")

    def test_task_create_fails_closed_when_root_unwritable(self) -> None:
        from ark_node import task_gate

        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "file-not-dir"
            blocker.write_text("x", encoding="utf-8")
            env = _env(ARK_TASK_ROOT=str(blocker / "tasks"))
            with mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(task_gate.TaskGateError) as ctx:
                    task_gate.create_task("LOCAL-T1", context="local_session")
            self.assertEqual(ctx.exception.code, "BLOCKED_WORKDIR_POLICY")
            self.assertIn("任务根不可写", ctx.exception.detail)


if __name__ == "__main__":
    unittest.main()