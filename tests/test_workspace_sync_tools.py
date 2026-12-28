from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ark_node import workspace_sync


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args, **kwargs):
        return


class ToolsSyncTests(unittest.TestCase):
    def _serve(self, root: Path) -> tuple[ThreadingHTTPServer, str]:
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            lambda *a, **k: _QuietHandler(*a, directory=str(root), **k),
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, f"http://127.0.0.1:{server.server_port}"

    def _prepare(self, serving: Path, payload: bytes, *, status: str | None = None) -> Path:
        key = "win-x64" if workspace_sync._tools_platform_key() == "win-x64" else "linux-x64"
        binary = serving / "noahsark" / "tools" / "ffmpeg" / key / "v1" / "ffmpeg.bin"
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_bytes(payload)
        entry = {
            "version": "v1",
            "local_path": f"ffmpeg/{key}/v1/ffmpeg.bin",
            "oss_key": f"noahsark/tools/ffmpeg/{key}/v1/ffmpeg.bin",
            "sha256": _sha(payload),
            "bytes": len(payload),
        }
        if status:
            entry["status"] = status
        manifest = {
            "schema": "ark.tools-manifest.v1",
            "oss_object_base": "http://127.0.0.1:0",  # replaced below
            "tools": {"ffmpeg": {key: entry}},
        }
        return binary, manifest

    def test_install_then_up_to_date(self) -> None:
        payload = b"tool-binary"
        with tempfile.TemporaryDirectory() as tmp:
            serving = Path(tmp) / "serving"
            binary, manifest = self._prepare(serving, payload)
            server, base = self._serve(serving)
            try:
                manifest["oss_object_base"] = base
                (serving / "tools").mkdir(parents=True, exist_ok=True)
                (serving / "tools" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                workspace = Path(tmp) / "ws"
                first = workspace_sync.sync_tools(
                    workspace_root=workspace,
                    tools_base=f"{base}/tools",
                    timeout=5,
                    apply=True,
                )
                target = workspace / "tools" / manifest["tools"]["ffmpeg"][workspace_sync._tools_platform_key()]["local_path"]
                self.assertTrue(first["ok"], first)
                self.assertTrue(target.is_file())
                self.assertEqual(target.read_bytes(), payload)
                second = workspace_sync.sync_tools(
                    workspace_root=workspace,
                    tools_base=f"{base}/tools",
                    timeout=5,
                    apply=True,
                )
                entry = second["tools"]["ffmpeg"]
                self.assertEqual(entry["action"], "up-to-date", second)
            finally:
                server.shutdown()

    def test_sha_mismatch_keeps_existing_file(self) -> None:
        payload = b"tool-binary"
        with tempfile.TemporaryDirectory() as tmp:
            serving = Path(tmp) / "serving"
            binary, manifest = self._prepare(serving, payload)
            server, base = self._serve(serving)
            try:
                key = workspace_sync._tools_platform_key()
                rel = manifest["tools"]["ffmpeg"][key]["local_path"]
                manifest["oss_object_base"] = base
                manifest["tools"]["ffmpeg"][key]["sha256"] = "0" * 64
                (serving / "tools").mkdir(parents=True, exist_ok=True)
                (serving / "tools" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                workspace = Path(tmp) / "ws"
                target = workspace / "tools" / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"good-old-version")
                report = workspace_sync.sync_tools(
                    workspace_root=workspace,
                    tools_base=f"{base}/tools",
                    timeout=5,
                    apply=True,
                    force=True,
                )
                self.assertFalse(report["ok"], report)
                self.assertEqual(report["tools"]["ffmpeg"]["code"], "BLOCKED_TOOL_SHA256")
                self.assertEqual(target.read_bytes(), b"good-old-version")
            finally:
                server.shutdown()

    def test_pending_entry_is_skipped(self) -> None:
        payload = b"tool-binary"
        with tempfile.TemporaryDirectory() as tmp:
            serving = Path(tmp) / "serving"
            binary, manifest = self._prepare(serving, payload, status="PENDING")
            server, base = self._serve(serving)
            try:
                manifest["oss_object_base"] = base
                (serving / "tools").mkdir(parents=True, exist_ok=True)
                (serving / "tools" / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                report = workspace_sync.sync_tools(
                    workspace_root=Path(tmp) / "ws",
                    tools_base=f"{base}/tools",
                    timeout=5,
                    apply=True,
                )
                self.assertTrue(report["ok"], report)
                self.assertEqual(report["tools"]["ffmpeg"]["code"], "SKIP_PENDING")
            finally:
                server.shutdown()

    def test_tools_base_derived_from_repos_base(self) -> None:
        self.assertEqual(
            workspace_sync.tools_base_from("https://host/noahsark/repos"),
            "https://host/noahsark/tools",
        )

    def test_flat_ark_tools_v1_manifest_install_by_name(self) -> None:
        """The OSS release manifest is a flat list, not the legacy dict."""
        payload = b"param([switch]$Check)\nexit 0\n"
        with tempfile.TemporaryDirectory() as tmp:
            serving = Path(tmp) / "serving"
            script = serving / "noahsark" / "tools" / "ark-sync-v1.ps1"
            script.parent.mkdir(parents=True, exist_ok=True)
            script.write_bytes(payload)
            server, base = self._serve(serving)
            try:
                manifest = {
                    "schema": "ark.tools.v1",
                    "version": "2.9.42",
                    "tools": [
                        {
                            "name": "ark-sync-v1.ps1",
                            "url": f"{base}/noahsark/tools/ark-sync-v1.ps1",
                            "bytes": len(payload),
                            "sha256": _sha(payload),
                        }
                    ],
                }
                (serving / "tools").mkdir(parents=True, exist_ok=True)
                (serving / "tools" / "manifest.json").write_text(
                    json.dumps(manifest), encoding="utf-8"
                )
                workspace = Path(tmp) / "ws"
                report = workspace_sync.sync_tools(
                    workspace_root=workspace,
                    tools_base=f"{base}/tools",
                    timeout=5,
                    apply=True,
                )
                target = workspace / "tools" / "ark-sync-v1.ps1"
                self.assertTrue(report["ok"], report)
                self.assertTrue(target.is_file(), report)
                self.assertEqual(payload, target.read_bytes())
                self.assertEqual("installed", report["tools"]["ark-sync-v1.ps1"]["action"])
                self.assertEqual("2.9.42", report["tools"]["ark-sync-v1.ps1"]["version"])
            finally:
                server.shutdown()
