#!/usr/bin/env python3
"""通用 L2/L3 智能体层包构建器与完整性校验器的回归测试（纯本地，不联网）。

覆盖：
1. 合法包：manifest 形状（含 per-layer version）、去包络正文、--check 通过、
   构建确定性（无时间戳）。
2. 集成：ark_node.bootstrap.run 消费生成的 manifest，session.json 的两层版本非空，
   agent.md 恰好得到 L1/L2/L3 三个标记块（不嵌套重复）。
3. 篡改：任一层的字节/sha 被改后 --check 必须失败。
4. 标记：缺标记、重复标记、L1 标记必须失败；散文里提到 L1/L2/L3 名称不得误杀。
5. 输入校验：缺层文件、空层、非法 UTF-8、pvm1005 停用说明、覆盖 L1 指令必须失败。
6. manifest 规范：缺 manifest、多字段、多/少层、pvm1005 作用域、错版本、错 uri、
   bytes/sha 不符、引用文件缺失必须失败。
7. CLI：子进程构建/校验退出码。
"""

import argparse
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ark_node import bootstrap

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "templates" / "noahsark-index" / "build-agent-layers.py"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = load_module("noahsark_build_agent_layers", SCRIPT)

# 源层文档带标记包络；合法正文刻意在散文里提到 L1_ROLE / L2_BASE / L3_SYSTEM。
L2_TEXT = (
    "<!-- L2_BASE:BEGIN -->\n"
    "# L2 锦衣卫公共手册\n"
    "同步时只替换 L2_BASE 与 L3_SYSTEM，保留 L1_ROLE 原文与本地沉淀。\n"
    "<!-- L2_BASE:END -->\n"
)
L3_TEXT = (
    "<!-- L3_SYSTEM:BEGIN -->\n"
    "# L3 NoahsArk 体系\n"
    "L1 不被同步覆盖；体系内容随 index 版本更新。\n"
    "<!-- L3_SYSTEM:END -->\n"
)
# 包内应为去包络后的正文（与 bootstrap 重新包裹的输入一致）。
L2_BODY = "# L2 锦衣卫公共手册\n同步时只替换 L2_BASE 与 L3_SYSTEM，保留 L1_ROLE 原文与本地沉淀。"
L3_BODY = "# L3 NoahsArk 体系\nL1 不被同步覆盖；体系内容随 index 版本更新。"


def make_source(root, l2=L2_TEXT, l3=L3_TEXT):
    """在 root/src 下写入两层源文件，返回源目录。"""
    source = Path(root) / "src"
    source.mkdir(parents=True, exist_ok=True)
    (source / "l2.md").write_bytes(l2.encode("utf-8") if isinstance(l2, str) else l2)
    (source / "l3.md").write_bytes(l3.encode("utf-8") if isinstance(l3, str) else l3)
    return source


def read_manifest(out_dir):
    return json.loads((Path(out_dir) / "manifest.json").read_text(encoding="utf-8"))


def write_manifest(out_dir, manifest):
    (Path(out_dir) / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def built_package(root):
    """构建一个合法包并返回 (source_dir, out_dir)。"""
    source = make_source(root)
    out_dir = Path(root) / "out"
    agent.build(source, out_dir)
    return source, out_dir


class ValidPackageTests(unittest.TestCase):
    def test_manifest_shape_and_stripped_body(self):
        with tempfile.TemporaryDirectory() as raw:
            source, out_dir = built_package(raw)
            manifest = read_manifest(out_dir)

            self.assertEqual(manifest["schema"], "ark.noahsark-agent-layers.v1")
            self.assertEqual(manifest["node"], "generic")
            self.assertEqual(manifest["role"], "generic")
            self.assertEqual(manifest["version"], "v1.0.0")
            self.assertEqual(set(manifest.keys()), {"schema", "node", "role", "version", "layers"})
            self.assertEqual(set(manifest["layers"].keys()), {"l2", "l3"})

            expected = {"l2": ("l2.md", L2_BODY), "l3": ("l3.md", L3_BODY)}
            for layer, (name, body) in expected.items():
                spec = manifest["layers"][layer]
                self.assertEqual(spec["uri"], name)
                self.assertEqual(spec["version"], "v1.0.0")
                self.assertEqual(set(spec.keys()), {"uri", "version", "bytes", "sha256"})
                self.assertIsInstance(spec["bytes"], int)
                self.assertRegex(spec["sha256"], r"^[0-9a-f]{64}$")
                # 包内是去包络正文，不再带标记标签；源文件仍带标记。
                out_bytes = (out_dir / name).read_bytes()
                self.assertEqual(out_bytes, body.encode("utf-8"))
                self.assertEqual(len(out_bytes), spec["bytes"])
                self.assertNotIn("BASE:BEGIN", out_bytes.decode("utf-8"))
                self.assertNotIn("SYSTEM:BEGIN", out_bytes.decode("utf-8"))
                self.assertIn("BEGIN", (source / name).read_text(encoding="utf-8"))

    def test_check_passes_for_valid_package(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            manifest = agent.check_package(out_dir)
            self.assertEqual(manifest["version"], "v1.0.0")
            self.assertEqual(manifest["layers"]["l2"]["version"], "v1.0.0")
            self.assertEqual(manifest["layers"]["l3"]["version"], "v1.0.0")

    def test_build_is_deterministic_and_has_no_timestamp(self):
        with tempfile.TemporaryDirectory() as raw:
            source, out_dir = built_package(raw)
            first = (out_dir / "manifest.json").read_bytes()
            second_dir = Path(raw) / "out2"
            agent.build(source, second_dir)
            second = (second_dir / "manifest.json").read_bytes()
            self.assertEqual(first, second)
            self.assertNotIn("generated_at", json.loads(first.decode("utf-8")))
            self.assertNotIn("timestamp", first.decode("utf-8"))

    def test_prose_marker_names_do_not_trip_marker_rules(self):
        # 正文含 L1_ROLE、L2_BASE、L3_SYSTEM 散文名称，能构建即证明未误判为标记标签。
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            self.assertTrue((out_dir / "manifest.json").is_file())

    def test_crlf_and_lf_sources_build_identical_package(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            lf_source = make_source(root / "lf", L2_TEXT, L3_TEXT)
            crlf_root = root / "crlf"
            crlf_source = make_source(
                crlf_root,
                L2_TEXT.replace("\n", "\r\n"),
                L3_TEXT.replace("\n", "\r\n"),
            )
            agent.build(lf_source, root / "lf-out")
            agent.build(crlf_source, root / "crlf-out")
            for name in ("l2.md", "l3.md", "manifest.json"):
                self.assertEqual(
                    (root / "lf-out" / name).read_bytes(),
                    (root / "crlf-out" / name).read_bytes(),
                    name,
                )


class BootstrapIntegrationTests(unittest.TestCase):
    def test_bootstrap_consumes_package_versions_and_three_marker_blocks(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            index = {
                "version": "test-index-1",
                "agent_bootstrap": {"schema": "ark.agent-bootstrap.v1"},
                "agent_instruction_sync": {
                    "schema": "ark.agent-instruction-sync.v1",
                    "status": "planned",
                    "manifest_uri": str((out_dir / "manifest.json").resolve()),
                },
            }
            index_path = Path(raw) / "index.json"
            index_path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")

            agent_dir = Path(raw) / "agent"
            args = argparse.Namespace(
                index_uri=str(index_path),
                agent_dir=str(agent_dir),
                node="test-node",
                platform="opencode",
                session_name="opencode-test-node",
                session_id="session-test-1",
                session_created_at="2026-12-08 10:00:00",
                runtime="Opencode (test-node)",
                timeout=5.0,
                dry_run=False,
            )
            self.assertEqual(bootstrap.run(args), 0)

            session = json.loads((agent_dir / "session.json").read_text(encoding="utf-8"))
            self.assertEqual(session["l2_version"], "v1.0.0")
            self.assertEqual(session["l3_version"], "v1.0.0")

            doc = (agent_dir / "agent.md").read_text(encoding="utf-8")
            # 恰好三个标记块，且不因重复包裹而嵌套。
            self.assertEqual(doc.count("L1_ROLE:BEGIN"), 1)
            self.assertEqual(doc.count("L1_ROLE:END"), 1)
            self.assertEqual(doc.count("L2_BASE:BEGIN"), 1)
            self.assertEqual(doc.count("L2_BASE:END"), 1)
            self.assertEqual(doc.count("L3_SYSTEM:BEGIN"), 1)
            self.assertEqual(doc.count("L3_SYSTEM:END"), 1)
            self.assertIn(L2_BODY, doc)
            self.assertIn(L3_BODY, doc)


class MutationTests(unittest.TestCase):
    def test_check_fails_when_l2_mutated(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            path = out_dir / "l2.md"
            path.write_bytes(path.read_bytes() + b"\nmutate\n")
            with self.assertRaises(agent.LayerError):
                agent.check_package(out_dir)

    def test_check_fails_when_l3_mutated(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            path = out_dir / "l3.md"
            path.write_bytes(path.read_bytes() + b"\nmutate\n")
            with self.assertRaises(agent.LayerError):
                agent.check_package(out_dir)


class MarkerTests(unittest.TestCase):
    def test_missing_l2_markers_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            source = make_source(raw, l2="# L2 无标记\n")
            with self.assertRaises(agent.LayerError):
                agent.build(source, Path(raw) / "out")

    def test_missing_l3_markers_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            source = make_source(raw, l3="# L3 无标记\n")
            with self.assertRaises(agent.LayerError):
                agent.build(source, Path(raw) / "out")

    def test_duplicate_markers_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            source = make_source(raw, l2=L2_TEXT + L2_TEXT)
            with self.assertRaises(agent.LayerError):
                agent.build(source, Path(raw) / "out")

    def test_end_before_begin_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            swapped = "<!-- L2_BASE:END -->\n正文\n<!-- L2_BASE:BEGIN -->\n"
            source = make_source(raw, l2=swapped)
            with self.assertRaises(agent.LayerError):
                agent.build(source, Path(raw) / "out")

    def test_l1_marker_rejected_in_either_layer(self):
        with tempfile.TemporaryDirectory() as raw:
            bad_l2 = L2_TEXT.replace(
                "<!-- L2_BASE:BEGIN -->", "<!-- L1_ROLE:BEGIN -->\n<!-- L2_BASE:BEGIN -->"
            )
            source = make_source(raw, l2=bad_l2)
            with self.assertRaises(agent.LayerError):
                agent.build(source, Path(raw) / "out")

            source2 = make_source(Path(raw) / "b", l3=L3_TEXT + "<!-- L1_ROLE:END -->\n")
            with self.assertRaises(agent.LayerError):
                agent.build(source2, Path(raw) / "out2")


class InputValidationTests(unittest.TestCase):
    def test_missing_layer_file_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            source = make_source(raw)
            (source / "l2.md").unlink()
            with self.assertRaises(agent.LayerError):
                agent.build(source, Path(raw) / "out")

    def test_empty_layer_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            source = make_source(raw, l2=b"")
            with self.assertRaises(agent.LayerError):
                agent.build(source, Path(raw) / "out")

    def test_invalid_utf8_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            source = make_source(raw, l2=b"\xff\xfe\x00\x01")
            with self.assertRaises(agent.LayerError):
                agent.build(source, Path(raw) / "out")

    def test_pvm1005_disabled_text_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            bad = L2_TEXT.replace("本地沉淀", "pvm1005 节点已停用，本地沉淀")
            self.assertNotEqual(bad, L2_TEXT)
            source = make_source(raw, l2=bad)
            with self.assertRaises(agent.LayerError):
                agent.build(source, Path(raw) / "out")

    def test_overwrite_l1_instruction_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            bad = L2_TEXT.replace("本地沉淀", "覆盖 L1 本地沉淀")
            self.assertNotEqual(bad, L2_TEXT)
            source = make_source(raw, l2=bad)
            with self.assertRaises(agent.LayerError):
                agent.build(source, Path(raw) / "out")


class ManifestValidationTests(unittest.TestCase):
    def test_missing_manifest_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            (out_dir / "manifest.json").unlink()
            with self.assertRaises(agent.LayerError):
                agent.check_package(out_dir)

    def test_extra_top_level_field_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            manifest = read_manifest(out_dir)
            manifest["generated_at"] = "2026-12-08 00:00:00"
            write_manifest(out_dir, manifest)
            with self.assertRaises(agent.LayerError):
                agent.check_package(out_dir)

    def test_extra_layer_field_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            manifest = read_manifest(out_dir)
            manifest["layers"]["l2"]["note"] = "extra"
            write_manifest(out_dir, manifest)
            with self.assertRaises(agent.LayerError):
                agent.check_package(out_dir)

    def test_l1_layer_in_manifest_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            manifest = read_manifest(out_dir)
            manifest["layers"]["l1"] = {
                "uri": "l1.md",
                "version": "v1.0.0",
                "bytes": 1,
                "sha256": "0" * 64,
            }
            write_manifest(out_dir, manifest)
            with self.assertRaises(agent.LayerError):
                agent.check_package(out_dir)

    def test_wrong_scope_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            manifest = read_manifest(out_dir)
            manifest["node"] = "pvm1005"
            write_manifest(out_dir, manifest)
            with self.assertRaises(agent.LayerError):
                agent.check_package(out_dir)

    def test_wrong_version_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            manifest = read_manifest(out_dir)
            manifest["version"] = "v2.0.0"
            write_manifest(out_dir, manifest)
            with self.assertRaises(agent.LayerError):
                agent.check_package(out_dir)

    def test_layer_version_missing_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            manifest = read_manifest(out_dir)
            del manifest["layers"]["l2"]["version"]
            write_manifest(out_dir, manifest)
            with self.assertRaises(agent.LayerError):
                agent.check_package(out_dir)

    def test_layer_version_wrong_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            manifest = read_manifest(out_dir)
            manifest["layers"]["l3"]["version"] = "v9.9.9"
            write_manifest(out_dir, manifest)
            with self.assertRaises(agent.LayerError):
                agent.check_package(out_dir)

    def test_non_relative_uri_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            manifest = read_manifest(out_dir)
            manifest["layers"]["l2"]["uri"] = "../l2.md"
            write_manifest(out_dir, manifest)
            with self.assertRaises(agent.LayerError):
                agent.check_package(out_dir)

    def test_upper_case_sha_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            manifest = read_manifest(out_dir)
            manifest["layers"]["l2"]["sha256"] = manifest["layers"]["l2"]["sha256"].upper()
            write_manifest(out_dir, manifest)
            with self.assertRaises(agent.LayerError):
                agent.check_package(out_dir)

    def test_bytes_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            manifest = read_manifest(out_dir)
            manifest["layers"]["l2"]["bytes"] += 1
            write_manifest(out_dir, manifest)
            with self.assertRaises(agent.LayerError):
                agent.check_package(out_dir)

    def test_sha_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            manifest = read_manifest(out_dir)
            manifest["layers"]["l3"]["sha256"] = "0" * 64
            write_manifest(out_dir, manifest)
            with self.assertRaises(agent.LayerError):
                agent.check_package(out_dir)

    def test_referenced_file_missing_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            (out_dir / "l3.md").unlink()
            with self.assertRaises(agent.LayerError):
                agent.check_package(out_dir)


class CliTests(unittest.TestCase):
    def _run(self, args):
        return subprocess.run(
            [sys.executable, str(SCRIPT)] + list(args),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

    def test_cli_build_and_check_succeed(self):
        with tempfile.TemporaryDirectory() as raw:
            source = make_source(raw)
            out_dir = Path(raw) / "out"
            build = self._run(["--source-dir", str(source), "--out-dir", str(out_dir)])
            self.assertEqual(build.returncode, 0, build.stderr.decode("utf-8", "replace"))
            self.assertTrue((out_dir / "manifest.json").is_file())

            check = self._run(["--check", "--out-dir", str(out_dir)])
            self.assertEqual(check.returncode, 0, check.stderr.decode("utf-8", "replace"))

    def test_cli_check_fails_on_tampered_package(self):
        with tempfile.TemporaryDirectory() as raw:
            _, out_dir = built_package(raw)
            (out_dir / "l2.md").write_bytes((out_dir / "l2.md").read_bytes() + b"x")
            check = self._run(["--check", "--out-dir", str(out_dir)])
            self.assertNotEqual(check.returncode, 0)


if __name__ == "__main__":
    unittest.main()
