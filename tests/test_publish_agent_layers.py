#!/usr/bin/env python3
"""通用 L2/L3 智能体层包发布器（publish-agent-layers.py）的回归测试。

全部离线：把 OSS 访问收敛到发布器唯一的 ``OSS`` 窄接口上，用一个内存假实现替换，
不联网、不读取任何真实凭据。覆盖：

1. 默认 dry-run：只打印计划，不发起任何 OSS 调用（不写、不读），且不读取凭据。
2. --apply：按 l2 -> l3 -> manifest 顺序上传到固定 v1.0.0 目录，落盘内容逐字节一致。
3. 403/404 缺失：sentinel 可读 -> 视为尚未发布并上传；sentinel 不可读 -> FORBIDDEN 且不发 PUT。
4. 不可变：远端已有同名但内容不同 -> CONFLICT，且在任何 PUT 之前失败。
5. 部分失败：任一层上传失败，manifest 永不写入。
6. 幂等：重复 --apply 不再发 PUT，状态为 unchanged。
7. 安全：凭据值不出现在输出/报告中；目标目录被钉死且不触碰 noahsark/index.*。
8. 包校验：被篡改的包在 dry-run 阶段即失败，且不发起任何 OSS 调用。
"""

import contextlib
import hashlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HERE = REPO_ROOT / "templates" / "noahsark-index"
PUBLISH = HERE / "publish-agent-layers.py"
BUILD = HERE / "build-agent-layers.py"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


publisher = load_module("noahsark_publish_agent_layers", PUBLISH)
agent = load_module("noahsark_build_agent_layers_for_publish", BUILD)

DEST = publisher.DESTINATION_PREFIX
SENTINEL_KEY = publisher.SENTINEL_KEY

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


def build_package(root):
    """用真实构建器产出一个合法 v1.0.0 包，返回包目录。"""
    source = Path(root) / "src"
    source.mkdir(parents=True, exist_ok=True)
    (source / "l2.md").write_text(L2_TEXT, encoding="utf-8")
    (source / "l3.md").write_text(L3_TEXT, encoding="utf-8")
    out = Path(root) / "pkg"
    agent.build(source, out)
    return out


def target_keys():
    return [DEST + "/l2.md", DEST + "/l3.md", DEST + "/manifest.json"]


class FakeOss(object):
    """发布器窄接口的内存假实现：只实现 OSS 动作，不联网。"""

    def __init__(self, store=None, sentinel_status=200, fail_put_keys=()):
        self.store = dict(store or {})  # key -> bytes（已存在的远端对象）
        self.sentinel_status = sentinel_status
        self.fail_put_keys = set(fail_put_keys)
        self.puts = []  # 成功落盘的 key，按顺序
        self.put_calls = []  # 每次 PUT 尝试（含失败），记录 key 与收到的凭据
        self.gets = []  # 每次匿名 GET 的 url

    @staticmethod
    def _key(url):
        prefix = "https://fake/"
        return url[len(prefix):] if url.startswith(prefix) else url

    def normalize_endpoint(self, endpoint):
        return endpoint

    def object_url(self, bucket, endpoint, key):
        return "https://fake/" + key

    def sha256_bytes(self, data):
        return hashlib.sha256(data).hexdigest()

    def anon_get(self, url, timeout=60):
        self.gets.append(url)
        key = self._key(url)
        if key in self.store:
            return 200, self.store[key]
        return 403, b"<no such object>"

    def anon_status(self, url, timeout=30):
        key = self._key(url)
        if key == SENTINEL_KEY:
            return self.sentinel_status
        return 200 if key in self.store else 404

    def oss_put(self, bucket, endpoint, key, data, ak, sk, visibility="public-read",
                content_type="application/octet-stream", timeout=60):
        self.put_calls.append({"key": key, "ak": ak, "sk": sk})
        if key in self.fail_put_keys:
            return 500, "boom"
        self.store[key] = data
        self.puts.append(key)
        return 200, ""


def run_main(args):
    """在同一进程内运行发布器 main，捕获 stdout/stderr。"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = publisher.main(args)
    return code, out.getvalue(), err.getvalue()


class PublisherTestCase(unittest.TestCase):
    def setUp(self):
        self._orig_oss = publisher.OSS
        self._orig_credentials = publisher.credentials
        self.addCleanup(self._restore)

    def _restore(self):
        publisher.OSS = self._orig_oss
        publisher.credentials = self._orig_credentials

    def install(self, fake, creds=("AKID_FAKE", "SECRET_FAKE")):
        publisher.OSS = fake
        publisher.credentials = lambda: creds


class DryRunTests(PublisherTestCase):
    def test_dry_run_plans_two_layers_and_manifest_without_any_oss_call(self):
        with tempfile.TemporaryDirectory() as raw:
            pkg = build_package(raw)
            fake = FakeOss()
            self.install(fake)
            code, out, _err = run_main(["--package-dir", str(pkg), "--json"])

            self.assertEqual(0, code)
            report = json.loads(out)
            self.assertTrue(report["dry_run"])
            self.assertEqual("dry-run", report["status"])
            self.assertEqual(target_keys(), [s["object"] for s in report["upload_plan"]])
            # 计划里的层顺序固定，manifest 最后。
            self.assertEqual("manifest.json", report["upload_plan"][-1]["object"].rsplit("/", 1)[-1])
            self.assertEqual(DEST, report["destination_prefix"])
            # dry-run 完全不碰 OSS：不写也不读。
            self.assertEqual([], fake.put_calls)
            self.assertEqual([], fake.gets)

    def test_dry_run_does_not_read_credentials(self):
        with tempfile.TemporaryDirectory() as raw:
            pkg = build_package(raw)
            fake = FakeOss()
            publisher.OSS = fake

            def boom():
                raise AssertionError("dry-run 不得读取凭据")

            publisher.credentials = boom
            code, _out, _err = run_main(["--package-dir", str(pkg), "--json"])
            self.assertEqual(0, code)

    def test_tampered_package_fails_before_any_oss_call(self):
        with tempfile.TemporaryDirectory() as raw:
            pkg = build_package(raw)
            l2 = pkg / "l2.md"
            l2.write_bytes(l2.read_bytes() + b"\nmutate\n")
            fake = FakeOss()
            self.install(fake)
            code, _out, _err = run_main(["--package-dir", str(pkg), "--json"])
            self.assertNotEqual(0, code)
            self.assertEqual([], fake.put_calls)
            self.assertEqual([], fake.gets)


class ApplyTests(PublisherTestCase):
    def test_apply_uploads_layers_then_manifest_and_reads_back(self):
        with tempfile.TemporaryDirectory() as raw:
            pkg = build_package(raw)
            fake = FakeOss()
            self.install(fake)
            code, out, _err = run_main(["--apply", "--package-dir", str(pkg), "--json"])

            self.assertEqual(0, code, out)
            self.assertEqual(target_keys(), fake.puts)
            self.assertEqual(target_keys()[-1], fake.puts[-1])
            report = json.loads(out)
            self.assertEqual("published", report["status"])
            for name, key in zip(("l2.md", "l3.md", "manifest.json"), target_keys()):
                self.assertEqual((pkg / name).read_bytes(), fake.store[key])
            # 3 次上传前预探测 + 3 次上传后匿名回读。
            self.assertEqual(6, len(fake.gets))

    def test_403_with_readable_sentinel_means_not_published(self):
        with tempfile.TemporaryDirectory() as raw:
            pkg = build_package(raw)
            fake = FakeOss(store={}, sentinel_status=200)
            self.install(fake)
            code, _out, _err = run_main(["--apply", "--package-dir", str(pkg), "--json"])
            self.assertEqual(0, code)
            self.assertEqual(target_keys(), fake.puts)

    def test_403_with_unreadable_sentinel_is_forbidden_and_no_put(self):
        with tempfile.TemporaryDirectory() as raw:
            pkg = build_package(raw)
            fake = FakeOss(store={}, sentinel_status=403)
            self.install(fake)
            code, out, _err = run_main(["--apply", "--package-dir", str(pkg), "--json"])
            self.assertEqual(publisher.EXIT_FORBIDDEN, code)
            self.assertEqual([], fake.put_calls)
            self.assertEqual("failed", json.loads(out)["status"])

    def test_immutable_conflict_fails_before_any_put(self):
        with tempfile.TemporaryDirectory() as raw:
            pkg = build_package(raw)
            keys = target_keys()
            fake = FakeOss(store={keys[0]: b"different-bytes"})
            self.install(fake)
            code, out, _err = run_main(["--apply", "--package-dir", str(pkg), "--json"])
            self.assertEqual(publisher.EXIT_CONFLICT, code)
            self.assertEqual([], fake.put_calls)
            self.assertIn("不可变", json.loads(out)["error"])

    def test_partial_layer_failure_prevents_manifest_write(self):
        with tempfile.TemporaryDirectory() as raw:
            pkg = build_package(raw)
            keys = target_keys()
            fake = FakeOss(fail_put_keys={keys[1]})  # 让 l3 上传失败
            self.install(fake)
            code, _out, _err = run_main(["--apply", "--package-dir", str(pkg), "--json"])

            self.assertNotEqual(0, code)
            self.assertEqual([keys[0]], fake.puts)  # 只成功上传 l2
            attempted = [c["key"] for c in fake.put_calls]
            self.assertIn(keys[1], attempted)  # l3 尝试过
            self.assertNotIn(keys[2], attempted)  # manifest 从未尝试
            self.assertNotIn(keys[2], fake.store)

    def test_idempotent_repeat_skips_puts(self):
        with tempfile.TemporaryDirectory() as raw:
            pkg = build_package(raw)
            fake = FakeOss()
            self.install(fake)

            first_code, _out, _err = run_main(["--apply", "--package-dir", str(pkg), "--json"])
            self.assertEqual(0, first_code)
            first_puts = list(fake.puts)

            second_code, out, _err = run_main(["--apply", "--package-dir", str(pkg), "--json"])
            self.assertEqual(0, second_code)
            self.assertEqual(first_puts, fake.puts)  # 没有新的 PUT
            report = json.loads(out)
            self.assertEqual("unchanged", report["status"])
            self.assertTrue(all(item["state"] == "identical" for item in report["uploaded"]))


class SafetyTests(PublisherTestCase):
    def test_credentials_never_appear_in_output(self):
        with tempfile.TemporaryDirectory() as raw:
            pkg = build_package(raw)
            fake = FakeOss()
            self.install(fake, creds=("AKID_TOPSECRET", "SK_TOPSECRET"))
            code, out, err = run_main(["--apply", "--package-dir", str(pkg), "--json"])
            self.assertEqual(0, code)
            for text in (out, err):
                self.assertNotIn("AKID_TOPSECRET", text)
                self.assertNotIn("SK_TOPSECRET", text)
            # 凭据确实被传给了 OSS 动作（证明走了真实上传路径），但未泄露到输出。
            self.assertEqual("AKID_TOPSECRET", fake.put_calls[0]["ak"])

    def test_destination_guard_rejects_fixed_pointer(self):
        with self.assertRaises(publisher.PublishError):
            publisher.assert_destination("noahsark/index.json")
        with self.assertRaises(publisher.PublishError):
            publisher.assert_destination("noahsark/agent-layers/generic/v9.9.9/l2.md")
        # 白名单内的对象放行。
        publisher.assert_destination(DEST + "/l2.md")

    def test_plan_targets_only_agent_layers_prefix(self):
        with tempfile.TemporaryDirectory() as raw:
            pkg = build_package(raw)
            manifest = publisher.load_manifest(pkg)
            steps = publisher.build_plan(manifest, pkg)
            for step in steps:
                self.assertTrue(step["key"].startswith("noahsark/agent-layers/generic/v1.0.0/"))
                self.assertFalse(step["key"].startswith("noahsark/index"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
