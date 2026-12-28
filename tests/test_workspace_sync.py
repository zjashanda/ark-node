from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import tempfile
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from ark_node import workspace_sync


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args, **kwargs):  # noqa: D401 - silence test server
        return


def _build_package(root: Path) -> Path:
    files = {
        "bin/demo.txt": b"hello\n",
        "README.md": b"demo package\n",
    }
    tarball = root / "demo-abc123.tar.gz"
    with tarfile.open(tarball, "w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return tarball


class WorkspaceSyncTests(unittest.TestCase):
    def _serve(self, root: Path) -> tuple[ThreadingHTTPServer, str]:
        server = ThreadingHTTPServer(("127.0.0.1", 0), lambda *a, **k: _QuietHandler(*a, directory=str(root), **k))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, f"http://127.0.0.1:{server.server_port}/repos"

    def test_sync_installs_and_repairs_deleted_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            serving = Path(tmp) / "serving"
            (serving / "repos" / "demo").mkdir(parents=True)
            tarball = _build_package(serving / "repos" / "demo")
            files = [
                {"path": "bin/demo.txt", "bytes": 6, "sha256": _sha(b"hello\n")},
                {"path": "README.md", "bytes": 13, "sha256": _sha(b"demo package\n")},
            ]
            meta = {
                "commit": "abc123def456",
                "tarball": tarball.name,
                "tarball_sha256": _sha(tarball.read_bytes()),
                "tarball_bytes": tarball.stat().st_size,
                "files": files,
            }
            (serving / "repos" / "demo" / "latest.json").write_text(json.dumps(meta), encoding="utf-8")
            server, base = self._serve(serving)
            try:
                repos = Path(tmp) / "repos"
                first = workspace_sync.sync_one("demo", repos_root=repos, repo_base=base, timeout=5, apply=True, force=False)
                self.assertTrue(first["ok"], first)
                target = repos / "demo"
                (target / "bin" / "demo.txt").unlink()
                second = workspace_sync.sync_one("demo", repos_root=repos, repo_base=base, timeout=5, apply=True, force=False)
                self.assertTrue(second["ok"], second)
                self.assertTrue((target / "bin" / "demo.txt").is_file())
                self.assertEqual((target / ".ark_version").read_text(encoding="utf-8").strip(), meta["commit"])
            finally:
                server.shutdown()

    def test_sync_many_skips_network_after_same_day_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            serving = Path(tmp) / "serving"
            (serving / "repos" / "demo").mkdir(parents=True)
            tarball = _build_package(serving / "repos" / "demo")
            files = [
                {"path": "bin/demo.txt", "bytes": 6, "sha256": _sha(b"hello\n")},
                {"path": "README.md", "bytes": 13, "sha256": _sha(b"demo package\n")},
            ]
            meta = {
                "commit": "abc123def456",
                "tarball": tarball.name,
                "tarball_sha256": _sha(tarball.read_bytes()),
                "tarball_bytes": tarball.stat().st_size,
                "files": files,
            }
            (serving / "repos" / "demo" / "latest.json").write_text(json.dumps(meta), encoding="utf-8")
            server, base = self._serve(serving)
            repos = Path(tmp) / "repos"
            try:
                first = workspace_sync.sync_many(["demo"], repos_root=repos, repo_base=base,
                                                  timeout=5, apply=True, force=False)
                self.assertTrue(first["ok"], first)
            finally:
                server.shutdown()
            second = workspace_sync.sync_many(["demo"], repos_root=repos, repo_base=base,
                                               timeout=5, apply=True, force=False)
            self.assertTrue(second["ok"], second)
            self.assertEqual(second["repos"]["demo"]["action"], "daily-up-to-date")
            state = json.loads((repos / "last_sync.json").read_text(encoding="utf-8"))
            self.assertEqual(state["repos"]["demo"]["commit"], meta["commit"])

    def test_bad_tarball_sha_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            serving = Path(tmp) / "serving"
            (serving / "repos" / "demo").mkdir(parents=True)
            tarball = _build_package(serving / "repos" / "demo")
            meta = {
                "commit": "abc123def456",
                "tarball": tarball.name,
                "tarball_sha256": "0" * 64,
                "files": [],
            }
            (serving / "repos" / "demo" / "latest.json").write_text(json.dumps(meta), encoding="utf-8")
            server, base = self._serve(serving)
            try:
                report = workspace_sync.sync_one("demo", repos_root=Path(tmp) / "repos", repo_base=base,
                                                 timeout=5, apply=True, force=False)
            finally:
                server.shutdown()
        self.assertFalse(report["ok"])
        self.assertEqual(report["code"], "BLOCKED_PACKAGE_SHA256")

    def test_install_retries_transient_access_denied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / "staging"
            staging.mkdir()
            (staging / "demo.txt").write_text("demo\n", encoding="utf-8")
            target = root / "repos" / "demo"
            target.parent.mkdir()
            original = Path.rename
            calls = {"count": 0}

            def flaky_rename(self, other):
                calls["count"] += 1
                if calls["count"] == 1:
                    raise PermissionError(13, "transient access denied", str(self))
                return original(self, other)

            with mock.patch.object(Path, "rename", flaky_rename):
                result = workspace_sync._install_staged(staging, target, root / ".lkg", "abc123")

            self.assertTrue((target / "demo.txt").is_file())
            self.assertEqual((target / ".ark_version").read_text(encoding="utf-8").strip(), "abc123")
            self.assertEqual(result["backup"], "")


class RepoBaseOverrideTests(unittest.TestCase):
    def test_env_repo_base_is_honored_when_not_passed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ,
            {"ARK_REPO_BASE": "https://example.test/noahsark/candidates/2.9.43/repos"},
            clear=False,
        ):
            report = workspace_sync.sync_many(
                ["ark-node"], repos_root=Path(tmp) / "repos", apply=False
            )
        self.assertEqual(
            report["repo_base"],
            "https://example.test/noahsark/candidates/2.9.43/repos",
        )

    def test_default_repo_base_used_without_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {}, clear=False
        ):
            os.environ.pop("ARK_REPO_BASE", None)
            report = workspace_sync.sync_many(
                ["ark-node"], repos_root=Path(tmp) / "repos", apply=False
            )
        self.assertEqual(report["repo_base"], workspace_sync.DEFAULT_REPO_BASE)

    def test_explicit_repo_base_wins_over_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"ARK_REPO_BASE": "https://example.test/env"}, clear=False
        ):
            report = workspace_sync.sync_many(
                ["ark-node"],
                repos_root=Path(tmp) / "repos",
                repo_base="https://example.test/explicit",
                apply=False,
            )
        self.assertEqual(report["repo_base"], "https://example.test/explicit")


if __name__ == "__main__":
    unittest.main()
