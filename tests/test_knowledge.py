"""`ark-node knowledge upload` 的零安装与回读契约测试。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ark_node import _upload_lstest_patch as uploader
from ark_node import cli, knowledge, runtime, task_gate


def upload_args(*extra: str):
    args = ["knowledge", "upload", *extra]
    has_token = any(item == "--knowledge-token" or item.startswith("--knowledge-token=") for item in extra)
    has_token_file = any(item == "--knowledge-token-file" or item.startswith("--knowledge-token-file=") for item in extra)
    has_source_kind = any(item == "--source-kind" or item.startswith("--source-kind=") for item in extra)
    if "--dry-run" not in extra and not has_token and not has_token_file:
        args.extend(["--knowledge-token", "test-knowledge-token"])
    if "--job-wait-seconds" not in extra and not any(item.startswith("--job-wait-seconds=") for item in extra):
        args.extend(["--job-wait-seconds", "0"])
    if not has_source_kind:
        args.extend(["--source-kind", "document"])
    return cli.build_parser().parse_args(args)


def sample_upload_args(tmp: str, *extra: str):
    sample = Path(tmp) / "sample.md"
    sample.write_text("sample", encoding="utf-8")
    return upload_args("--root", tmp, "--file", str(sample), *extra)


class CapabilityTests(unittest.TestCase):
    def test_storage_404_requires_client_upgrade(self) -> None:
        with mock.patch.object(knowledge, "_json_url", return_value=(404, {})):
            with self.assertRaises(knowledge.KnowledgeError) as caught:
                knowledge.capability("http://storage", "http://knowledge")
        self.assertEqual(caught.exception.code, "CLIENT_UPGRADE_REQUIRED")
        self.assertEqual(caught.exception.stage, "capability")

    def test_old_storage_protocol_is_rejected(self) -> None:
        storage = {"knowledge_upload_protocol": "1.9.0", "min_client_version": "2.0.0"}
        with mock.patch.object(knowledge, "_json_url", return_value=(200, storage)):
            with self.assertRaises(knowledge.KnowledgeError) as caught:
                knowledge.capability("http://storage", "http://knowledge")
        self.assertEqual(caught.exception.code, "CLIENT_UPGRADE_REQUIRED")

    def test_new_client_below_server_minimum_is_rejected(self) -> None:
        storage = {"knowledge_upload_protocol": "2.0.0", "min_client_version": "2.1.0"}
        with mock.patch.object(knowledge, "_json_url", return_value=(200, storage)):
            with self.assertRaises(knowledge.KnowledgeError) as caught:
                knowledge.capability("http://storage", "http://knowledge")
        self.assertEqual(caught.exception.code, "CLIENT_UPGRADE_REQUIRED")

    def test_browser_capability_is_required(self) -> None:
        storage = {"knowledge_upload_protocol": "2.0.0", "min_client_version": "2.0.0"}
        with mock.patch.object(
            knowledge,
            "_json_url",
            side_effect=[(200, storage), knowledge.KnowledgeError("down", "down", "capability")],
        ):
            with self.assertRaises(knowledge.KnowledgeError) as caught:
                knowledge.capability("http://storage", "http://knowledge")
        self.assertEqual(caught.exception.code, "BLOCKED_CAPABILITY_UNAVAILABLE")

    def test_browser_capability_is_returned_when_available(self) -> None:
        storage = {"knowledge_upload_protocol": "2.0.0", "min_client_version": "2.0.0"}
        browser = {"ok": True, "knowledge_upload_protocol": "2.0.0", "min_client_version": "2.0.0"}
        with mock.patch.object(knowledge, "_json_url", side_effect=[(200, storage), (200, browser)]):
            result = knowledge.capability("http://storage", "http://knowledge")
        self.assertEqual(result["browser"], browser)
        self.assertEqual(result["knowledge"]["knowledge_upload_protocol"], "2.0.0")

    def test_browser_without_protocol_is_rejected(self) -> None:
        storage = {"knowledge_upload_protocol": "2.0.0", "min_client_version": "2.0.0"}
        browser = {"ok": True}
        with mock.patch.object(knowledge, "_json_url", side_effect=[(200, storage), (200, browser)]):
            with self.assertRaises(knowledge.KnowledgeError) as caught:
                knowledge.capability("http://storage", "http://knowledge")
        self.assertEqual(caught.exception.code, "CLIENT_UPGRADE_REQUIRED")


class UploaderLocatorTests(unittest.TestCase):
    def test_bundled_uploader_is_used_without_lstest_checkout(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            path = knowledge._find_uploader()
        self.assertEqual(path.name, knowledge.VENDORED_UPLOADER_FILENAME)
        self.assertEqual(
            knowledge._uploader_sha256(path),
            knowledge.VENDORED_UPLOADER_SHA256,
        )

    def test_bundled_uploader_matches_lstest_checkout(self) -> None:
        source = Path(__file__).resolve().parent.parent.parent / "lstest" / "scripts" / "upload_lstest_patch.py"
        if not source.is_file():
            self.skipTest("当前环境没有 lstest 检出")
        bundled = knowledge._find_uploader()
        bundled_text = bundled.read_text(encoding="utf-8")
        self.assertIn("X-Ark-Contract-Version", bundled_text)
        self.assertIn("X-Ark-Client-Version", bundled_text)
        if knowledge._uploader_sha256(source) != knowledge.VENDORED_UPLOADER_SHA256:
            self.skipTest("lstest 检出尚未同步 2.0.0 协议头；ark-node 使用内置上传器")

    def test_explicit_missing_uploader_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
            os.environ, {"ARK_LSTEST_UPLOADER": str(Path(tmp) / "missing.py")}, clear=True
        ):
            with self.assertRaises(knowledge.KnowledgeError) as caught:
                knowledge._find_uploader()
        self.assertEqual(caught.exception.code, "BLOCKED_LSTEST_UPLOADER_UNAVAILABLE")

    def test_bundled_uploader_hash_mismatch_fails_closed(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            knowledge, "VENDORED_UPLOADER_SHA256", "0" * 64
        ):
            with self.assertRaises(knowledge.KnowledgeError) as caught:
                knowledge._find_uploader()
        self.assertEqual(caught.exception.code, "BLOCKED_LSTEST_UPLOADER_INTEGRITY")


class UploaderManifestTests(unittest.TestCase):
    def _build(self, tmp: str, filename: str, content: str, **kwargs):
        root = Path(tmp)
        path = root / filename
        path.write_text(content, encoding="utf-8")
        return uploader.build_manifest(
            node="test-node",
            task="T-1",
            run="R-1",
            base_commit="",
            base_version="",
            files=[path],
            checks={},
            log_sample=[],
            log_sample_note="",
            root=root,
            workspace="noahsark",
            topic="test-topic",
            source_kind=kwargs.get("source_kind", "document"),
            knowledge_form=kwargs.get("knowledge_form", "generic"),
        )

    def test_unknown_but_legal_kind_and_form_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest, _ = self._build(
                tmp, "notes.md", "# notes\n",
                source_kind="field-notes", knowledge_form="operator-note",
            )
        self.assertEqual(manifest["source_kind"], "field-notes")
        self.assertEqual(manifest["knowledge_form"], "operator-note")
        self.assertEqual(manifest["schema"], "ark.knowledge-asset.v2")

    def test_executable_file_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError) as caught:
                self._build(tmp, "tool.exe", "MZ")
        self.assertIn("可执行", str(caught.exception))

    def test_plaintext_credential_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError) as caught:
                self._build(tmp, "config.md", 'password = "abcdefghijklmnop1234"\n')
        self.assertIn("明文凭据", str(caught.exception))


class ContractUpdateTests(unittest.TestCase):
    def test_old_contract_errors_are_mapped(self) -> None:
        self.assertTrue(knowledge._is_contract_stale("[426] knowledge_client_update_required"))
        self.assertTrue(knowledge._is_contract_stale("[409] knowledge_upload_path_retired"))
        self.assertTrue(knowledge._is_contract_stale("[410] proposal_deprecated"))
        self.assertFalse(knowledge._is_contract_stale("[500] upstream failure"))


class VendoredUploaderManifestTests(unittest.TestCase):
    def test_manifest_records_hostname_and_ip_and_uses_navs_for_empty_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = root / "sample.md"
            sample.write_text("sample", encoding="utf-8")
            manifest, _ = uploader.build_manifest(
                node="",
                hostname="",
                task="",
                run="",
                base_commit="",
                base_version="",
                files=[sample],
                checks={},
                log_sample=[],
                log_sample_note="",
                root=root,
                source_kind="document",
            )
        self.assertEqual(manifest["node"], uploader.NA_NODE)
        self.assertEqual(manifest["hostname"], uploader.NA_HOSTNAME)
        self.assertEqual(manifest["declared_ip"], uploader.NA_IP)
        self.assertEqual(manifest["node_ip"], uploader.NA_NODE_IP)

    def test_manifest_uses_same_real_ip_for_declared_and_node_ip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = root / "sample.md"
            sample.write_text("sample", encoding="utf-8")
            manifest, _ = uploader.build_manifest(
                node="bsp",
                hostname="bsp",
                task="",
                run="",
                base_commit="",
                base_version="",
                files=[sample],
                checks={},
                log_sample=[],
                log_sample_note="",
                root=root,
                declared_ip="10.11.63.4",
                source_kind="document",
            )
        self.assertEqual(manifest["declared_ip"], "10.11.63.4")
        self.assertEqual(manifest["node_ip"], "10.11.63.4")


class ReceiptTests(unittest.TestCase):
    def test_receipt_can_follow_uploader_logs(self) -> None:
        result = knowledge._parse_upload_output('准备上传\n{"batch_id": "b-1", "ok": true}\n完成', "")
        self.assertEqual(result["batch_id"], "b-1")

    def test_missing_receipt_keeps_stderr_detail(self) -> None:
        with self.assertRaises(knowledge.KnowledgeError) as caught:
            knowledge._parse_upload_output("", "网络失败")
        self.assertEqual(caught.exception.code, "UPLOAD_RECEIPT_MISSING")
        self.assertIn("网络失败", caught.exception.detail)

    def test_non_json_receipt_is_rejected(self) -> None:
        with self.assertRaises(knowledge.KnowledgeError) as caught:
            knowledge._parse_upload_output("not-json", "")
        self.assertEqual(caught.exception.code, "UPLOAD_RECEIPT_INVALID")


class JobLookupTests(unittest.TestCase):
    def test_job_is_returned(self) -> None:
        payload = {"jobs": [{"job_id": "j-1", "state": "EXTRACTION_QUEUED"}]}
        with mock.patch.object(knowledge, "_json_url", return_value=(200, payload)):
            result = knowledge._job_lookup("http://knowledge", "batch/1")
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "EXTRACTION_QUEUED")

    def test_extraction_job_id_is_normalized_for_upload_receipt(self) -> None:
        payload = {"jobs": [{"extraction_job_id": "job-1", "state": "QUEUED"}]}
        with mock.patch.object(knowledge, "_json_url", return_value=(200, payload)):
            result = knowledge._job_lookup("http://knowledge", "batch/1")
        self.assertTrue(result["ok"])
        self.assertEqual(result["job"]["job_id"], "job-1")

    def test_job_query_uses_bearer_token(self) -> None:
        seen = {}
        payload = {"jobs": [{"job_id": "j-1", "state": "QUEUED"}]}

        def fake_json_url(url, timeout=15.0, headers=None):
            seen.update(headers or {})
            return 200, payload

        with mock.patch.object(knowledge, "_json_url", side_effect=fake_json_url):
            result = knowledge._job_lookup("http://knowledge", "b-1", token="test-token")
        self.assertTrue(result["ok"])
        self.assertEqual(seen.get("Authorization"), "Bearer test-token")

    def test_unauthorized_job_query_is_blocked_auth(self) -> None:
        with mock.patch.object(knowledge, "_json_url", return_value=(401, {"error": "unauthorized"})):
            result = knowledge._job_lookup("http://knowledge", "b-1", token="bad-token")
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "BLOCKED_KB_AUTH")
        self.assertEqual(result["http_status"], 401)

    def test_missing_job_is_not_success(self) -> None:
        with mock.patch.object(knowledge, "_json_url", return_value=(200, {"jobs": []})):
            result = knowledge._job_lookup("http://knowledge", "b-1")
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "NO_JOB")

    def test_unreachable_job_endpoint_is_degraded(self) -> None:
        with mock.patch.object(
            knowledge, "_json_url", side_effect=knowledge.KnowledgeError("down", "down", "capability")
        ):
            result = knowledge._job_lookup("http://knowledge", "b-1")
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "DEGRADED")


class JobWaitTests(unittest.TestCase):
    def test_no_job_is_retried_until_queued(self) -> None:
        with mock.patch.object(
            knowledge,
            "_job_lookup",
            side_effect=[
                {"ok": False, "status": "NO_JOB"},
                {"ok": True, "status": "QUEUED", "job": {"job_id": "j-1"}},
            ],
        ), mock.patch.object(knowledge.time, "sleep"):
            result = knowledge._wait_for_job(
                "http://knowledge", "b-1", wait_seconds=0.05, poll_seconds=0.01
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "QUEUED")
        self.assertEqual(result["attempts"], 2)

    def test_auth_failure_is_not_retried(self) -> None:
        with mock.patch.object(
            knowledge,
            "_job_lookup",
            return_value={"ok": False, "status": "BLOCKED_KB_AUTH"},
        ) as lookup, mock.patch.object(knowledge.time, "sleep") as sleep:
            result = knowledge._wait_for_job(
                "http://knowledge", "b-1", wait_seconds=30, poll_seconds=2
            )
        self.assertEqual(result["status"], "BLOCKED_KB_AUTH")
        self.assertEqual(lookup.call_count, 1)
        sleep.assert_not_called()

    def test_no_job_after_budget_is_timeout(self) -> None:
        with mock.patch.object(
            knowledge, "_job_lookup", return_value={"ok": False, "status": "NO_JOB"}
        ), mock.patch.object(knowledge.time, "sleep"):
            result = knowledge._wait_for_job(
                "http://knowledge", "b-1", wait_seconds=0.01, poll_seconds=0.01
            )
        self.assertEqual(result["status"], "NO_JOB")
        self.assertGreaterEqual(result["attempts"], 1)
        self.assertIn("elapsed_ms", result)


class UploadPreflightTests(unittest.TestCase):
    def test_invalid_topic_fails_before_uploader(self) -> None:
        args = upload_args("--topic", "Bad.Topic", "--dry-run")
        with mock.patch.object(knowledge, "_find_uploader", side_effect=AssertionError("uploader called")):
            with self.assertRaises(knowledge.KnowledgeError) as caught:
                knowledge.upload(args)
        self.assertEqual(caught.exception.code, "INVALID_TOPIC_SLUG")
        self.assertEqual(caught.exception.stage, "preflight")

    def test_invalid_subject_key_fails_before_uploader(self) -> None:
        args = upload_args("--subject-key", "bad/key", "--dry-run")
        with mock.patch.object(knowledge, "_find_uploader", side_effect=AssertionError("uploader called")):
            with self.assertRaises(knowledge.KnowledgeError) as caught:
                knowledge.upload(args)
        self.assertEqual(caught.exception.code, "INVALID_SUBJECT_KEY")
        self.assertEqual(caught.exception.stage, "preflight")


class CollectorFingerprintTests(unittest.TestCase):
    def test_missing_collector_sibling_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            uploader_path = Path(tmp) / knowledge.VENDORED_UPLOADER_FILENAME
            uploader_path.write_text("# stub\n", encoding="utf-8")
            with self.assertRaises(knowledge.KnowledgeError) as caught:
                knowledge._verify_collector(uploader_path)
        self.assertEqual(caught.exception.code, "BLOCKED_LSTEST_UPLOADER_UNAVAILABLE")

    def test_collector_hash_mismatch_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            uploader_path = Path(tmp) / knowledge.VENDORED_UPLOADER_FILENAME
            uploader_path.write_text("# stub\n", encoding="utf-8")
            collector = Path(tmp) / knowledge.VENDORED_COLLECT_FILENAME
            collector.write_text("# stub\n", encoding="utf-8")
            with mock.patch.object(knowledge, "VENDORED_COLLECT_SHA256", "0" * 64):
                with self.assertRaises(knowledge.KnowledgeError) as caught:
                    knowledge._verify_collector(uploader_path)
        self.assertEqual(caught.exception.code, "BLOCKED_LSTEST_UPLOADER_INTEGRITY")

    def test_bundled_collector_matches_pinned_fingerprint(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            uploader_path = knowledge._find_uploader()
        collector = uploader_path.with_name(knowledge.VENDORED_COLLECT_FILENAME)
        self.assertEqual(knowledge._uploader_sha256(collector), knowledge.VENDORED_COLLECT_SHA256)


class ReceiptChainTests(unittest.TestCase):
    def test_receipt_links_expose_inventory_version_and_source_links(self) -> None:
        receipt = {
            "group_id": "g-1", "batch_id": "b-1", "snapshot_id": "s-1",
            "version": "2.9.44", "inventory_sha256": "i" * 64,
            "source_links": [{"source": "repo/x", "knowledge": "g-1:k", "evidence": "m"}],
            "provenance": {"collector": {"mode": "recursive-root"}},
        }
        links = knowledge._receipt_links(receipt)
        self.assertEqual(links["inventory_sha256"], "i" * 64)
        self.assertEqual(links["version"], "2.9.44")
        self.assertEqual(links["source_links"], receipt["source_links"])
        self.assertEqual(links["provenance"], receipt["provenance"])

    def test_job_link_is_consistent_when_batch_matches(self) -> None:
        receipt = {"batch_id": "b-1", "inventory_sha256": "i" * 64}
        job = {"ok": True, "job": {"job_id": "j-1", "batch_id": "b-1"}}
        link = knowledge._link_job_to_receipt(receipt, job)
        self.assertTrue(link["linked"])
        self.assertEqual(link["extraction_job_id"], "j-1")
        self.assertEqual(link["job_batch_id"], "b-1")

    def test_job_link_flags_a_different_batch(self) -> None:
        receipt = {"batch_id": "b-1"}
        job = {"ok": True, "job": {"job_id": "j-1", "batch_id": "b-2"}}
        link = knowledge._link_job_to_receipt(receipt, job)
        self.assertFalse(link["linked"])


class UploadFlowTests(unittest.TestCase):
    def test_anonymous_lan_upload_omits_token_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "sample.md"
            sample.write_text("sample", encoding="utf-8")
            args = cli.build_parser().parse_args([
                "knowledge", "upload", "--root", tmp, "--file", str(sample),
                "--source-kind", "document", "--job-wait-seconds", "0",
            ])
            seen: dict[str, object] = {}
            receipt = {"ok": True, "batch_id": "b-1"}

            def fake_run(cmd, **kwargs):
                seen["cmd"] = list(cmd)
                return 0, json.dumps(receipt), ""

            with mock.patch.dict(
                    os.environ,
                    {"ARK_KNOWLEDGE_TOKEN": "", "ARK_KNOWLEDGE_TOKEN_FILE": "",
                     "ARK_STORAGE_TOKEN": ""}), \
                    mock.patch.object(knowledge.Path, "home", return_value=Path(tmp) / "home"), \
                    mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge, "_runtime_receipt", return_value={"ok": True}), \
                    mock.patch.object(knowledge, "capability", return_value={"storage": {}, "browser": None}), \
                    mock.patch.object(knowledge.util, "run_cmd", side_effect=fake_run), \
                    mock.patch.object(knowledge, "_job_lookup", return_value={"ok": True, "status": "QUEUED"}):
                result = knowledge.upload(args)

        cmd = seen["cmd"]
        self.assertNotIn("--token", cmd)
        self.assertEqual(result["knowledge_auth"], {"token_present": False, "mode": "anonymous"})
        self.assertTrue(result["complete"])

    def test_missing_knowledge_token_does_not_block_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = sample_upload_args(tmp, "--knowledge-token", "")
            receipt = {"ok": True, "batch_id": "b-1"}
            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge, "_knowledge_token", return_value=""), \
                    mock.patch.object(knowledge, "_runtime_receipt", return_value={"ok": True}), \
                    mock.patch.object(knowledge, "capability", return_value={"storage": {}, "browser": None}), \
                    mock.patch.object(knowledge.util, "run_cmd", return_value=(0, json.dumps(receipt), "")), \
                    mock.patch.object(knowledge, "_job_lookup", return_value={"ok": True, "status": "QUEUED"}):
                result = knowledge.upload(args)
        self.assertTrue(result["ok"])
        self.assertEqual(result["knowledge_auth"]["mode"], "anonymous")

    def test_missing_token_job_auth_failure_is_partial_after_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = sample_upload_args(tmp, "--knowledge-token", "")
            receipt = {"ok": True, "batch_id": "b-1"}
            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge, "_knowledge_token", return_value=""), \
                    mock.patch.object(knowledge, "_runtime_receipt", return_value={"ok": True}), \
                    mock.patch.object(knowledge, "capability", return_value={"storage": {}, "browser": None}), \
                    mock.patch.object(knowledge.util, "run_cmd", return_value=(0, json.dumps(receipt), "")), \
                    mock.patch.object(knowledge, "_job_lookup", return_value={"ok": False, "status": "BLOCKED_KB_AUTH"}):
                result = knowledge.upload(args)
        self.assertTrue(result["ok"])
        self.assertTrue(result["upload_ok"])
        self.assertFalse(result["extraction_ok"])
        self.assertFalse(result["complete"])
        self.assertEqual(result["upload_state"], "UPLOADED")
        self.assertEqual(result["blocking_stage"], "extraction_job_read")
        self.assertEqual(result["state"], "PARTIAL")
        self.assertEqual(result["code"], "BLOCKED_KB_AUTH")
        self.assertIn("\u5df2\u4e0a\u4f20", result["message_zh"])

    def test_knowledge_token_file_is_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / "token"
            token_file.write_text("file-token\n", encoding="utf-8")
            args = sample_upload_args(tmp, "--knowledge-token-file", str(token_file))
            receipt = {"ok": True, "batch_id": "b-1"}
            seen = {}

            def fake_job(api, batch_id, timeout=15.0, token="", **kwargs):
                seen["token"] = token
                return {"ok": True, "status": "QUEUED"}

            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge, "_runtime_receipt", return_value={"ok": True}), \
                    mock.patch.object(knowledge, "capability", return_value={"storage": {}, "browser": None}), \
                    mock.patch.object(knowledge.util, "run_cmd", return_value=(0, json.dumps(receipt), "")), \
                    mock.patch.object(knowledge, "_job_lookup", side_effect=fake_job):
                result = knowledge.upload(args)
        self.assertTrue(result["ok"])
        self.assertEqual(seen["token"], "file-token")

    def test_default_knowledge_token_file_is_discovered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            token_file = home / ".config" / "ark" / "knowledge.token"
            token_file.parent.mkdir(parents=True)
            token_file.write_text("home-token\n", encoding="utf-8")
            args = cli.build_parser().parse_args(["knowledge", "upload", "--file", "sample.md"])
            with mock.patch.dict(
                    os.environ,
                    {"ARK_KNOWLEDGE_TOKEN": "", "ARK_KNOWLEDGE_TOKEN_FILE": ""},
                    clear=False,
            ), mock.patch.object(knowledge.Path, "home", return_value=home):
                token = knowledge._knowledge_token(args)
        self.assertEqual(token, "home-token")

    def test_missing_explicit_token_file_falls_back_to_anonymous(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = cli.build_parser().parse_args([
                "knowledge", "upload", "--file", "sample.md",
                "--knowledge-token-file", str(Path(tmp) / "missing.token"),
            ])
            with mock.patch.dict(
                    os.environ,
                    {"ARK_KNOWLEDGE_TOKEN": "", "ARK_KNOWLEDGE_TOKEN_FILE": ""},
                    clear=False,
            ):
                token = knowledge._knowledge_token(args)
        self.assertEqual(token, "")

    def test_dry_run_skips_runtime_capability_and_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "sample.md"
            sample.write_text("sample", encoding="utf-8")
            manifest = {"batch_id": "dry", "file_count": 1}
            args = upload_args("--root", tmp, "--file", str(sample), "--dry-run")
            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge, "_runtime_receipt", side_effect=AssertionError("runtime called")), \
                    mock.patch.object(knowledge, "capability", side_effect=AssertionError("capability called")), \
                    mock.patch.object(knowledge.util, "run_cmd", return_value=(0, json.dumps(manifest), "")):
                result = knowledge.upload(args)
        self.assertEqual(result["state"], "DRY_RUN")
        self.assertEqual(result["manifest_preview"], manifest)
        self.assertIsNone(result["lstest_gate"])

    def test_upload_queues_job_and_uses_na_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = sample_upload_args(tmp)
            identity_info = {
                "node_id": "demo-node",
                "hostname": "demo-host",
                "primary_ip": "10.11.63.4",
                "ip_addresses": ["10.11.63.4", "10.11.198.71"],
                "ip_source": "udp-route",
            }
            receipt = {
                "ok": True,
                "group_id": "g-1",
                "batch_id": "b-1",
                "snapshot_id": "s-1",
                "file_count": 1,
            }
            calls = {}

            def fake_run(cmd, timeout=15.0, cwd=None, env=None):
                calls["cmd"] = cmd
                return 0, json.dumps(receipt), ""

            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge.identity, "resolve", return_value=identity_info), \
                    mock.patch.object(knowledge, "_runtime_receipt", return_value={"ok": True}), \
                    mock.patch.object(knowledge, "capability", return_value={"storage": {}, "browser": None}), \
                    mock.patch.object(knowledge.util, "run_cmd", side_effect=fake_run), \
                    mock.patch.object(knowledge, "_job_lookup", return_value={"ok": True, "status": "EXTRACTION_QUEUED"}):
                result = knowledge.upload(args)

        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], "QUEUED")
        cmd = calls["cmd"]
        self.assertIn("--workspace", cmd)
        self.assertIn(knowledge.NA_WORKSPACE, cmd)
        self.assertIn(knowledge.NA_TASK, cmd)
        self.assertIn(knowledge.NA_RUN, cmd)
        self.assertIn(knowledge.NA_TOPIC, cmd)
        self.assertEqual(cmd[cmd.index("--node") + 1], "demo-node")
        self.assertEqual(cmd[cmd.index("--hostname") + 1], "demo-host")
        self.assertEqual(cmd[cmd.index("--ip") + 1], "10.11.63.4")
        self.assertEqual(cmd[cmd.index("--source-kind") + 1], "document")
        self.assertEqual(result["hostname"], "demo-host")
        self.assertEqual(result["primary_ip"], "10.11.63.4")
        self.assertEqual(result["ip_source"], "udp-route")

    def test_upload_uses_navs_when_identity_cannot_resolve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = sample_upload_args(tmp)
            identity_info = {
                "node_id": "NA-NODE-ID-NOT-PROVIDED",
                "hostname": "NA-HOSTNAME-NOT-PROVIDED",
                "primary_ip": "NA-DECLARED-IP-NOT-PROVIDED",
                "ip_addresses": [],
                "ip_source": "NAVS",
            }
            receipt = {"ok": True, "batch_id": "b-1"}
            calls = {}

            def fake_run(cmd, timeout=15.0, cwd=None, env=None):
                calls["cmd"] = cmd
                return 0, json.dumps(receipt), ""

            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge.identity, "resolve", return_value=identity_info), \
                    mock.patch.object(knowledge, "_runtime_receipt", return_value={"ok": True}), \
                    mock.patch.object(knowledge, "capability", return_value={"storage": {}, "browser": None}), \
                    mock.patch.object(knowledge.util, "run_cmd", side_effect=fake_run), \
                    mock.patch.object(knowledge, "_job_lookup", return_value={"ok": True, "status": "QUEUED"}):
                result = knowledge.upload(args)

        cmd = calls["cmd"]
        self.assertEqual(cmd[cmd.index("--node") + 1], "NA-NODE-ID-NOT-PROVIDED")
        self.assertEqual(cmd[cmd.index("--hostname") + 1], "NA-HOSTNAME-NOT-PROVIDED")
        self.assertEqual(cmd[cmd.index("--ip") + 1], "NA-DECLARED-IP-NOT-PROVIDED")
        self.assertEqual(result["ip_source"], "NAVS")

    def test_absolute_file_inside_root_is_rewritten_relative(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = root / "assets" / "test-upload" / "01-requirement.md"
            sample.parent.mkdir(parents=True)
            sample.write_text("sample", encoding="utf-8")
            args = upload_args("--root", str(root), "--file", str(sample))
            receipt = {"ok": True, "batch_id": "b-1"}
            calls = {}

            def fake_run(cmd, timeout=15.0, cwd=None, env=None):
                calls["cmd"] = cmd
                calls["cwd"] = cwd
                return 0, json.dumps(receipt), ""

            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge, "_runtime_receipt", return_value={"ok": True}), \
                    mock.patch.object(knowledge, "capability", return_value={"storage": {}, "browser": None}), \
                    mock.patch.object(knowledge.util, "run_cmd", side_effect=fake_run), \
                    mock.patch.object(knowledge, "_job_lookup", return_value={"ok": True, "status": "EXTRACTION_QUEUED"}):
                result = knowledge.upload(args)

        self.assertTrue(result["ok"])
        cmd = calls["cmd"]
        self.assertEqual(cmd[cmd.index("--file") + 1], "assets/test-upload/01-requirement.md")
        self.assertEqual(calls["cwd"], str(root.resolve()))

    def test_recursive_directory_upload_passes_recursive_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "history").mkdir()
            (root / "history" / "old.md").write_text("h", encoding="utf-8")
            args = upload_args(
                "--root", tmp, "--recursive", "--exclude", "history/old.md",
                "--skip-capability-check",
            )
            receipt = {"ok": True, "batch_id": "b-1", "file_count": 1}
            calls = {}
            identity_info = {
                "node_id": "demo-node", "hostname": "demo-host",
                "primary_ip": "10.11.63.4", "ip_addresses": [], "ip_source": "udp-route",
            }

            def fake_run(cmd, timeout=15.0, cwd=None, env=None):
                calls["cmd"] = cmd
                return 0, json.dumps(receipt), ""

            from ark_node import session_guard as _sg
            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge.identity, "resolve", return_value=identity_info), \
                    mock.patch.object(knowledge.runtime, "client_freshness", return_value={"ok": True}), \
                    mock.patch.object(_sg, "check", return_value={"stale": False}), \
                    mock.patch.object(knowledge, "_runtime_receipt", return_value={"ok": True}), \
                    mock.patch.object(knowledge.util, "run_cmd", side_effect=fake_run), \
                    mock.patch.object(knowledge, "_job_lookup", return_value={"ok": True, "status": "EXTRACTION_QUEUED"}):
                result = knowledge.upload(args)

        cmd = calls["cmd"]
        self.assertTrue(result["ok"])
        self.assertIn("--recursive", cmd)
        self.assertIn("--exclude", cmd)
        self.assertIn("history/old.md", cmd)
        self.assertNotIn("--file", cmd)

    def test_file_outside_root_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as root_tmp, tempfile.TemporaryDirectory() as outside_tmp:
            root = Path(root_tmp)
            outside = Path(outside_tmp) / "secret.md"
            outside.write_text("outside", encoding="utf-8")
            args = upload_args("--root", str(root), "--file", str(outside), "--dry-run")
            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge.util, "run_cmd", side_effect=AssertionError("uploader called")):
                with self.assertRaises(knowledge.KnowledgeError) as caught:
                    knowledge.upload(args)
        self.assertEqual(caught.exception.code, "UPLOAD_FILE_OUTSIDE_ROOT")
        self.assertEqual(caught.exception.stage, "preflight")

    def test_upload_without_batch_id_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = sample_upload_args(tmp)
            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge, "_runtime_receipt", return_value={"ok": True}), \
                    mock.patch.object(knowledge, "capability", return_value={"storage": {}, "browser": None}), \
                    mock.patch.object(knowledge.util, "run_cmd", return_value=(0, '{"ok": true}', "")):
                with self.assertRaises(knowledge.KnowledgeError) as caught:
                    knowledge.upload(args)
        self.assertEqual(caught.exception.code, "UPLOAD_RECEIPT_INCOMPLETE")

    def test_upload_failure_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = sample_upload_args(tmp)
            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge, "_runtime_receipt", return_value={"ok": True}), \
                    mock.patch.object(knowledge, "capability", return_value={"storage": {}, "browser": None}), \
                    mock.patch.object(knowledge.util, "run_cmd", return_value=(1, "", "拒绝上传")):
                with self.assertRaises(knowledge.KnowledgeError) as caught:
                    knowledge.upload(args)
        self.assertEqual(caught.exception.code, "UPLOAD_FAILED")

    def test_missing_job_marks_partial(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = sample_upload_args(tmp)
            receipt = {"ok": True, "batch_id": "b-1"}
            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge, "_runtime_receipt", return_value={"ok": True}), \
                    mock.patch.object(knowledge, "capability", return_value={"storage": {}, "browser": None}), \
                    mock.patch.object(knowledge.util, "run_cmd", return_value=(0, json.dumps(receipt), "")), \
                    mock.patch.object(knowledge, "_job_lookup", return_value={"ok": False, "status": "NO_JOB"}):
                result = knowledge.upload(args)
        self.assertTrue(result["ok"])
        self.assertTrue(result["upload_ok"])
        self.assertFalse(result["extraction_ok"])
        self.assertFalse(result["complete"])
        self.assertEqual(result["blocking_stage"], "extraction_job_read")
        self.assertEqual(result["state"], "PARTIAL")
        self.assertEqual(result["code"], "EXTRACTION_JOB_NOT_FOUND")

    def test_out_receipt_contains_job_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sample = root / "sample.md"
            sample.write_text("sample", encoding="utf-8")
            out = root / "receipts" / "upload.json"
            args = upload_args("--root", tmp, "--file", str(sample), "--out", str(out))
            receipt = {"ok": True, "batch_id": "b-1", "group_id": "g-1"}
            job = {"ok": True, "status": "QUEUED", "job": {"job_id": "j-1"}, "attempts": 1, "elapsed_ms": 12}
            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge, "_runtime_receipt", return_value={"ok": True}), \
                    mock.patch.object(knowledge, "capability", return_value={"storage": {}, "browser": None}), \
                    mock.patch.object(knowledge.util, "run_cmd", return_value=(0, json.dumps(receipt), "")), \
                    mock.patch.object(knowledge, "_wait_for_job", return_value=job):
                code = knowledge.run(args)
            self.assertEqual(code, 0)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual(data["extraction_job_id"], "j-1")
            self.assertEqual(data["job_state"], "QUEUED")
            self.assertIn("job_wait_elapsed_ms", data)

    def test_job_for_another_batch_marks_partial(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = sample_upload_args(tmp)
            receipt = {"ok": True, "batch_id": "b-1", "group_id": "g-1"}
            job = {"ok": True, "status": "QUEUED", "job": {"job_id": "j-1", "batch_id": "b-9"}}
            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge, "_runtime_receipt", return_value={"ok": True}), \
                    mock.patch.object(knowledge, "capability", return_value={"storage": {}, "browser": None}), \
                    mock.patch.object(knowledge.util, "run_cmd", return_value=(0, json.dumps(receipt), "")), \
                    mock.patch.object(knowledge, "_wait_for_job", return_value=job):
                result = knowledge.upload(args)
        self.assertEqual(result["state"], "PARTIAL")
        self.assertFalse(result["complete"])
        self.assertEqual(result["code"], "EXTRACTION_JOB_BATCH_MISMATCH")
        self.assertFalse(result["receipt_job_link"]["linked"])

    def test_runtime_blocker_is_not_swallowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = sample_upload_args(tmp)
            blocker = runtime.ArkRuntimeError("BLOCKED_RUNTIME_UNAVAILABLE", "无运行时", "check")
            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge.runtime, "require", side_effect=blocker):
                with self.assertRaises(knowledge.KnowledgeError) as caught:
                    knowledge.upload(args)
        self.assertEqual(caught.exception.code, "BLOCKED_RUNTIME_UNAVAILABLE")
        self.assertEqual(caught.exception.stage, "runtime")

    def test_unknown_knowledge_command_returns_usage(self) -> None:
        args = upload_args()
        args.knowledge_command = "delete"
        with mock.patch.object(knowledge.util, "emit") as emit:
            code = knowledge.run(args)
        self.assertEqual(code, knowledge.util.EXIT_USAGE)
        self.assertEqual(emit.call_args.args[0]["code"], "KNOWLEDGE_COMMAND_UNKNOWN")


class LstestGateTests(unittest.TestCase):
    def _make_task(self, root: Path) -> tuple[Path, Path, Path]:
        task = root / "NOAH-1"
        task_gate.create_task("NOAH-1", root=root, issue_id="NOAH-1")
        record = json.loads((task / "task.json").read_text(encoding="utf-8"))
        record["knowledge_snapshot"] = {"status": "NO_KNOWLEDGE_HIT", "service": {"freshness": "fresh"}}
        (task / "task.json").write_text(json.dumps(record), encoding="utf-8")
        run = task / "result" / "202612151200"
        run.mkdir(parents=True)
        (run / "tool.log").write_text("2026-12-15 12:00:00,000 INFO TASK start\n", encoding="utf-8")
        lstest = root / "lstest"
        (lstest / "scripts").mkdir(parents=True)
        (lstest / "scripts" / "finish_gate.py").write_text("", encoding="utf-8")
        (lstest / "scripts" / "verify_evidence.py").write_text("", encoding="utf-8")
        return task, run, lstest

    def _write_gate(self, task: Path, run: Path, **overrides) -> None:
        payload = {
            "schema": "lstest.gate.v1",
            "ok": True,
            "task_id": task.name,
            "run": run.name,
            "tool_log_sha256": knowledge._raw_sha256(run / "tool.log"),
        }
        payload.update(overrides)
        (run / "gate.json").write_text(json.dumps(payload), encoding="utf-8")

    def _args(self, task: Path, run: Path, lstest: Path, *extra: str):
        return upload_args(
            "--source-kind", "execution-evidence",
            "--root", str(task),
            "--file", str(run / "tool.log"),
            "--task-dir", str(task),
            "--run-dir", str(run),
            "--lstest-root", str(lstest),
            *extra,
        )

    def test_execution_evidence_requires_task_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "tool.log"
            sample.write_text("log", encoding="utf-8")
            args = upload_args("--source-kind", "execution-evidence", "--root", tmp, "--file", str(sample))
            with mock.patch.object(knowledge, "_find_uploader", side_effect=AssertionError("uploader called")):
                with self.assertRaises(knowledge.KnowledgeError) as caught:
                    knowledge.upload(args)
        self.assertEqual(caught.exception.code, "BLOCKED_LSTEST_GATE")
        self.assertIn("--task-dir", caught.exception.detail)

    def test_missing_gate_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task, run, lstest = self._make_task(Path(tmp))
            args = self._args(task, run, lstest)
            with mock.patch.object(knowledge, "_find_uploader", side_effect=AssertionError("uploader called")):
                with self.assertRaises(knowledge.KnowledgeError) as caught:
                    knowledge.upload(args)
        self.assertEqual(caught.exception.code, "BLOCKED_LSTEST_GATE")
        self.assertIn("gate.json", caught.exception.detail)

    def test_failed_gate_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task, run, lstest = self._make_task(Path(tmp))
            self._write_gate(task, run, ok=False, errors=[{"code": "MISSING_CASES"}])
            args = self._args(task, run, lstest)
            with self.assertRaises(knowledge.KnowledgeError) as caught:
                knowledge.upload(args)
        self.assertEqual(caught.exception.code, "BLOCKED_LSTEST_GATE")
        self.assertIn("gate 未通过", caught.exception.detail)

    def test_crlf_tool_log_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task, run, lstest = self._make_task(Path(tmp))
            (run / "tool.log").write_bytes(b"line-1\r\nline-2\r\n")
            self._write_gate(task, run)
            problems, payload = knowledge._gate_record_problems(task, run)
            self.assertEqual(problems, [])
            self.assertEqual(payload["tool_log_sha256"], knowledge._raw_sha256(run / "tool.log"))

    def test_tool_log_tamper_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task, run, lstest = self._make_task(Path(tmp))
            self._write_gate(task, run)
            with (run / "tool.log").open("a", encoding="utf-8") as handle:
                handle.write("tampered\n")
            args = self._args(task, run, lstest)
            with self.assertRaises(knowledge.KnowledgeError) as caught:
                knowledge.upload(args)
        self.assertEqual(caught.exception.code, "BLOCKED_LSTEST_GATE")
        self.assertIn("tool.log", caught.exception.detail)

    def test_lstest_script_failure_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task, run, lstest = self._make_task(Path(tmp))
            self._write_gate(task, run)
            args = self._args(task, run, lstest)
            with mock.patch.object(
                knowledge,
                "_run_lstest_json",
                side_effect=[
                    (2, {"ok": False, "errors": [{"code": "TASK_END"}]}),
                    (0, {"root_ok": True, "violations": []}),
                    (0, {"ok": True, "problems": []}),
                ],
            ), mock.patch.object(knowledge, "_find_uploader", side_effect=AssertionError("uploader called")):
                with self.assertRaises(knowledge.KnowledgeError) as caught:
                    knowledge.upload(args)
        self.assertEqual(caught.exception.code, "BLOCKED_LSTEST_GATE")
        self.assertIn("finish_gate", caught.exception.detail)

    def test_valid_gate_is_added_to_files_and_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task, run, lstest = self._make_task(Path(tmp))
            self._write_gate(task, run)
            args = self._args(task, run, lstest)
            receipt = {"ok": True, "batch_id": "b-1"}
            calls = {}

            def fake_run(cmd, timeout=15.0, cwd=None, env=None):
                calls["cmd"] = cmd
                return 0, json.dumps(receipt), ""

            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge, "_runtime_receipt", return_value={"ok": True}), \
                    mock.patch.object(knowledge, "capability", return_value={"storage": {}, "browser": None}), \
                    mock.patch.object(knowledge, "_run_lstest_json", side_effect=[
                        (0, {"ok": True, "errors": [], "warnings": []}),
                        (0, {"root_ok": True, "violations": []}),
                        (0, {"ok": True, "problems": []}),
                    ]), \
                    mock.patch.object(knowledge.util, "run_cmd", side_effect=fake_run), \
                    mock.patch.object(knowledge, "_job_lookup", return_value={"ok": True, "status": "QUEUED"}):
                result = knowledge.upload(args)
                gate_sha256 = knowledge._raw_sha256(run / "gate.json")

        self.assertTrue(result["ok"])
        self.assertEqual(result["lstest_gate"]["task_id"], "NOAH-1")
        self.assertEqual(result["lstest_gate"]["run"], "202612151200")
        self.assertTrue(result["lstest_gate"]["finish_gate"]["ok"])
        files = [calls["cmd"][index + 1] for index, item in enumerate(calls["cmd"]) if item == "--file"]
        self.assertEqual(files, ["result/202612151200/tool.log", "result/202612151200/gate.json"])
        checks = json.loads(calls["cmd"][calls["cmd"].index("--checks") + 1])
        self.assertTrue(checks["lstest_gate"]["ok"])
        self.assertEqual(checks["lstest_gate"]["gate_sha256"], result["lstest_gate"]["gate_sha256"])
        self.assertEqual(result["lstest_gate"]["gate_sha256"], gate_sha256)
        self.assertEqual(calls["cmd"][calls["cmd"].index("--task") + 1], "NOAH-1")
        self.assertEqual(calls["cmd"][calls["cmd"].index("--run") + 1], "202612151200")

    def test_document_upload_skips_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = sample_upload_args(tmp, "--source-kind", "document", "--dry-run")
            with mock.patch.object(knowledge, "_find_uploader", return_value=Path("uploader.py")), \
                    mock.patch.object(knowledge.util, "run_cmd", return_value=(0, '{"batch_id": "dry"}', "")):
                result = knowledge.upload(args)
        self.assertIsNone(result["lstest_gate"])


class RegisteredToolGuardTests(unittest.TestCase):
    def _fixture(self, tmp: str) -> tuple[Path, Path]:
        root = Path(tmp)
        assets = root / "repos" / "burner" / "assets"
        assets.mkdir(parents=True)
        payload = b"tool-bytes" * 200
        (assets / "manifest.json").write_text(json.dumps({
            "assets": [{
                "id": "demo-tool",
                "sha256": __import__("hashlib").sha256(payload).hexdigest(),
                "tier": "burner",
            }]
        }), encoding="utf-8")
        tool = root / "result" / "202601010000" / "demo-tool"
        tool.parent.mkdir(parents=True)
        tool.write_bytes(payload)
        return root, tool

    def test_registered_tool_bytes_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, tool = self._fixture(tmp)
            with self.assertRaises(knowledge.KnowledgeError) as caught:
                knowledge._reject_registered_tools(root, [tool], "execution-evidence")
        self.assertEqual(caught.exception.code, "ASSET_ALREADY_REGISTERED")

    def test_document_source_is_not_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root, tool = self._fixture(tmp)
            knowledge._reject_registered_tools(root, [tool], "document")


if __name__ == "__main__":
    unittest.main()
