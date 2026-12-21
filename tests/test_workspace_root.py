import os
import unittest
from pathlib import Path
from unittest import mock

from ark_node import util


class WorkspaceRootTests(unittest.TestCase):
    def test_env_override_wins(self) -> None:
        with mock.patch.dict(os.environ, {"ARK_WORKSPACE_ROOT": "/tmp/ark-ws"}):
            self.assertEqual(util.workspace_root(), Path("/tmp/ark-ws").resolve())

    def test_posix_default_is_home_workspace(self) -> None:
        env = dict(os.environ)
        env.pop("ARK_WORKSPACE_ROOT", None)
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(util, "is_windows", return_value=False):
                self.assertEqual(
                    util.workspace_root(),
                    (Path.home() / "workspace").resolve(),
                )


if __name__ == "__main__":
    unittest.main()
