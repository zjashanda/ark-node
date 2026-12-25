from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "bin" / "agent-sync-bootstrap.py"


def load_module():
    spec = importlib.util.spec_from_file_location("agent_sync_bootstrap", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def write_fixture(root: Path, commit: str = "a" * 40) -> tuple[Path, Path, Path]:
    package_root = root / "source"
    package = package_root / "ark_node"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("__version__ = 'test'\n", encoding="utf-8")
    (package / "__main__.py").write_text("print('ok')\n", encoding="utf-8")
    tarball = root / "ark-node-test.tar.gz"
    with tarfile.open(tarball, "w:gz") as archive:
        for path in sorted(package_root.rglob("*")):
            archive.add(path, arcname=str(path.relative_to(package_root)))
    data = tarball.read_bytes()
    meta = {
        "commit": commit,
        "tarball": tarball.name,
        "tarball_sha256": hashlib.sha256(data).hexdigest(),
        "tarball_bytes": len(data),
    }
    meta_path = root / "latest.json"
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    index_path = root / "index.json"
    index_path.write_text(
        json.dumps(
            {
                "schema": "ark.noahsark-index.v2",
                "version": "test",
                "git": {"repo": "zjashanda/ark-node", "commit": commit},
                "agent_instruction_sync": {"status": "available", "enforce": True},
            }
        ),
        encoding="utf-8",
    )
    return index_path, meta_path, tarball


class AgentSyncBootstrapTests(unittest.TestCase):
    def test_prepare_runner_downloads_verifies_and_reuses_cache(self) -> None:
        module = load_module()
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            index, meta, _tarball = write_fixture(root)
            runner, info = module.prepare_runner(
                index_uri=index.as_uri(),
                meta_uri=meta.as_uri(),
                cache_dir=str(root / "cache"),
                timeout=5,
            )
            self.assertTrue((runner / "ark_node" / "__init__.py").is_file())
            self.assertFalse(info["reused"])
            current = json.loads((runner.parent / "current.json").read_text(encoding="utf-8"))
            self.assertEqual(current["schema"], "ark.runner.current.v1")
            self.assertEqual(current["commit"], "a" * 40)
            self.assertEqual(current["tarball_sha256"], info["tarball_sha256"])
            self.assertEqual(current["path"], str(runner))
            runner2, info2 = module.prepare_runner(
                index_uri=index.as_uri(),
                meta_uri=meta.as_uri(),
                cache_dir=str(root / "cache"),
                timeout=5,
            )
            self.assertEqual(runner, runner2)
            self.assertTrue(info2["reused"])

    def test_commit_mismatch_is_blocked(self) -> None:
        module = load_module()
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            index, meta, _tarball = write_fixture(root)
            payload = json.loads(meta.read_text(encoding="utf-8"))
            payload["commit"] = "b" * 40
            meta.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(module.BootstrapError) as caught:
                module.prepare_runner(
                    index_uri=index.as_uri(),
                    meta_uri=meta.as_uri(),
                    cache_dir=str(root / "cache"),
                    timeout=5,
                )
            self.assertEqual(caught.exception.code, "BLOCKED_ARK_NODE_UNAVAILABLE")
            self.assertEqual(caught.exception.stage, "verify")

    def test_tarball_sha_mismatch_is_blocked(self) -> None:
        module = load_module()
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            index, meta, _tarball = write_fixture(root)
            payload = json.loads(meta.read_text(encoding="utf-8"))
            payload["tarball_sha256"] = "0" * 64
            meta.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(module.BootstrapError) as caught:
                module.prepare_runner(
                    index_uri=index.as_uri(),
                    meta_uri=meta.as_uri(),
                    cache_dir=str(root / "cache"),
                    timeout=5,
                )
            self.assertEqual(caught.exception.stage, "verify")

    def test_prepare_only_cli_emits_json(self) -> None:
        module = load_module()
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            index, meta, _tarball = write_fixture(root)
            output = io.StringIO()
            from contextlib import redirect_stdout

            with redirect_stdout(output):
                code = module.main(
                    [
                        "--index-uri",
                        index.as_uri(),
                        "--runner-meta-uri",
                        meta.as_uri(),
                        "--cache-dir",
                        str(root / "cache"),
                        "--prepare-only",
                    ]
                )
            self.assertEqual(code, 0)
            payload = json.loads(output.getvalue())
            self.assertTrue(payload["ok"])
            self.assertTrue(Path(payload["runner"]).is_dir())
            current = json.loads(
                (Path(payload["runner"]).parent / "current.json").read_text(encoding="utf-8")
            )
            self.assertEqual(current["index_uri"], index.as_uri())


if __name__ == "__main__":
    unittest.main()
