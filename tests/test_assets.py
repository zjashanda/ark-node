from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ark_node import assets


def args(**overrides):
    base = {
        "file": "",
        "id": "arcs-cskburn",
        "kind": "tool",
        "version": "2.0.9",
        "tier": "knowledge",
        "usage": "cskburn -C arcs -s <port> -b 1500000 --verify-all 0x0 <fw>",
        "platform": "linux",
        "target_chip": "arcs",
        "interpreter": "",
        "entrypoint": "",
        "dependency": None,
        "source": "",
        "issue": "NOAH-728",
        "agent": "jinyiwei",
        "node": "aitestu",
        "scope": "tools",
        "approved_by": "",
        "approved_at": "",
        "storage_api": "http://storage.test",
        "knowledge_api": "http://knowledge.test",
        "token": "storage-token",
        "knowledge_token": "knowledge-token",
        "timeout": 5.0,
        "dest": "",
        "note": "",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


class ShaTests(unittest.TestCase):
    def test_sha256_file_streams_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tool.bin"
            path.write_bytes(b"abc")
            digest, size = assets._sha256_file(path)
        self.assertEqual(size, 3)
        self.assertEqual(digest, hashlib.sha256(b"abc").hexdigest())


class IntakeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.file = Path(self.tmp.name) / "cskburn"
        self.file.write_bytes(b"ELF-BINARY")
        self.digest = hashlib.sha256(b"ELF-BINARY").hexdigest()

    def test_intake_uses_content_addressed_oss_key_and_staging(self) -> None:
        staging = {
            "upload_id": "0123456789abcdef0123456789abcdef",
            "category": "artifacts",
            "scope": "tools",
            "key": "tools/arcs-cskburn/2.0.9/cskburn",
            "bytes": 10,
            "sha256": self.digest,
        }
        with mock.patch.object(assets, "_staging_upload", return_value=staging) as upload:
            with mock.patch.object(
                assets,
                "_request",
                return_value=(201, {"tool_intake": {"status": "staged"}, "deduplicated": False}),
            ) as request:
                result = assets.intake(args(file=str(self.file)))
        upload.assert_called_once()
        packet = request.call_args.kwargs["body"]
        self.assertEqual(
            packet["asset"]["oss_key"],
            f"noahsark/assets/blobs/{self.digest[:2]}/{self.digest}/cskburn",
        )
        self.assertEqual(packet["staging"], staging)
        self.assertEqual(result["status"], "STAGED")
        self.assertEqual(result["sha256"], self.digest)

    def test_burner_tier_requires_approval(self) -> None:
        with mock.patch.object(assets, "_staging_upload", return_value={"sha256": self.digest}):
            with self.assertRaises(assets.AssetError) as ctx:
                assets.intake(args(file=str(self.file), tier="burner"))
        self.assertEqual(ctx.exception.code, "APPROVAL_REQUIRED")

    def test_usage_is_required(self) -> None:
        with self.assertRaises(assets.AssetError) as ctx:
            assets.intake(args(file=str(self.file), usage=""))
        self.assertEqual(ctx.exception.code, "USAGE_REQUIRED")

    def test_missing_file_fails_before_upload(self) -> None:
        with self.assertRaises(assets.AssetError) as ctx:
            assets.intake(args(file=str(Path(self.tmp.name) / "absent")))
        self.assertEqual(ctx.exception.code, "FILE_NOT_FOUND")


class FetchTests(unittest.TestCase):
    def test_fetch_uses_current_base_when_registry_url_is_stale(self) -> None:
        payload = b"tool-bytes"
        digest = hashlib.sha256(payload).hexdigest()
        key = f"noahsark/assets/blobs/{digest[:2]}/{digest}/cskburn"
        entry = {
            "id": "arcs-cskburn",
            "version": "2.0.9",
            "file": "cskburn",
            "bytes": len(payload),
            "sha256": digest,
            "oss_key": key,
            "oss_url": "https://listenai-test-internal.oss-cn-beijing.aliyuncs.com/" + key,
        }
        expected = "https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com/" + key
        with tempfile.TemporaryDirectory() as tmp:
            def fake_download(url, headers, destination, timeout=120.0):
                self.assertEqual(url, expected)
                destination.write_bytes(payload)
                return digest, len(payload)

            with mock.patch.object(
                assets,
                "OBJECT_BASE",
                "https://listenai-test-internal-2.oss-cn-beijing.aliyuncs.com",
            ):
                with mock.patch.object(assets, "_request", return_value=(200, entry)):
                    with mock.patch.object(assets, "_download", side_effect=fake_download):
                        result = assets.fetch(args(id="arcs-cskburn", dest=tmp))
        self.assertEqual(result["sha256"], digest)

    def test_fetch_verifies_sha_and_writes_dest(self) -> None:
        payload = b"tool-bytes"
        digest = hashlib.sha256(payload).hexdigest()
        entry = {
            "id": "arcs-cskburn",
            "version": "2.0.9",
            "file": "cskburn",
            "bytes": len(payload),
            "sha256": digest,
            "oss_key": f"noahsark/assets/blobs/{digest[:2]}/{digest}/cskburn",
            "oss_url": "",
            "usage": "cskburn ...",
            "tier": "burner",
        }
        with tempfile.TemporaryDirectory() as tmp:
            def fake_download(url, headers, destination, timeout=120.0):
                self.assertTrue(url.endswith(entry["oss_key"]))
                destination.write_bytes(payload)
                return digest, len(payload)

            with mock.patch.object(assets, "_request", return_value=(200, entry)):
                with mock.patch.object(assets, "_download", side_effect=fake_download):
                    result = assets.fetch(args(id="arcs-cskburn", dest=tmp))
            target = Path(result["path"])
            self.assertTrue(target.is_file())
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(result["sha256"], digest)

    def test_fetch_rejects_sha_mismatch(self) -> None:
        entry = {
            "id": "arcs-cskburn",
            "version": "2.0.9",
            "file": "cskburn",
            "bytes": 3,
            "sha256": "a" * 64,
            "oss_key": "noahsark/assets/blobs/aa/" + "a" * 64 + "/cskburn",
            "oss_url": "",
        }
        with tempfile.TemporaryDirectory() as tmp:
            def fake_download(url, headers, destination, timeout=120.0):
                destination.write_bytes(b"abc")
                return hashlib.sha256(b"abc").hexdigest(), 3

            with mock.patch.object(assets, "_request", return_value=(200, entry)):
                with mock.patch.object(assets, "_download", side_effect=fake_download):
                    with self.assertRaises(assets.AssetError) as ctx:
                        assets.fetch(args(id="arcs-cskburn", dest=tmp))
        self.assertEqual(ctx.exception.code, "SHA256_MISMATCH")


    def test_fetch_stages_temp_on_target_filesystem(self) -> None:
        payload = b"tool-bytes"
        digest = hashlib.sha256(payload).hexdigest()
        entry = {
            "id": "arcs-cskburn",
            "version": "2.0.9",
            "file": "cskburn",
            "bytes": len(payload),
            "sha256": digest,
            "oss_key": f"noahsark/assets/blobs/{digest[:2]}/{digest}/cskburn",
            "oss_url": "",
        }
        seen = {}
        real_tmp = tempfile.TemporaryDirectory

        def recording_tmp(*args, **kwargs):
            seen["dir"] = kwargs.get("dir")
            return real_tmp(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            def fake_download(url, headers, destination, timeout=120.0):
                destination.write_bytes(payload)
                return digest, len(payload)

            with mock.patch.object(assets, "_request", return_value=(200, entry)):
                with mock.patch.object(assets, "_download", side_effect=fake_download):
                    with mock.patch.object(
                        assets.tempfile, "TemporaryDirectory", side_effect=recording_tmp
                    ):
                        assets.fetch(args(id="arcs-cskburn", dest=tmp))
        self.assertEqual(Path(seen["dir"]), Path(tmp) / "arcs-cskburn" / "2.0.9")

class PromoteTests(unittest.TestCase):
    def test_promote_publishes_after_verifying_staged_object(self) -> None:
        payload = b"staged-bytes"
        digest = hashlib.sha256(payload).hexdigest()
        record = {
            "status": "staged",
            "asset": {
                "id": "arcs-cskburn",
                "file": "cskburn",
                "bytes": len(payload),
                "sha256": digest,
                "oss_key": f"noahsark/assets/blobs/{digest[:2]}/{digest}/cskburn",
            },
            "staging": {
                "category": "artifacts",
                "scope": "tools",
                "key": "tools/arcs-cskburn/2.0.9/cskburn",
                "sha256": digest,
            },
        }
        calls: list[tuple[str, str]] = []

        def fake_request(api, method, path, **kwargs):
            calls.append((method, path))
            if method == "GET":
                return 200, {"tool_intake": record}
            return 200, {"tool_intake": {**record, "status": "published"}}

        with tempfile.TemporaryDirectory() as tmp:
            def fake_download(url, headers, destination, timeout=120.0):
                self.assertIn("/storage/v1/objects/artifacts/tools/", url)
                destination.write_bytes(payload)
                return digest, len(payload)

            with mock.patch.object(assets, "_request", side_effect=fake_request):
                with mock.patch.object(assets, "_download", side_effect=fake_download):
                    with mock.patch.object(
                        assets,
                        "_upload_oss",
                        return_value="https://oss.example/noahsark/assets/blobs/x/cskburn",
                    ) as upload:
                        result = assets.promote(args(id="arcs-cskburn", dest=tmp))
        upload.assert_called_once()
        self.assertEqual(result["status"], "PUBLISHED")
        self.assertEqual(calls[0][0], "GET")
        self.assertEqual(calls[-1][1], "/v1/tool-intakes/arcs-cskburn/publish")

    def test_promote_is_idempotent_when_already_published(self) -> None:
        record = {
            "status": "published",
            "asset": {"id": "arcs-cskburn", "oss_key": "noahsark/assets/blobs/x/cskburn"},
            "staging": {"category": "artifacts", "scope": "tools", "key": "k"},
        }
        with mock.patch.object(assets, "_request", return_value=(200, {"tool_intake": record})):
            result = assets.promote(args(id="arcs-cskburn"))
        self.assertEqual(result["status"], "ALREADY_PUBLISHED")


if __name__ == "__main__":
    unittest.main()
