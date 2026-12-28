from __future__ import annotations

import functools
import hashlib
import http.server
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = ROOT / "templates" / "node" / "ark-bootstrap.ps1"
SYNC = ROOT / "templates" / "sync" / "ark-sync-v1.ps1"
POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")
TAR = shutil.which("tar.exe") or shutil.which("tar")


def make_test_temp() -> tempfile.TemporaryDirectory[str]:
    """Use a non-C: temp root on Windows so the formal workspace gate applies."""
    if os.name == "nt" and Path("D:/").exists():
        base = Path("D:/tmp/ark-node-bootstrap-tests")
        base.mkdir(parents=True, exist_ok=True)
        return tempfile.TemporaryDirectory(dir=str(base))
    return tempfile.TemporaryDirectory()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tool_entry(name: str, url: str, data: bytes) -> dict:
    return {"name": name, "url": url, "bytes": len(data), "sha256": sha256(data)}


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        pass


class OssServer:
    def __init__(self, root: Path) -> None:
        handler = functools.partial(QuietHandler, directory=str(root))
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def __enter__(self) -> "OssServer":
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def make_index(base: str, version: str, pins: dict[str, str] | None = None) -> dict:
    pins = pins or {}
    items = [
        {"id": f"git.{name}", "kind": "git", "source_commit": commit}
        for name, commit in pins.items()
    ]
    return {
        "schema": "ark.noahsark-index.v2",
        "version": version,
        "git": {"repo": "zjashanda/ark-node", "commit": "f" * 40},
        "tools_manifest": {
            "schema": "ark.tools.v1",
            "version": version,
            "uri": f"{base}/tools/manifest.json",
        },
        "node_bootstrap": {
            "schema": "ark.node-bootstrap.v1",
            "version": version,
            "windows": {"uri": f"{base}/tools/ark-bootstrap.ps1"},
        },
        "items": items,
    }


def parse_receipt(stdout: str) -> dict:
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError(f"no JSON receipt in output:\n{stdout}")


def run_bootstrap(index_url: str, workspace: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess[str]:
    command = [
        str(POWERSHELL), "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-File", str(BOOTSTRAP),
        "-IndexUrl", index_url,
        "-Workspace", str(workspace),
        *args,
    ]
    merged = os.environ.copy()
    merged.update(env or {})
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        env=merged,
    )


def blocker_codes(receipt: dict) -> set[str]:
    return {str(item.get("code")) for item in receipt.get("blockers") or [] if isinstance(item, dict)}


@unittest.skipUnless(POWERSHELL, "PowerShell is required for bootstrap tests")
class NodeBootstrapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = make_test_temp()
        self.root = Path(self.tmp.name)
        self.oss = self.root / "oss"
        self.workspace = self.root / "workspace"
        self.oss.mkdir(parents=True)
        self.version = "9.9.9"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def prepare_tools(self, bootstrap_sha: str | None = None) -> dict:
        bootstrap_data = BOOTSTRAP.read_bytes()
        sync_data = SYNC.read_bytes()
        runner_data = b"# runner\n"
        (self.oss / "tools").mkdir(parents=True, exist_ok=True)
        (self.oss / "tools" / "ark-bootstrap.ps1").write_bytes(bootstrap_data)
        (self.oss / "tools" / "ark-sync-v1.ps1").write_bytes(sync_data)
        (self.oss / "tools" / "agent-sync-bootstrap.py").write_bytes(runner_data)
        manifest = {
            "schema": "ark.tools.v1",
            "version": self.version,
            "tools": [
                tool_entry("ark-bootstrap.ps1", "", bootstrap_data),
                tool_entry("ark-sync-v1.ps1", "", sync_data),
                tool_entry("agent-sync-bootstrap.py", "", runner_data),
            ],
        }
        for item in manifest["tools"]:
            item["url"] = f"{self.base}/tools/{item['name']}"
        if bootstrap_sha:
            for item in manifest["tools"]:
                if item["name"] == "ark-bootstrap.ps1":
                    item["sha256"] = bootstrap_sha
        write_json(self.oss / "tools" / "manifest.json", manifest)
        return manifest

    def start_server(self) -> OssServer:
        server = OssServer(self.oss)
        server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        self.base = server.base
        return server


    def test_check_is_read_only_on_blank_workspace(self) -> None:
        self.start_server()
        pins = {name: str(index) * 40 for index, name in enumerate(("ark-node", "lstest", "burner", "usb-tree"), 1)}
        write_json(self.oss / "index.json", make_index(self.base, self.version, pins))
        self.prepare_tools()

        result = run_bootstrap(f"{self.base}/index.json", self.workspace, "-Check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        receipt = parse_receipt(result.stdout)
        self.assertEqual(receipt["status"], "PREVIEW")
        self.assertFalse(self.workspace.exists())
        self.assertIn("repos/ark-node:MISSING", receipt["missing"])
        self.assertNotIn("BLOCKED_REPO_UNPINNED", blocker_codes(receipt))

    def test_missing_tools_manifest_blocks(self) -> None:
        self.start_server()
        index = make_index(self.base, self.version, {})
        index.pop("tools_manifest")
        index.pop("node_bootstrap")
        write_json(self.oss / "index.json", index)

        result = run_bootstrap(f"{self.base}/index.json", self.workspace, "-Check")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        receipt = parse_receipt(result.stdout)
        self.assertEqual(receipt["status"], "BLOCKED")
        self.assertIn("BLOCKED_OSS_METADATA_INCOMPLETE", blocker_codes(receipt))

    def test_stale_bootstrap_bytes_blocks(self) -> None:
        self.start_server()
        pins = {name: str(index) * 40 for index, name in enumerate(("ark-node", "lstest", "burner", "usb-tree"), 1)}
        write_json(self.oss / "index.json", make_index(self.base, self.version, pins))
        self.prepare_tools(bootstrap_sha="a" * 64)

        result = run_bootstrap(f"{self.base}/index.json", self.workspace, "-Check")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        receipt = parse_receipt(result.stdout)
        self.assertIn("BLOCKED_BOOTSTRAP_STALE", blocker_codes(receipt))

    def test_git_commit_is_not_used_as_repo_pin(self) -> None:
        self.start_server()
        index = make_index(self.base, self.version, {})
        index["items"] = [{"id": f"git.{name}", "kind": "git"} for name in ("ark-node", "lstest", "burner", "usb-tree")]
        write_json(self.oss / "index.json", index)
        self.prepare_tools()

        result = run_bootstrap(f"{self.base}/index.json", self.workspace, "-Check")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        receipt = parse_receipt(result.stdout)
        self.assertIn("BLOCKED_REPO_UNPINNED", blocker_codes(receipt))

    def test_canonical_runtime_lock_is_resolved(self) -> None:
        self.start_server()
        pins = {name: str(index) * 40 for index, name in enumerate(("ark-node", "lstest", "burner", "usb-tree"), 1)}
        write_json(self.oss / "index.json", make_index(self.base, self.version, pins))
        self.prepare_tools()

        requirements = b"pygame==2.6.1\n"
        req_path = self.workspace / "runtime" / "requirements" / "runtime.lock"
        req_path.parent.mkdir(parents=True)
        req_path.write_bytes(requirements)
        lock = {
            "schema": "ark.runtime.lock.v1",
            "runtime_version": "runtime-test",
            "requirements": {
                "path": "requirements/runtime.lock",
                "bytes": len(requirements),
                "sha256": sha256(requirements),
            },
            "platforms": {},
        }
        write_json(self.workspace / "runtime" / "runtime.lock.json", lock)

        result = run_bootstrap(f"{self.base}/index.json", self.workspace, "-Check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        receipt = parse_receipt(result.stdout)
        self.assertEqual(receipt["runtime_lock"]["status"], "OK")
        self.assertEqual(receipt["runtime_lock"]["source"], "runtime/runtime.lock.json")

        req_path.unlink()
        result = run_bootstrap(f"{self.base}/index.json", self.workspace, "-Check")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        receipt = parse_receipt(result.stdout)
        self.assertIn("BLOCKED_RUNTIME_LOCK", blocker_codes(receipt))


    @unittest.skipUnless(TAR, "tar.exe is required for the apply test")
    def test_apply_builds_workspace_and_repos(self) -> None:
        self.start_server()
        names = ("ark-node", "lstest", "burner", "usb-tree")
        pins = {name: str(index) * 40 for index, name in enumerate(names, 1)}
        write_json(self.oss / "index.json", make_index(self.base, self.version, pins))
        self.prepare_tools()

        plan_lines = [
            "schema=ark.sync.plan.v1",
            "plan_version=1",
            "engine_min=1",
            f"release={self.version}",
        ]
        for name in names:
            archive = self.oss / "repos" / f"{name}.tar.gz"
            archive.parent.mkdir(parents=True, exist_ok=True)
            with tarfile.open(archive, "w:gz") as tar:
                content = f"{name}\n".encode("utf-8")
                info = tarfile.TarInfo(name="README.txt")
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
            data = archive.read_bytes()
            plan_lines += [
                "",
                "[repo]",
                f"name={name}",
                f"commit={pins[name]}",
                f"url={self.base}/repos/{name}.tar.gz",
                f"sha256={sha256(data)}",
                f"bytes={len(data)}",
                f"dest=repos/{name}",
            ]
        plan_text = "\n".join(plan_lines) + "\n"
        plan_bytes = plan_text.encode("utf-8")
        (self.oss / "sync" / "plans").mkdir(parents=True, exist_ok=True)
        (self.oss / "sync" / "plans" / f"{self.version}.txt").write_bytes(plan_bytes)
        pointer = (
            "schema=ark.sync.pointer.v1\n"
            f"release={self.version}\n"
            f"plan_url={self.base}/sync/plans/{self.version}.txt\n"
            f"plan_sha256={sha256(plan_bytes)}\n"
            f"plan_bytes={len(plan_bytes)}\n"
            "previous=\n"
        )
        (self.oss / "sync" / "latest.txt").write_text(pointer, encoding="utf-8")

        result = run_bootstrap(
            f"{self.base}/index.json",
            self.workspace,
            "-Apply",
            "-NodeOnly",
            "-SkipRuntime",
            "-AllowDevBootstrap",
            env={"ARK_SYNC_POINTER": f"{self.base}/sync/latest.txt"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        receipt = parse_receipt(result.stdout)
        self.assertEqual(receipt["status"], "COMPLETE", receipt)
        for state in receipt["repos"]:
            self.assertEqual(state["status"], "OK", state)
        for name in names:
            self.assertTrue((self.workspace / "repos" / name / "README.txt").is_file(), name)

        second = run_bootstrap(f"{self.base}/index.json", self.workspace, "-Check")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        receipt = parse_receipt(second.stdout)
        self.assertFalse([item for item in receipt["missing"] if item.startswith("repos/")], receipt["missing"])


if __name__ == "__main__":
    unittest.main()
