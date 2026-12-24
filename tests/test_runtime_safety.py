from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ark_node import runtime


class RetireDirTests(unittest.TestCase):
    def test_retire_moves_dir_aside(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "venvs" / "noahsark"
            target.mkdir(parents=True)
            (target / "marker.txt").write_text("old", encoding="utf-8")
            stale = runtime._retire_dir(target)
            self.assertIsNotNone(stale)
            self.assertFalse(target.exists())
            self.assertTrue(stale.exists())
            self.assertEqual((stale / "marker.txt").read_text(encoding="utf-8"), "old")

    def test_retire_missing_dir_is_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(runtime._retire_dir(Path(tmp) / "absent"))


class RestoreCurrentTests(unittest.TestCase):
    def test_restore_previous_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "current.json"
            path.write_text("{new}", encoding="utf-8")
            runtime._restore_current(path, b"{old}")
            self.assertEqual(path.read_text(encoding="utf-8"), "{old}")

    def test_restore_removes_when_no_previous(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "current.json"
            path.write_text("{new}", encoding="utf-8")
            runtime._restore_current(path, None)
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
