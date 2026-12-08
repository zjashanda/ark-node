import argparse
import hashlib
import json
import re
import tempfile
import unittest
from pathlib import Path

from ark_node import bootstrap

INDEX_URL = "https://host.example/noahsark/index.json"
MANIFEST_URL = "https://host.example/noahsark/agent-layers/manifest.json"


def write_layer(root: Path, name: str, text: str) -> dict:
    path = root / name
    data = text.encode("utf-8")
    path.write_bytes(data)
    return {"uri": name, "version": "test-1", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def write_index(root: Path, manifest_name: str = "manifest.json") -> Path:
    index = {
        "version": "test-index-1",
        "agent_bootstrap": {"schema": "ark.agent-bootstrap.v1"},
        "agent_instruction_sync": {
            "schema": "ark.agent-instruction-sync.v1",
            "status": "planned",
            "manifest_uri": manifest_name,
            "preserve_markers": ["L1_ROLE"],
            "replace_markers": ["L2_BASE", "L3_SYSTEM"],
        },
    }
    path = root / "index.json"
    path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    return path


def write_manifest(root: Path, l2: str, l3: str, overlays: dict[str, str] | None = None) -> None:
    manifest = {
        "version": "layers-1",
        "layers": {"l2": write_layer(root, "l2.md", l2), "l3": write_layer(root, "l3.md", l3)},
    }
    if overlays:
        manifest["overlays"] = {
            name: write_layer(root, f"{name}.md", text) for name, text in overlays.items()
        }
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def args(index: Path, agent_dir: Path) -> argparse.Namespace:
    return argparse.Namespace(
        index_uri=str(index),
        agent_dir=str(agent_dir),
        node="test-node",
        platform="opencode",
        session_name="opencode-test-node",
        session_id="session-test-1",
        session_created_at="2026-12-07 20:00:00",
        runtime="Opencode (test-node)",
        timeout=5.0,
        dry_run=False,
        json=True,
    )


def l1_block(document: str) -> str:
    match = re.search(
        r"<!--\s*L1_ROLE:BEGIN\s*-->.*?<!--\s*L1_ROLE:END\s*-->",
        document,
        re.DOTALL,
    )
    assert match is not None
    return match.group(0)


class UriResolutionTests(unittest.TestCase):
    def test_index_json_from_markdown(self):
        self.assertEqual(
            bootstrap._index_json_uri("https://host.example/noahsark/index.md"),
            "https://host.example/noahsark/index.json",
        )

    def test_root_prefixed_manifest_has_no_double_prefix(self):
        self.assertEqual(
            bootstrap._resolve_uri("noahsark/agent-layers/manifest.json", INDEX_URL),
            MANIFEST_URL,
        )

    def test_same_directory_relative_manifest(self):
        self.assertEqual(
            bootstrap._resolve_uri("agent-layers/manifest.json", INDEX_URL),
            MANIFEST_URL,
        )

    def test_root_absolute_manifest(self):
        self.assertEqual(
            bootstrap._resolve_uri("/noahsark/agent-layers/manifest.json", INDEX_URL),
            MANIFEST_URL,
        )

    def test_absolute_manifest_url_is_untouched(self):
        absolute = "https://cdn.example/assets/layers/manifest.json"
        self.assertEqual(bootstrap._resolve_uri(absolute, INDEX_URL), absolute)

    def test_manifest_layer_link_same_directory(self):
        self.assertEqual(
            bootstrap._resolve_uri("l2.md", MANIFEST_URL),
            "https://host.example/noahsark/agent-layers/l2.md",
        )

    def test_manifest_layer_link_root_prefixed(self):
        self.assertEqual(
            bootstrap._resolve_uri("noahsark/agent-layers/l3.md", MANIFEST_URL),
            "https://host.example/noahsark/agent-layers/l3.md",
        )

    def test_empty_manifest_uri_rejected(self):
        with self.assertRaises(bootstrap.BootstrapError):
            bootstrap._resolve_uri("", INDEX_URL)


class BootstrapTests(unittest.TestCase):
    def test_first_bootstrap_and_later_l1_preservation(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            agent_dir = root / ".noahsark" / "jinyiwei"
            write_manifest(root, "L2 first", "L3 first")
            index = write_index(root)

            self.assertEqual(bootstrap.run(args(index, agent_dir)), 0)
            first = (agent_dir / "agent.md").read_text(encoding="utf-8")
            self.assertIn("L1_ROLE:BEGIN", first)
            self.assertIn("L2 first", first)
            self.assertIn("L3 first", first)
            self.assertTrue((agent_dir / "session.json").exists())
            self.assertTrue((agent_dir / "sync-receipt.json").exists())

            accumulated = first.replace(
                "<!-- L1_ROLE:END -->",
                "本地验证经验：test-evidence\n<!-- L1_ROLE:END -->",
            )
            (agent_dir / "agent.md").write_text(accumulated, encoding="utf-8")
            write_manifest(root, "L2 second", "L3 second")
            self.assertEqual(bootstrap.run(args(index, agent_dir)), 0)
            second = (agent_dir / "agent.md").read_text(encoding="utf-8")
            self.assertIn("本地验证经验：test-evidence", second)
            self.assertIn("L2 second", second)
            self.assertIn("L3 second", second)
            self.assertNotIn("L2 first", second)
            receipt = json.loads((agent_dir / "sync-receipt.json").read_text(encoding="utf-8"))
            self.assertTrue(receipt["l1_preserved"])

    def test_l1_block_is_preserved_byte_for_byte(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            agent_dir = root / ".noahsark" / "jinyiwei"
            write_manifest(root, "L2 first", "L3 first")
            index = write_index(root)
            bootstrap.run(args(index, agent_dir))

            accumulated = (agent_dir / "agent.md").read_text(encoding="utf-8").replace(
                "<!-- L1_ROLE:END -->",
                "从业者手写笔记：保留原样\n\n<!-- L1_ROLE:END -->",
            )
            (agent_dir / "agent.md").write_text(accumulated, encoding="utf-8")
            before = l1_block(accumulated)

            write_manifest(root, "L2 second", "L3 second")
            self.assertEqual(bootstrap.run(args(index, agent_dir)), 0)
            after = l1_block((agent_dir / "agent.md").read_text(encoding="utf-8"))
            self.assertEqual(before.encode("utf-8"), after.encode("utf-8"))

    def test_overlay_written_and_removed_without_touching_l1(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            agent_dir = root / ".noahsark" / "jinyiwei"
            write_manifest(root, "L2 first", "L3 first", {"exec": "EXEC OVERLAY"})
            index = write_index(root)
            self.assertEqual(bootstrap.run(args(index, agent_dir)), 0)
            first = (agent_dir / "agent.md").read_text(encoding="utf-8")
            self.assertIn("OVERLAY_EXEC:BEGIN", first)
            self.assertIn("EXEC OVERLAY", first)

            accumulated = first.replace(
                "<!-- L1_ROLE:END -->", "local note\n<!-- L1_ROLE:END -->"
            )
            (agent_dir / "agent.md").write_text(accumulated, encoding="utf-8")
            write_manifest(root, "L2 second", "L3 second")
            self.assertEqual(bootstrap.run(args(index, agent_dir)), 0)
            second = (agent_dir / "agent.md").read_text(encoding="utf-8")
            self.assertNotIn("OVERLAY_EXEC", second)
            self.assertIn("local note", second)
            self.assertIn("L2 second", second)

    def test_legacy_document_without_l1_marker_is_migrated(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            agent_dir = root / ".noahsark" / "jinyiwei"
            agent_dir.mkdir(parents=True)
            legacy = (
                "legacy role text\n\n"
                "<!-- L2_BASE:BEGIN -->\nold l2\n<!-- L2_BASE:END -->\n"
                "<!-- L3_SYSTEM:BEGIN -->\nold l3\n<!-- L3_SYSTEM:END -->\n"
            )
            (agent_dir / "agent.md").write_text(legacy, encoding="utf-8")
            write_manifest(root, "L2 new", "L3 new")
            index = write_index(root)
            self.assertEqual(bootstrap.run(args(index, agent_dir)), 0)
            migrated = (agent_dir / "agent.md").read_text(encoding="utf-8")
            self.assertIn("legacy role text", migrated)
            self.assertEqual(migrated.count("L2_BASE:BEGIN"), 1)
            self.assertNotIn("old l2", migrated)
            self.assertIn("L2 new", migrated)

    def test_sha_mismatch_does_not_replace_existing_agent(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            agent_dir = root / ".noahsark" / "jinyiwei"
            write_manifest(root, "L2 first", "L3 first")
            index = write_index(root)
            bootstrap.run(args(index, agent_dir))
            before = (agent_dir / "agent.md").read_bytes()

            manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
            manifest["layers"]["l2"]["sha256"] = "0" * 64
            (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaises(bootstrap.BootstrapError):
                bootstrap.run(args(index, agent_dir))
            self.assertEqual(before, (agent_dir / "agent.md").read_bytes())

    def test_missing_manifest_fails_closed_without_touching_agent(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            agent_dir = root / ".noahsark" / "jinyiwei"
            write_manifest(root, "L2 first", "L3 first")
            index = write_index(root)
            bootstrap.run(args(index, agent_dir))
            before = (agent_dir / "agent.md").read_bytes()

            (root / "manifest.json").unlink()
            with self.assertRaises(bootstrap.BootstrapError):
                bootstrap.run(args(index, agent_dir))
            self.assertEqual(before, (agent_dir / "agent.md").read_bytes())

    def test_invalid_manifest_fails_closed_without_touching_agent(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            agent_dir = root / ".noahsark" / "jinyiwei"
            write_manifest(root, "L2 first", "L3 first")
            index = write_index(root)
            bootstrap.run(args(index, agent_dir))
            before = (agent_dir / "agent.md").read_bytes()

            (root / "manifest.json").write_text(
                json.dumps({"version": "broken", "layers": {"l2": {"uri": "l2.md"}}}),
                encoding="utf-8",
            )
            with self.assertRaises(bootstrap.BootstrapError):
                bootstrap.run(args(index, agent_dir))
            self.assertEqual(before, (agent_dir / "agent.md").read_bytes())

    def test_missing_manifest_uri_fails_closed_without_touching_agent(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            agent_dir = root / ".noahsark" / "jinyiwei"
            write_manifest(root, "L2 first", "L3 first")
            index = write_index(root)
            bootstrap.run(args(index, agent_dir))
            before = (agent_dir / "agent.md").read_bytes()

            index_json = json.loads(index.read_text(encoding="utf-8"))
            index_json["agent_instruction_sync"]["manifest_uri"] = ""
            index.write_text(json.dumps(index_json, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(bootstrap.BootstrapError):
                bootstrap.run(args(index, agent_dir))
            self.assertEqual(before, (agent_dir / "agent.md").read_bytes())

    def test_unsupported_status_fails_closed_without_touching_agent(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            agent_dir = root / ".noahsark" / "jinyiwei"
            write_manifest(root, "L2 first", "L3 first")
            index = write_index(root)
            bootstrap.run(args(index, agent_dir))
            before = (agent_dir / "agent.md").read_bytes()

            index_json = json.loads(index.read_text(encoding="utf-8"))
            index_json["agent_instruction_sync"]["status"] = "broken"
            index.write_text(json.dumps(index_json, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(bootstrap.BootstrapError):
                bootstrap.run(args(index, agent_dir))
            self.assertEqual(before, (agent_dir / "agent.md").read_bytes())


if __name__ == "__main__":
    unittest.main()
