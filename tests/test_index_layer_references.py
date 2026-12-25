#!/usr/bin/env python3
"""智能体层引用闭包门禁（verify-index.py）的回归测试（纯本地，不联网）。

覆盖：
1. fail-closed 门禁：schema/status/enforce/标记/L1 本地、L2/L3 OSS、版本化 manifest_uri；
   旧索引无 agent 字段时整段跳过（2.8.16 兼容）。
2. 本地层包：合法包通过；字节/sha 篡改、缺失层文件（悬空引用）、sha 形态非法、
   包版本与 index manifest_uri 版本不一致必须失败。
3. CLI：生成的 2.9.0 索引离线通过；剔除 agent 字段后仍通过；非版本化 manifest_uri 失败；
   --layer-package 通过/篡改失败；--help 暴露新开关。
"""

import copy
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HERE = REPO_ROOT / "templates" / "noahsark-index"
VERIFY = HERE / "verify-index.py"
CATALOG_PATH = HERE / "catalog.json"

FAKE_COMMIT = "0123456789abcdef" "0123456789abcdef" "01234567"
FAKE_TIME = "2026-11-11 16:58:44"

L2_TEXT = (
    "<!-- L2_BASE:BEGIN -->\n"
    "# L2 锦衣卫公共手册\n"
    "同步时只替换 L2_BASE 与 L3_SYSTEM，保留 L1_ROLE 原文。\n"
    "<!-- L2_BASE:END -->\n"
)
L3_TEXT = (
    "<!-- L3_SYSTEM:BEGIN -->\n"
    "# L3 NoahsArk 体系\n"
    "L1 不被同步覆盖；体系内容随 index 版本更新。\n"
    "<!-- L3_SYSTEM:END -->\n"
)


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build = load_module("noahsark_build_index", HERE / "build-index.py")
agent = load_module("noahsark_build_agent_layers", HERE / "build-agent-layers.py")
verify = load_module("noahsark_verify_index", VERIFY)


def valid_index():
    return {
        "agent_bootstrap": {
            "schema": "ark.agent-bootstrap.v1",
            "layers": {
                "l1": {"source": "local", "sync": False, "marker": "L1_ROLE"},
                "l2": {"source": "oss", "sync": True, "marker": "L2_BASE"},
                "l3": {"source": "oss", "sync": True, "marker": "L3_SYSTEM"},
            },
        },
        "agent_instruction_sync": {
            "schema": "ark.agent-instruction-sync.v1",
            "status": "planned",
            "enforce": False,
            "preserve_markers": ["L1_ROLE"],
            "replace_markers": ["L2_BASE", "L3_SYSTEM"],
            "manifest_uri": (
                "https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/"
                "noahsark/agent-layers/generic/v1.0.0/manifest.json"
            ),
        },
    }


def render_index(root):
    """渲染一个完整 2.9.0 索引到 root/out；返回 (out_dir, catalog)。

    目录内 l2/l3 层的固定校验值与本地文件在当前工作树可能漂移（与本门禁无关），
    故按本地文件重算条目摘要，并临时停用 agent manifest 交叉核对，仅用于产出合法夹具。
    """
    out = Path(root) / "out"
    out.mkdir(parents=True, exist_ok=True)
    catalog = copy.deepcopy(json.loads(CATALOG_PATH.read_text(encoding="utf-8")))
    sync = catalog.get("agent_instruction_sync") or {}
    manifest_uri = str(sync.get("manifest_uri") or "")
    sync["manifest_uri"] = re.sub(
        r"/v\d+\.\d+\.\d+/manifest\.json$", "/v1.0.0/manifest.json", manifest_uri
    )
    for group in catalog["groups"]:
        for entry in group["entries"]:
            if entry.get("local") and entry.get("kind") != "service":
                local = build.REPO_ROOT / entry["local"]
                if local.exists():
                    entry["sha256"] = hashlib.sha256(local.read_bytes()).hexdigest()
    saved = build.cross_check_agent_manifest
    build.cross_check_agent_manifest = lambda *args, **kwargs: None
    try:
        build.render(catalog, FAKE_COMMIT, FAKE_TIME, out)
    finally:
        build.cross_check_agent_manifest = saved
    return out, catalog


def refresh_manifest_digest(out):
    path = out / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    data = (out / "index.json").read_bytes()
    for item in manifest.get("files") or []:
        if item.get("path") == "index.json":
            item["bytes"] = len(data)
            item["sha256"] = hashlib.sha256(data).hexdigest()
    path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def rewrite_index(out, mutate):
    path = out / "index.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    mutate(data)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    refresh_manifest_digest(out)


def run_verify(out, extra=()):
    proc = subprocess.run(
        [sys.executable, str(VERIFY), "--dir", str(out), "--skip-tools"] + list(extra),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", "replace"),
        proc.stderr.decode("utf-8", "replace"),
    )


def build_layer_package(root):
    source = Path(root) / "pkgroot" / "src"
    source.mkdir(parents=True, exist_ok=True)
    (source / "l2.md").write_text(L2_TEXT, encoding="utf-8")
    (source / "l3.md").write_text(L3_TEXT, encoding="utf-8")
    out = Path(root) / "pkgroot" / "pkg"
    agent.build(source, out)
    return out


class AgentLayerGateTest(unittest.TestCase):
    def errors_for(self, index):
        errors = []
        verify.check_agent_layers(index, errors)
        return errors

    def test_legacy_index_without_fields_is_skipped(self):
        self.assertEqual([], self.errors_for({}))

    def test_only_one_protocol_field_fails(self):
        index = valid_index()
        index.pop("agent_instruction_sync")
        errors = self.errors_for(index)
        self.assertTrue(any("同时存在" in err for err in errors), errors)

    def test_valid_protocol_passes(self):
        self.assertEqual([], self.errors_for(valid_index()))

    def test_bootstrap_schema_mismatch_fails(self):
        index = valid_index()
        index["agent_bootstrap"]["schema"] = "ark.agent-bootstrap.v0"
        errors = self.errors_for(index)
        self.assertTrue(any("agent_bootstrap.schema" in err for err in errors), errors)

    def test_absent_status_fails(self):
        index = valid_index()
        index["agent_instruction_sync"].pop("status")
        errors = self.errors_for(index)
        self.assertTrue(any("status" in err for err in errors), errors)

    def test_unknown_status_fails(self):
        index = valid_index()
        index["agent_instruction_sync"]["status"] = "enforced"
        errors = self.errors_for(index)
        self.assertTrue(any("status" in err for err in errors), errors)

    def test_enforce_true_fails(self):
        index = valid_index()
        index["agent_instruction_sync"]["enforce"] = True
        errors = self.errors_for(index)
        self.assertTrue(any("enforce" in err for err in errors), errors)

    def test_enforce_missing_fails(self):
        index = valid_index()
        index["agent_instruction_sync"].pop("enforce")
        errors = self.errors_for(index)
        self.assertTrue(any("enforce" in err for err in errors), errors)

    def test_non_versioned_manifest_uri_fails(self):
        index = valid_index()
        index["agent_instruction_sync"]["manifest_uri"] = (
            "https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/"
            "noahsark/agent-layers/manifest.json"
        )
        errors = self.errors_for(index)
        self.assertTrue(any("manifest_uri" in err for err in errors), errors)

    def test_relative_manifest_uri_fails(self):
        index = valid_index()
        index["agent_instruction_sync"]["manifest_uri"] = "noahsark/agent-layers/manifest.json"
        errors = self.errors_for(index)
        self.assertTrue(any("manifest_uri" in err for err in errors), errors)

    def test_l1_must_be_local(self):
        index = valid_index()
        index["agent_bootstrap"]["layers"]["l1"]["source"] = "oss"
        errors = self.errors_for(index)
        self.assertTrue(any("l1.source" in err for err in errors), errors)

    def test_l2_sync_false_fails(self):
        index = valid_index()
        index["agent_bootstrap"]["layers"]["l2"]["sync"] = False
        errors = self.errors_for(index)
        self.assertTrue(any("l2.sync" in err for err in errors), errors)

    def test_l2_local_source_fails(self):
        index = valid_index()
        index["agent_bootstrap"]["layers"]["l2"]["source"] = "local"
        errors = self.errors_for(index)
        self.assertTrue(any("l2.source" in err for err in errors), errors)

    def test_l3_unknown_marker_fails(self):
        index = valid_index()
        index["agent_bootstrap"]["layers"]["l3"]["marker"] = "L3_OTHER"
        errors = self.errors_for(index)
        self.assertTrue(any("l3.marker" in err for err in errors), errors)

    def test_unknown_layer_fails(self):
        index = valid_index()
        index["agent_bootstrap"]["layers"]["l4"] = {
            "source": "oss",
            "sync": True,
            "marker": "L4_X",
        }
        errors = self.errors_for(index)
        self.assertTrue(any("未知层" in err for err in errors), errors)


class LayerPackageTest(unittest.TestCase):
    def test_local_package_passes(self):
        with tempfile.TemporaryDirectory() as raw:
            package = build_layer_package(raw)
            errors = []
            verify.check_layer_package(str(package), valid_index(), errors)
            self.assertEqual([], errors)

    def test_byte_tamper_fails(self):
        with tempfile.TemporaryDirectory() as raw:
            package = build_layer_package(raw)
            l2 = package / "l2.md"
            l2.write_bytes(l2.read_bytes() + b"\nmutate\n")
            errors = []
            verify.check_layer_package(str(package), valid_index(), errors)
            self.assertTrue(any("l2.md" in err for err in errors), errors)

    def test_malformed_sha_fails(self):
        with tempfile.TemporaryDirectory() as raw:
            package = build_layer_package(raw)
            manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
            manifest["layers"]["l2"]["sha256"] = manifest["layers"]["l2"]["sha256"].upper()
            (package / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            errors = []
            verify.check_layer_package(str(package), valid_index(), errors)
            self.assertTrue(any("sha256" in err for err in errors), errors)

    def test_missing_layer_file_fails(self):
        with tempfile.TemporaryDirectory() as raw:
            package = build_layer_package(raw)
            (package / "l3.md").unlink()
            errors = []
            verify.check_layer_package(str(package), valid_index(), errors)
            self.assertTrue(any("l3.md" in err for err in errors), errors)

    def test_index_version_mismatch_fails(self):
        with tempfile.TemporaryDirectory() as raw:
            package = build_layer_package(raw)
            index = valid_index()
            index["agent_instruction_sync"]["manifest_uri"] = index[
                "agent_instruction_sync"
            ]["manifest_uri"].replace("v1.0.0", "v9.9.9")
            errors = []
            verify.check_layer_package(str(package), index, errors)
            self.assertTrue(any("不一致" in err and "v9.9.9" in err for err in errors), errors)

    def test_package_without_index_sync_fails(self):
        with tempfile.TemporaryDirectory() as raw:
            package = build_layer_package(raw)
            errors = []
            verify.check_layer_package(str(package), {}, errors)
            self.assertTrue(any("agent_instruction_sync" in err for err in errors), errors)

    def test_online_layers_without_sync_does_not_fetch(self):
        errors = []
        verify.check_online_layers({}, errors)
        self.assertTrue(any("agent_instruction_sync" in err for err in errors), errors)


class CliIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out, _ = render_index(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_generated_index_passes(self):
        code, out, err = run_verify(self.out)
        self.assertEqual(0, code, out + err)

    def test_generated_index_exposes_runner_uri_and_sha(self):
        index = json.loads((self.out / "index.json").read_text(encoding="utf-8"))
        runner = index["agent_instruction_sync"]["runner"]
        local = REPO_ROOT / "bin" / "agent-sync-bootstrap.py"
        self.assertTrue(runner["uri"].endswith("/noahsark/agent-sync-bootstrap.py"))
        self.assertEqual(hashlib.sha256(local.read_bytes()).hexdigest(), runner["sha256"])
        self.assertEqual(local.stat().st_size, runner["bytes"])
        index_md = (self.out / "index.md").read_text(encoding="utf-8")
        self.assertIn(runner["uri"], index_md)
        self.assertIn(runner["sha256"][:12], index_md)
        self.assertIn("agent-sync-bootstrap.py --mode platform", index_md)

    def test_catalog_layer_version_has_a_real_source_package(self):
        catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        manifest_uri = catalog["agent_instruction_sync"]["manifest_uri"]
        match = re.search(r"/agent-layers/generic/(v\d+\.\d+\.\d+)/manifest\.json$", manifest_uri)
        self.assertIsNotNone(match, manifest_uri)
        source = HERE / "agent-src" / match.group(1)
        self.assertTrue((source / "l2.md").is_file(), source)
        self.assertTrue((source / "l3.md").is_file(), source)
        self.assertIn("agent-sync-bootstrap.py", (source / "l2.md").read_text(encoding="utf-8"))
        self.assertIn("agent-sync-bootstrap.py", (source / "l3.md").read_text(encoding="utf-8"))
        l2 = (source / "l2.md").read_text(encoding="utf-8")
        l3 = (source / "l3.md").read_text(encoding="utf-8")
        self.assertIn("## 输出语言（强制）", l2)
        self.assertIn("## 输出语言（强制）", l3)
        self.assertIn("一律使用简体中文", l3)
        self.assertIn("不得用英文句子或英文段落代替中文结论", l3)
        self.assertIn("Mika 等旧平台智能体", l2)
        self.assertIn("ROLLBACK_FAILED", l3)
        self.assertIn("FAILED", l3)

    def test_legacy_index_without_agent_fields_passes(self):
        rewrite_index(
            self.out,
            lambda data: (
                data.pop("agent_bootstrap", None),
                data.pop("agent_instruction_sync", None),
            ),
        )
        code, out, err = run_verify(self.out)
        self.assertEqual(0, code, out + err)

    def test_non_versioned_uri_fails_cli(self):
        def mutate(data):
            data["agent_instruction_sync"]["manifest_uri"] = (
                "https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/"
                "noahsark/agent-layers/manifest.json"
            )

        rewrite_index(self.out, mutate)
        code, out, _err = run_verify(self.out)
        self.assertNotEqual(0, code)
        self.assertIn("manifest_uri", out)

    def test_layer_package_passes_cli(self):
        package = build_layer_package(self.tmp.name)
        code, out, err = run_verify(self.out, ["--layer-package", str(package)])
        self.assertEqual(0, code, out + err)

    def test_layer_package_tamper_fails_cli(self):
        package = build_layer_package(self.tmp.name)
        l3 = package / "l3.md"
        l3.write_bytes(l3.read_bytes() + b"x")
        code, out, _err = run_verify(self.out, ["--layer-package", str(package)])
        self.assertNotEqual(0, code)
        self.assertIn("l3.md", out)

    def test_help_lists_new_flags(self):
        proc = subprocess.run(
            [sys.executable, str(VERIFY), "--help"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        text = proc.stdout.decode("utf-8", "replace")
        self.assertIn("--layer-package", text)
        self.assertIn("--online-layers", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
